/* LaserLenses: web-editable F-theta lens & galvo field profiles, .cor file upload, active-lens
   indicator pill, and mandatory 3-step back-to-back safety confirmation wizard.
   Plain JS, pure DOM creation, no inline styles, exported for Node checks. */
(function (root) {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === undefined || v === null || v === false) continue;
        if (k === "text") node.textContent = String(v);
        else if (k === "class") node.className = String(v);
        else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
        else node.setAttribute(k, v === true ? "" : String(v));
      }
    }
    for (const child of children) {
      if (child !== undefined && child !== null && child !== false) {
        node.append(typeof child === "string" ? document.createTextNode(child) : child);
      }
    }
    return node;
  }

  function svgEl(tag, attrs, ...children) {
    const node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v !== undefined && v !== null) node.setAttribute(k, String(v));
      }
    }
    for (const child of children) {
      if (child) node.append(child);
    }
    return node;
  }

  function fmt(v, d = 1) {
    const n = Number(v);
    if (!Number.isFinite(n)) return "0";
    const s = n.toFixed(d);
    return d > 0 ? s.replace(/\.?0+$/, "") : s;
  }

  function hazardSvg(kind) {
    const svg = svgEl("svg", {
      viewBox: "0 0 64 64",
      class: `lens-svg lens-svg-${kind}`,
      "aria-hidden": "true",
    });
    if (kind === "damage") {
      // Bold hazard triangle with laser starburst & lens damage ring
      svg.append(
        svgEl("path", {
          d: "M32 6 L59 54 Q61 58 56 58 L8 58 Q3 58 5 54 Z",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "3.5",
          "stroke-linejoin": "round",
        }),
        svgEl("circle", {
          cx: "32",
          cy: "36",
          r: "8",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "2.6",
        }),
        svgEl("path", {
          d: "M32 22 L32 28 M32 44 L32 50 M18 36 L24 36 M40 36 L46 36 M22 26 L26 30 M38 42 L42 46 M42 26 L38 30 M26 42 L22 46",
          stroke: "currentColor",
          "stroke-width": "2.4",
          "stroke-linecap": "round",
        }),
        svgEl("circle", { cx: "32", cy: "36", r: "2.8", fill: "currentColor" }),
      );
    } else if (kind === "focus") {
      // Optical lens + vertical Z-height ruler arrows + focal beam cone
      svg.append(
        svgEl("rect", {
          x: "12",
          y: "8",
          width: "28",
          height: "10",
          rx: "3",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "3",
        }),
        svgEl("path", {
          d: "M16 18 L26 52 L36 18",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "2.5",
          "stroke-dasharray": "4 3",
          "stroke-linejoin": "round",
        }),
        svgEl("line", {
          x1: "8",
          y1: "54",
          x2: "44",
          y2: "54",
          stroke: "currentColor",
          "stroke-width": "3.2",
          "stroke-linecap": "round",
        }),
        svgEl("path", {
          d: "M52 12 L52 52 M47 17 L52 12 L57 17 M47 47 L52 52 L57 47",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "2.8",
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        }),
      );
    } else if (kind === "lock") {
      // Shield with precision crosshair check
      svg.append(
        svgEl("path", {
          d: "M32 6 L54 14 L54 31 C54 45 44 54 32 59 C20 54 10 45 10 31 L10 14 Z",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "3.2",
          "stroke-linejoin": "round",
        }),
        svgEl("path", {
          d: "M22 33 L29 40 L43 24",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "3.6",
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        }),
      );
    } else {
      // Small inline lens aperture icon
      svg.append(
        svgEl("circle", {
          cx: "32",
          cy: "32",
          r: "22",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "4",
        }),
        svgEl("circle", {
          cx: "32",
          cy: "32",
          r: "10",
          fill: "none",
          stroke: "currentColor",
          "stroke-width": "3.5",
        }),
        svgEl("line", { x1: "32", y1: "4", x2: "32", y2: "16", stroke: "currentColor", "stroke-width": "3.5" }),
        svgEl("line", { x1: "32", y1: "48", x2: "32", y2: "60", stroke: "currentColor", "stroke-width": "3.5" }),
        svgEl("line", { x1: "4", y1: "32", x2: "16", y2: "32", stroke: "currentColor", "stroke-width": "3.5" }),
        svgEl("line", { x1: "48", y1: "32", x2: "60", y2: "32", stroke: "currentColor", "stroke-width": "3.5" }),
      );
    }
    return svg;
  }

  let deps = {
    api: null,
    toast: () => {},
    askConfirm: async () => false,
    onLensChanged: async () => {},
    onOpenLensSetup: () => {},
  };

  const state = {
    active_id: "110mm",
    default_id: "110mm",
    active: null,
    hardware_requires_cor: false,
    lenses: [],
    editing: null, // null = creating new; lens object = editing existing
    uploadTarget: null,
    wizard: null, // { action, target, current, step, ack1, ack2, typed, onCommit }
  };

  function byName(name) {
    return state.lenses.find((item) => item.name === name) || null;
  }

  function applyPayload(payload) {
    if (!payload) return;
    state.active_id = payload.active_id || "110mm";
    state.default_id = payload.default_id || "110mm";
    state.active = payload.active || byName(state.active_id);
    state.hardware_requires_cor = Boolean(payload.hardware_requires_cor);
    state.lenses = Array.isArray(payload.lenses) ? payload.lenses : [];
    renderLensesCard();
    if (state.active) {
      updateActivePill({
        id: state.active.name,
        display_name: state.active.display_name,
        face_mm: [state.active.face_width_mm, state.active.face_height_mm],
        field_size_mm: state.active.field_size_mm,
        focal_distance_mm: state.active.focal_distance_mm,
        cor_label: state.active.cor_label,
        has_cor: state.active.cor_source !== "none",
        is_default: state.active.name === state.default_id,
      });
    }
  }

  async function refresh() {
    if (!deps.api) return;
    try {
      const data = await deps.api("GET", "/api/v1/lenses");
      applyPayload(data);
    } catch (error) {
      const list = $("lenses-list");
      if (list) list.replaceChildren(el("p", { class: "error", text: error.message }));
    }
  }

  function updateActivePill(summary) {
    const pill = $("active-lens-pill");
    if (!pill || !summary) return;
    pill.hidden = false;
    const w = fmt(summary.face_mm[0], 0);
    const h = fmt(summary.face_mm[1], 0);
    const focus = fmt(summary.focal_distance_mm, 0);
    const nonDefault = summary.is_default === false;
    pill.dataset.nonDefault = String(nonDefault);
    pill.title = `${summary.display_name} — ${w} × ${h} mm work area, ~${focus} mm focus height. Click to manage lenses.`;
    pill.replaceChildren(
      hazardSvg(nonDefault ? "damage" : "lens"),
      el("span", {
        text: nonDefault
          ? `Lens: ${w} × ${h} mm · ${focus} mm focus`
          : `Lens: ${w} × ${h} mm`,
      }),
    );
  }

  function corBadge(lens) {
    const hasCor = lens.cor_source && lens.cor_source !== "none";
    if (hasCor) {
      return el("span", {
        class: "badge ok",
        text: `.cor: ${lens.cor_label || "loaded"}`,
        title: lens.cor_sha256 ? `SHA-256 ${lens.cor_sha256.slice(0, 12)}…` : "",
      });
    }
    return el("span", {
      class: state.hardware_requires_cor ? "badge danger" : "badge suggested",
      text: state.hardware_requires_cor ? "Missing .cor (required)" : "No .cor (sim ok)",
    });
  }

  function renderLensesCard() {
    const list = $("lenses-list");
    if (!list) return;
    list.replaceChildren(
      ...state.lenses.map((lens) => {
        const isActive = lens.name === state.active_id;
        const hasCor = lens.cor_source && lens.cor_source !== "none";
        const needsCor = state.hardware_requires_cor && !hasCor;

        const badges = [corBadge(lens)];
        if (isActive) badges.unshift(el("span", { class: "badge active-lens", text: "Active lens" }));
        if (lens.builtin && lens.edited) badges.push(el("span", { class: "badge custom", text: "Modified" }));
        if (!lens.builtin) badges.push(el("span", { class: "badge custom", text: "Custom" }));

        const specs = [
          `Work area ${fmt(lens.face_width_mm, 1)} × ${fmt(lens.face_height_mm, 1)} mm`,
          `Field ${fmt(lens.field_size_mm, 1)} mm`,
          `Focus ~${fmt(lens.focal_distance_mm, 0)} mm`,
          `Red offset (${fmt(lens.red_offset_mm[0], 1)}, ${fmt(lens.red_offset_mm[1], 1)}) mm`,
        ].join(" · ");

        const actions = [];
        if (!isActive) {
          actions.push(
            el("button", {
              type: "button",
              class: needsCor ? "small" : "small primary",
              text: "Switch to this lens",
              "data-lens-switch": lens.name,
              onclick: () => {
                if (needsCor) {
                  deps.toast(
                    `Upload ${lens.name}'s .cor file first (such as jcz200.cor from your USB drive) before activating in hardware mode.`,
                    "error",
                  );
                  return;
                }
                openSafetyWizard({
                  action: "switch",
                  target: lens,
                  current: state.active || lens,
                  onCommit: async (confirmBody) => {
                    const saved = await deps.api("POST", "/api/v1/lenses/select", {
                      lens: lens.name,
                      ...confirmBody,
                    });
                    applyPayload(saved);
                    await deps.onLensChanged();
                    deps.toast(
                      `Active lens switched to ${lens.display_name}. Verify ~${fmt(lens.focal_distance_mm, 0)} mm focus height before firing.`,
                      "ok",
                    );
                  },
                });
              },
            }),
          );
        }
        actions.push(
          el("button", {
            type: "button",
            class: "small",
            text: hasCor ? "Replace .cor" : "Upload .cor",
            "data-lens-cor": lens.name,
            onclick: () => triggerCorUpload(lens.name),
          }),
          el("button", {
            type: "button",
            class: "small",
            text: "Edit",
            "data-lens-edit": lens.name,
            onclick: () => openEditDialog(lens),
          }),
        );
        if (lens.builtin && lens.edited) {
          actions.push(
            el("button", {
              type: "button",
              class: "small quiet",
              text: "Reset",
              onclick: () => resetLens(lens),
            }),
          );
        }
        if (!lens.builtin && !isActive) {
          actions.push(
            el("button", {
              type: "button",
              class: "small danger",
              text: "Delete",
              onclick: () => deleteLens(lens),
            }),
          );
        }

        return el(
          "li",
          { class: isActive ? "lens-item active" : "lens-item", "data-lens": lens.name },
          el(
            "div",
            { class: "lens-item-head" },
            el("strong", { text: lens.display_name }),
            el("div", { class: "lens-badges" }, ...badges),
          ),
          el("p", { class: "lens-specs", text: specs }),
          lens.note ? el("p", { class: "lens-note", text: lens.note }) : null,
          el("div", { class: "lens-actions" }, ...actions),
        );
      }),
    );
  }

  function triggerCorUpload(lensName) {
    state.uploadTarget = lensName;
    const input = $("lens-cor-file");
    if (!input) return;
    input.value = "";
    input.click();
  }

  async function handleCorFile(file) {
    const lensName = state.uploadTarget;
    state.uploadTarget = null;
    if (!lensName || !file) return;
    try {
      const saved = await deps.api(
        "POST",
        `/api/v1/lenses/${encodeURIComponent(lensName)}/cor`,
        file,
        {
          "X-Filename": encodeURIComponent(file.name),
          "Content-Type": "application/octet-stream",
        },
      );
      applyPayload(saved);
      const cor = saved.cor || {};
      const implied = cor.implied_field_mm ? ` (implied field ${fmt(cor.implied_field_mm, 1)} mm)` : "";
      deps.toast(`Saved ${file.name}${implied} to ${lensName}.`, "ok");
      if (lensName === state.active_id) await deps.onLensChanged();
    } catch (error) {
      deps.toast(error.message, "error");
    }
  }

  async function resetLens(lens) {
    const isActive = lens.name === state.active_id;
    const run = async (confirmBody) => {
      const saved = await deps.api(
        "POST",
        `/api/v1/lenses/${encodeURIComponent(lens.name)}/reset`,
        confirmBody || {},
      );
      applyPayload(saved);
      if (isActive) await deps.onLensChanged();
      deps.toast(`Reset ${lens.display_name} to factory defaults.`, "ok");
    };
    if (!isActive) {
      const ok = await deps.askConfirm(`Reset "${lens.display_name}" back to its default geometry?`, "Reset", "Keep");
      if (!ok) return;
      try {
        await run({});
      } catch (error) {
        deps.toast(error.message, "error");
      }
      return;
    }
    const defaultWidth = lens.name === "200mm" ? 200 : 90;
    openSafetyWizard({
      action: "reset",
      target: { ...lens, face_width_mm: defaultWidth, face_height_mm: defaultWidth },
      current: state.active || lens,
      onCommit: run,
    });
  }

  async function deleteLens(lens) {
    const ok = await deps.askConfirm(`Delete custom lens profile "${lens.display_name}"?`, "Delete", "Keep");
    if (!ok) return;
    try {
      const saved = await deps.api("POST", `/api/v1/lenses/${encodeURIComponent(lens.name)}/delete`, {});
      applyPayload(saved);
      deps.toast(`Deleted "${lens.display_name}".`, "ok");
    } catch (error) {
      deps.toast(error.message, "error");
    }
  }

  // ------------------------------------------------------------------ Edit / Create Dialog

  function openEditDialog(lens) {
    state.editing = lens || null;
    const d = lens || {
      name: "",
      display_name: "",
      focal_distance_mm: 203,
      field_size_mm: 125,
      face_width_mm: 110,
      face_height_mm: 110,
      engrave_window_mm: [1, 1, 109, 109],
      window_mm: [-55, -55, 55, 55],
      centre_mm: [0, 0],
      rotation_deg: 0,
      scale_x: 1,
      scale_y: 1,
      swap_xy: true,
      flip_x: false,
      flip_y: false,
      red_offset_mm: [0, 0],
      red_scale: [1, 1],
      note: "",
    };
    $("lens-edit-title").textContent = lens ? `Edit ${lens.display_name}` : "New lens profile";
    $("lens-ed-name").value = d.display_name || "";
    $("lens-ed-focus").value = String(d.focal_distance_mm);
    $("lens-ed-field").value = String(d.field_size_mm);
    $("lens-ed-face-w").value = String(d.face_width_mm);
    $("lens-ed-face-h").value = String(d.face_height_mm);
    const margin = Math.max(0.5, Number(d.engrave_window_mm ? d.engrave_window_mm[0] : 1));
    $("lens-ed-margin").value = fmt(margin, 1);
    $("lens-ed-scale-x").value = String(d.scale_x);
    $("lens-ed-scale-y").value = String(d.scale_y);
    $("lens-ed-red-x").value = String(d.red_offset_mm[0]);
    $("lens-ed-red-y").value = String(d.red_offset_mm[1]);
    $("lens-ed-swap").checked = Boolean(d.swap_xy);
    $("lens-ed-flip-x").checked = Boolean(d.flip_x);
    $("lens-ed-flip-y").checked = Boolean(d.flip_y);
    $("lens-ed-note").value = d.note || "";
    $("lens-edit-error").textContent = "";
    const dlg = $("lens-edit-dialog");
    if (dlg && !dlg.open) dlg.showModal();
  }

  function closeEditDialog() {
    const dlg = $("lens-edit-dialog");
    if (dlg && dlg.open) dlg.close();
  }

  function readEditPayload() {
    const display_name = $("lens-ed-name").value.trim();
    const focal_distance_mm = Number($("lens-ed-focus").value);
    const field_size_mm = Number($("lens-ed-field").value);
    const face_width_mm = Number($("lens-ed-face-w").value);
    const face_height_mm = Number($("lens-ed-face-h").value);
    const margin = Math.max(0, Number($("lens-ed-margin").value) || 0);
    const scale_x = Number($("lens-ed-scale-x").value);
    const scale_y = Number($("lens-ed-scale-y").value);
    const red_x = Number($("lens-ed-red-x").value);
    const red_y = Number($("lens-ed-red-y").value);
    const swap_xy = $("lens-ed-swap").checked;
    const flip_x = $("lens-ed-flip-x").checked;
    const flip_y = $("lens-ed-flip-y").checked;
    const note = $("lens-ed-note").value.trim();

    if (!display_name) throw new Error("Enter a display name for this lens.");
    if (!(face_width_mm >= 10 && face_width_mm <= field_size_mm)) {
      throw new Error("Work area width must be between 10 mm and the galvo field size.");
    }
    if (!(face_height_mm >= 10 && face_height_mm <= field_size_mm)) {
      throw new Error("Work area height must be between 10 mm and the galvo field size.");
    }
    if (margin * 2 >= Math.min(face_width_mm, face_height_mm)) {
      throw new Error("Edge margin is too large for the work area.");
    }
    const hw = Math.min(field_size_mm / 2, Math.max(face_width_mm / 2, 10));
    const hh = Math.min(field_size_mm / 2, Math.max(face_height_mm / 2, 10));
    return {
      display_name,
      focal_distance_mm,
      field_size_mm,
      face_width_mm,
      face_height_mm,
      engrave_window_mm: [margin, margin, face_width_mm - margin, face_height_mm - margin],
      window_mm: [-hw, -hh, hw, hh],
      centre_mm: [0, 0],
      rotation_deg: 0,
      scale_x,
      scale_y,
      swap_xy,
      flip_x,
      flip_y,
      red_offset_mm: [red_x, red_y],
      red_scale: [1, 1],
      note,
    };
  }

  async function saveEditDialog() {
    const err = $("lens-edit-error");
    err.textContent = "";
    let body;
    try {
      body = readEditPayload();
    } catch (error) {
      err.textContent = error.message;
      return;
    }
    const editing = state.editing;
    if (!editing) {
      try {
        const saved = await deps.api("POST", "/api/v1/lenses", body);
        applyPayload(saved);
        closeEditDialog();
        deps.toast(`Created lens profile "${body.display_name}".`, "ok");
      } catch (error) {
        err.textContent = error.message;
      }
      return;
    }
    const isActive = editing.name === state.active_id;
    if (!isActive) {
      try {
        const saved = await deps.api("POST", `/api/v1/lenses/${encodeURIComponent(editing.name)}`, body);
        applyPayload(saved);
        closeEditDialog();
        deps.toast(`Updated "${body.display_name}".`, "ok");
      } catch (error) {
        err.textContent = error.message;
      }
      return;
    }
    // Editing the currently active lens requires the full 3-step safety wizard!
    closeEditDialog();
    openSafetyWizard({
      action: "edit-active",
      target: { ...editing, ...body },
      current: state.active || editing,
      onCommit: async (confirmBody) => {
        const saved = await deps.api("POST", `/api/v1/lenses/${encodeURIComponent(editing.name)}`, {
          ...body,
          ...confirmBody,
        });
        applyPayload(saved);
        await deps.onLensChanged();
        deps.toast(`Updated active lens "${body.display_name}".`, "ok");
      },
    });
  }

  // --------------------------------------------------------- 3-Step Back-to-Back Safety Wizard

  function openSafetyWizard({ action, target, current, onCommit }) {
    state.wizard = {
      action,
      target,
      current,
      step: 1,
      ack1: false,
      ack2: false,
      typed: "",
      busy: false,
      error: "",
      onCommit,
    };
    renderWizard();
    const dlg = $("lens-wizard-dialog");
    if (dlg && !dlg.open) dlg.showModal();
  }

  function closeSafetyWizard() {
    state.wizard = null;
    const dlg = $("lens-wizard-dialog");
    if (dlg && dlg.open) dlg.close();
  }

  function renderWizard() {
    const w = state.wizard;
    if (!w) return;
    const t = w.target;
    const c = w.current || t;
    const expectedWidth = String(Math.round(Number(t.face_width_mm)));

    // Step indicator pills
    const stepsEl = $("lens-wiz-steps");
    const stepLabels = ["1. Hardware & Beam", "2. Focus & Galvo", "3. Lock In"];
    stepsEl.replaceChildren(
      ...stepLabels.map((label, idx) => {
        const num = idx + 1;
        const cls = num === w.step ? "wiz-step current" : num < w.step ? "wiz-step is-done" : "wiz-step";
        return el("span", { class: cls, text: label });
      }),
    );

    const iconSlot = $("lens-wiz-icon");
    const titleEl = $("lens-wiz-title");
    const bodyEl = $("lens-wiz-body");
    const errEl = $("lens-wiz-error");
    const backBtn = $("lens-wiz-back");
    const nextBtn = $("lens-wiz-next");

    errEl.textContent = w.error || "";
    backBtn.hidden = w.step === 1;
    backBtn.disabled = w.busy;

    if (w.step === 1) {
      iconSlot.replaceChildren(hazardSvg("damage"));
      iconSlot.dataset.tone = "danger";
      titleEl.textContent = "Step 1 of 3 — Hardware Damage & Beam Hazard";

      const check = el("input", {
        type: "checkbox",
        id: "wiz-ack-1",
        checked: w.ack1,
        onchange: (ev) => {
          w.ack1 = ev.target.checked;
          w.error = "";
          renderWizard();
        },
      });
      bodyEl.replaceChildren(
        el(
          "div",
          { class: "wiz-callout danger" },
          el("strong", { text: "Wrong lens + wrong galvo profile can damage your laser and workpiece." }),
          el("p", {
            text:
              "If the software commands a 200 mm galvo sweep while the 110 mm lens is still screwed onto the head (or vice versa), the beam can clip inside the lens barrel, distort wildly, or fire badly out of focus.",
          }),
        ),
        el(
          "ul",
          { class: "wiz-list" },
          el("li", {
            text: "Power OFF the laser completely before touching or unscrewing the F-theta lens (an exposed head emits an unfocused Class 4 1064 nm beam).",
          }),
          el("li", {
            text: `Physically install the matching lens for "${t.display_name}" and cap the removed lens to keep dust off the optics.`,
          }),
          el("li", { text: "Keep OD 6+ 1064 nm safety goggles on before switching power back on." }),
        ),
        el(
          "label",
          { class: "wiz-check" },
          check,
          el("span", {
            text: `I have powered OFF the laser and physically installed the "${t.display_name}" lens on the scan head.`,
          }),
        ),
      );
      nextBtn.textContent = "Continue to Step 2 →";
      nextBtn.className = "primary";
      nextBtn.disabled = !w.ack1 || w.busy;
    } else if (w.step === 2) {
      iconSlot.replaceChildren(hazardSvg("focus"));
      iconSlot.dataset.tone = "warn";
      titleEl.textContent = "Step 2 of 3 — Re-Adjust Z-Height Focus & Galvo Calibration";

      const compareRows = [
        [
          "Work area",
          `${fmt(c.face_width_mm, 1)} × ${fmt(c.face_height_mm, 1)} mm`,
          `${fmt(t.face_width_mm, 1)} × ${fmt(t.face_height_mm, 1)} mm`,
        ],
        ["Galvo field", `${fmt(c.field_size_mm, 1)} mm`, `${fmt(t.field_size_mm, 1)} mm`],
        ["Correction (.cor)", c.cor_label || "none", t.cor_label || "none"],
        ["Focal height", `~${fmt(c.focal_distance_mm, 0)} mm`, `~${fmt(t.focal_distance_mm, 0)} mm`],
        [
          "Red-dot offset",
          `(${fmt(c.red_offset_mm[0], 1)}, ${fmt(c.red_offset_mm[1], 1)}) mm`,
          `(${fmt(t.red_offset_mm[0], 1)}, ${fmt(t.red_offset_mm[1], 1)}) mm`,
        ],
      ];

      const check = el("input", {
        type: "checkbox",
        id: "wiz-ack-2",
        checked: w.ack2,
        onchange: (ev) => {
          w.ack2 = ev.target.checked;
          w.error = "";
          renderWizard();
        },
      });
      bodyEl.replaceChildren(
        el(
          "table",
          { class: "wiz-compare" },
          el(
            "thead",
            null,
            el("tr", null, el("th", { text: "Setting" }), el("th", { text: "Current" }), el("th", { text: "New lens" })),
          ),
          el(
            "tbody",
            null,
            ...compareRows.map(([k, oldV, newV]) =>
              el(
                "tr",
                { class: oldV !== newV ? "changed" : "" },
                el("th", { text: k }),
                el("td", { text: oldV }),
                el("td", { text: newV }),
              ),
            ),
          ),
        ),
        el(
          "div",
          { class: "wiz-callout warn" },
          el("strong", { text: "Do not trust the 3 red focus dots after changing lenses!" }),
          el("p", {
            text: `On the ComMarker B4, the two auxiliary red focus pointers are factory-aimed for the 110 mm lens (~203 mm) only. For "${t.display_name}", raise or lower the Z-column and measure ~${fmt(t.focal_distance_mm, 0)} mm with a ruler from the bottom edge of the laser head to the top surface of your workpiece.`,
          }),
        ),
        el(
          "label",
          { class: "wiz-check" },
          check,
          el("span", {
            text: `I will re-adjust the Z-column focus height (~${fmt(t.focal_distance_mm, 0)} mm) and verify the red-light outline on scrap before firing.`,
          }),
        ),
      );
      nextBtn.textContent = "Continue to Step 3 →";
      nextBtn.className = "primary";
      nextBtn.disabled = !w.ack2 || w.busy;
    } else {
      iconSlot.replaceChildren(hazardSvg("lock"));
      iconSlot.dataset.tone = "danger";
      titleEl.textContent = "Step 3 of 3 — Final Confirmation & Galvo Reset";

      const input = el("input", {
        type: "text",
        id: "wiz-confirm-width",
        class: "wiz-type-input",
        autocomplete: "off",
        inputmode: "numeric",
        placeholder: expectedWidth,
        value: w.typed,
        oninput: (ev) => {
          w.typed = ev.target.value;
          w.error = "";
          const ok = w.typed.trim() === expectedWidth;
          nextBtn.disabled = !ok || w.busy;
        },
      });
      bodyEl.replaceChildren(
        el(
          "ul",
          { class: "wiz-list" },
          el("li", {
            text: "Any active red-light preview will stop and the station will reset its USB controller link so all 4,225 .cor correction table entries upload fresh.",
          }),
          el("li", {
            text: "Waiting jobs compiled for the previous work area will be re-checked and rejected if their dimensions no longer match.",
          }),
          el("li", {
            text: `The browser canvas and Test Grid will immediately resize to ${fmt(t.face_width_mm, 1)} × ${fmt(t.face_height_mm, 1)} mm.`,
          }),
        ),
        el(
          "label",
          { class: "wiz-type-field" },
          el("span", { text: `Type ${expectedWidth} (the new work-area width in mm) to confirm:` }),
          input,
        ),
      );
      nextBtn.textContent = w.busy ? "Applying…" : `Activate ${t.display_name}`;
      nextBtn.className = "danger-solid";
      nextBtn.disabled = w.typed.trim() !== expectedWidth || w.busy;
      setTimeout(() => {
        if (document.activeElement !== input) input.focus({ preventScroll: true });
      }, 20);
    }
  }

  async function advanceWizard() {
    const w = state.wizard;
    if (!w || w.busy) return;
    if (w.step === 1) {
      if (!w.ack1) return;
      w.step = 2;
      renderWizard();
      return;
    }
    if (w.step === 2) {
      if (!w.ack2) return;
      w.step = 3;
      renderWizard();
      return;
    }
    const expectedWidth = String(Math.round(Number(w.target.face_width_mm)));
    if (w.typed.trim() !== expectedWidth) return;
    w.busy = true;
    w.error = "";
    renderWizard();
    try {
      await w.onCommit({
        confirmed_steps: 3,
        typed_width: Number(expectedWidth),
      });
      closeSafetyWizard();
    } catch (error) {
      w.busy = false;
      w.error = error.message;
      renderWizard();
    }
  }

  function init(options) {
    deps = { ...deps, ...options };
    const pill = $("active-lens-pill");
    if (pill) {
      pill.addEventListener("click", () => deps.onOpenLensSetup());
    }
    const newBtn = $("lens-new-btn");
    if (newBtn) newBtn.addEventListener("click", () => openEditDialog(null));
    const corInput = $("lens-cor-file");
    if (corInput) {
      corInput.addEventListener("change", () => {
        const file = corInput.files && corInput.files[0];
        if (file) handleCorFile(file);
      });
    }
    const editClose = $("lens-edit-close");
    if (editClose) editClose.addEventListener("click", closeEditDialog);
    const editCancel = $("lens-edit-cancel");
    if (editCancel) editCancel.addEventListener("click", closeEditDialog);
    const editSave = $("lens-edit-save");
    if (editSave) editSave.addEventListener("click", saveEditDialog);

    const wizClose = $("lens-wiz-close");
    if (wizClose) wizClose.addEventListener("click", closeSafetyWizard);
    const wizCancel = $("lens-wiz-cancel");
    if (wizCancel) wizCancel.addEventListener("click", closeSafetyWizard);
    const wizBack = $("lens-wiz-back");
    if (wizBack) {
      wizBack.addEventListener("click", () => {
        if (state.wizard && state.wizard.step > 1 && !state.wizard.busy) {
          state.wizard.step -= 1;
          state.wizard.error = "";
          renderWizard();
        }
      });
    }
    const wizNext = $("lens-wiz-next");
    if (wizNext) wizNext.addEventListener("click", advanceWizard);

    const bannerIcon = $("lenses-warn-icon");
    if (bannerIcon) bannerIcon.replaceChildren(hazardSvg("damage"));
  }

  const LaserLenses = {
    init,
    refresh,
    updateActivePill,
    hazardSvg,
  };
  root.LaserLenses = LaserLenses;
  if (typeof module === "object" && module.exports) module.exports = LaserLenses;
})(typeof window !== "undefined" ? window : globalThis);
