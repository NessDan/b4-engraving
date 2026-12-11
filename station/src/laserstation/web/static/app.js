// The engraving station's web page. Plain JavaScript, no build step, no libraries.
//
// It reads the station through the page's JSON API (laserstation/web/server.py) and never
// writes HTML from data: every element is made with createElement and filled with
// textContent, and an uploaded SVG is shown only through <image>, never inlined.
// Nothing here can start, arm or fire the laser: only the foot pedal at the machine does.
"use strict";

const SVG_NS = "http://www.w3.org/2000/svg";
const POLL_MS = 1500;

// laserctl status's own words for each state (laserstation/cli.py, _MODES).
const MODE_WORDS = {
  starting: "Starting up.",
  not_commissioned: "Not set up for this laser yet.",
  laser_off: "Laser off.",
  not_armed: "Laser on; the pedal is not live.",
  armed: "Armed: the pedal is live.",
  preview: "Red dot on.",
  holding: "The pedal is being held: about to engrave.",
  releasing: "The hold is done: lift your foot to engrave.",
  marking: "Engraving.",
  fault: "Fault.",
  not_running: "Not running.",
};

const STAGE_WORDS = {
  sent: "Sent: waiting for the station to take it.",
  taken: "The station is checking it.",
  received: "The station has it.",
  queued: "Waiting its turn.",
  ready: "Next at the machine.",
  previewing: "Red outline on.",
  marking: "At the pedal.",
  started: "Engraving.",
  done: "Done.",
  rejected: "Refused by the station.",
  failed: "Not engraved: it could not be prepared.",
  cancelled: "Cancelled.",
  interrupted: "Interrupted: look at the blank.",
  lost: "No word from the station.",
  finished: "Finished.",
};

// The stage in a word or two, for the chip on a job card; the sentence above stays under it.
const STAGE_CHIPS = {
  sent: ["sent", ""],
  taken: ["checking", ""],
  received: ["received", ""],
  queued: ["waiting", ""],
  ready: ["next", "next"],
  previewing: ["red outline", "live"],
  marking: ["at the pedal", "live"],
  started: ["engraving", "live"],
  done: ["done", "ok"],
  rejected: ["refused", "bad"],
  failed: ["not engraved", "bad"],
  cancelled: ["cancelled", ""],
  interrupted: ["interrupted", "bad"],
  lost: ["no word", "bad"],
  finished: ["finished", ""],
};

// Which of the four steps at the machine the station's mode lights (the spec's own mapping).
const STEP_OF_MODE = { armed: 2, preview: 3, holding: 3, releasing: 3, marking: 3 };
const HOT_MODES = new Set(["holding", "releasing", "marking", "fault"]);
const LIVE_MODES = new Set(["armed", "preview"]);
const IDLE_MODES = new Set(["laser_off", "not_armed", "not_running", "starting"]);

// The work area's colours from the material's name: a whole word of the name or the display
// name (so "textured black" is black, never red). Anything else is bare aluminium. `etched` is
// the tone the laser leaves: pale on anodised colours, and dark (`mark: "dark"`) on the bare
// metals a fibre laser darkens, such as stainless steel, brass, copper and titanium. Shared with
// the editor as window.LaserPalette.
const LaserPalette = (() => {
  const COLOURS = {
    gold: { base: "#c69a3f", light: "#e6c873", dark: "#8a6620", etched: "#f6eed8" },
    black: { base: "#2b2a2c", light: "#4a494d", dark: "#161517", etched: "#dcdad5" },
    brown: { base: "#6e4b36", light: "#8a624a", dark: "#4d3222", etched: "#24150c", mark: "dark" },
    tan: { base: "#c49a6c", light: "#ddb88c", dark: "#967047", etched: "#3b2311", mark: "dark" },
    slate: { base: "#3a3f45", light: "#565c64", dark: "#23262a", etched: "#e5e3dc" },
    white: { base: "#e7e4dc", light: "#f7f5f0", dark: "#c5c1b7", etched: "#2b2927", mark: "dark" },
    silver: { base: "#a9acb1", light: "#d4d6d9", dark: "#7c8086", etched: "#f5f5f3" },
    red: { base: "#b3262d", light: "#da4b51", dark: "#7a151a", etched: "#f6dcd8" },
    blue: { base: "#2457a8", light: "#4d7fd3", dark: "#153a77", etched: "#dce5f4" },
    green: { base: "#2e7d44", light: "#52a666", dark: "#1b5229", etched: "#dcecdd" },
    purple: { base: "#6b3e9c", light: "#9065c2", dark: "#46256d", etched: "#e8ddf2" },
    pink: { base: "#d6568f", light: "#ef86b4", dark: "#a1346a", etched: "#f9dfea" },
    orange: { base: "#e0661c", light: "#f59150", dark: "#a5450c", etched: "#fae2d1" },
    aluminium: { base: "#c9c7c2", light: "#e6e4df", dark: "#9d9b96", etched: "#fbfaf7" },
    // bare metals: the mark is darker than the surface
    steel: { base: "#b7babd", light: "#e2e4e6", dark: "#868a8f", etched: "#34373b", mark: "dark" },
    brass: { base: "#c9a54a", light: "#e8cf86", dark: "#8f7128", etched: "#3b2d10", mark: "dark" },
    copper: { base: "#bf7347", light: "#e29d73", dark: "#84482a", etched: "#3a1c0d", mark: "dark" },
    titanium: { base: "#9c9a95", light: "#c8c6c1", dark: "#6d6b67", etched: "#242322", mark: "dark" },
  };
  const WORDS = {
    gold: "gold",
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
    silver: "silver",
    grey: "silver",
    gray: "silver",
    aluminium: "aluminium",
    aluminum: "aluminium",
    red: "red",
    blue: "blue",
    green: "green",
    purple: "purple",
    violet: "purple",
    pink: "pink",
    orange: "orange",
    stainless: "steel",
    steel: "steel",
    inox: "steel",
    brass: "brass",
    copper: "copper",
    titanium: "titanium",
  };
  function forMaterial(name, displayName) {
    const words = `${name || ""} ${displayName || ""}`.toLowerCase().split(/[^a-z]+/);
    const found = words.find((word) => Object.prototype.hasOwnProperty.call(WORDS, word));
    return { mark: "light", ...COLOURS[found ? WORDS[found] : "aluminium"] };
  }
  return { forMaterial };
})();
window.LaserPalette = LaserPalette;

// Sets the work area's colours as CSS variables on a node (and so on everything inside it), and
// whether the mark is darker than the surface, for the job and saved-design pictures.
function paintPart(node, palette) {
  node.dataset.mark = palette.mark === "dark" ? "dark" : "light";
  node.style.setProperty("--part-base", palette.base);
  node.style.setProperty("--part-light", palette.light);
  node.style.setProperty("--part-dark", palette.dark);
  node.style.setProperty("--part-etched", palette.etched);
}

const state = {
  tab: "main",
  paused: false,
  storeId: "",
  jobsKey: "",
  jobs: [],
  face: { width_mm: 90, height_mm: 90, window_mm: [1, 1, 89, 89] },
  materials: [],
  limits: {},
};

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

// ------------------------------------------------------------------------------ helpers

function $(id) {
  return document.getElementById(id);
}

function el(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children) if (child !== null && child !== undefined) node.append(child);
  return node;
}

// Writes only a change: live regions (the station's sentence, an alert) speak each write, and the
// poll comes every 1.5 s.
function setText(node, text) {
  const value = String(text);
  if (node.textContent !== value) node.textContent = value;
}

function fmt(value, digits) {
  const text = Number(value).toFixed(digits);
  return digits > 0 ? text.replace(/\.?0+$/, "") : text;
}

function ago(seconds) {
  if (seconds < 90) return `${Math.round(seconds)} s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  if (seconds < 172800) return `${Math.round(seconds / 3600)} h`;
  return `${Math.round(seconds / 86400)} days`;
}

function when(iso) {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}

function shortWhen(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const time = date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (date.toDateString() === new Date().toDateString()) return time;
  return `${date.toLocaleDateString([], { day: "numeric", month: "short" })} ${time}`;
}

function icon(name) {
  return el("span", { class: `icon i-${name}`, "aria-hidden": "true" });
}

// What just happened, bottom centre, for 4 s. kind: "ok", "error" or "info" (no icon).
// toast("") takes every toast away at once.
function toast(text, kind) {
  const box = $("toasts");
  if (!text) {
    for (const node of box.children) dismissToast(node);
    return null;
  }
  const node = el(
    "div",
    { class: kind === "error" ? "toast error" : "toast" },
    kind === "error" ? icon("alert") : kind === "ok" ? icon("check") : null,
    el("span", { text }),
  );
  box.append(node);
  while (box.children.length > 3) box.firstElementChild.remove();
  node.timer = setTimeout(() => dismissToast(node), 4000);
  node.addEventListener("click", () => dismissToast(node));
  return node;
}

function dismissToast(node) {
  clearTimeout(node.timer);
  node.classList.add("leaving");
  setTimeout(() => node.remove(), 240);
}

// Every request ends: a Pi that stops answering (Wi-Fi gone, the Pi restarting) gives up after
// `waitMs` with a sentence, so no busy state and no poll waits for ever. A conversion may take the
// child 60 s, so uploads and checks wait longer than the rest.
const WAIT_MS = 30000;
const LONG_WAIT_MS = 120000;

async function api(method, path, body, headers, waitMs) {
  const sent = { "X-Laserweb": "1", ...(headers || {}) };
  let payload;
  if (body instanceof Blob) payload = body;
  else if (body !== undefined) {
    sent["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const abort = window.AbortController ? new AbortController() : null;
  const timer = abort ? setTimeout(() => abort.abort(), waitMs || WAIT_MS) : 0;
  let response;
  let data = null;
  try {
    try {
      response = await fetch(path, {
        method,
        headers: sent,
        body: payload,
        cache: "no-store",
        signal: abort ? abort.signal : undefined,
      });
    } catch (error) {
      throw new ApiError(0, "The page cannot reach the Pi.");
    }
    try {
      data = await response.json();
    } catch (error) {
      if (abort && abort.signal.aborted) throw new ApiError(0, "The page cannot reach the Pi.");
      data = null;
    }
  } finally {
    clearTimeout(timer);
  }
  if (
    response.status === 401 &&
    path !== "/api/v1/login" &&
    !(path === "/api/v1/password" && data && data.error !== "Log in first.")
  ) {
    showLogin("");
  }
  if (!response.ok) {
    throw new ApiError(response.status, (data && data.error) || `The Pi answered ${response.status}.`);
  }
  return data;
}

// -------------------------------------------------------------------- logging in, tabs

function showLogin(note, noForm) {
  state.paused = true;
  // a dialog left open would sit above the login and make it unusable; the design stays as it is
  if ($("designs-sheet").open) closeDesigns();
  if ($("confirm").open || saved.answer) answerConfirm(false);
  closeSheet(true);
  $("onboarding").hidden = true;
  $("login").hidden = false;
  $("login-note").textContent = note;
  $("login-form").hidden = Boolean(noForm);
  $("page-main").hidden = true;
  $("page-grid").hidden = true;
  $("page-setup").hidden = true;
  $("tabs").hidden = true;
  $("station-state").hidden = true;
}

function showOnboarding() {
  state.paused = true;
  if ($("designs-sheet").open) closeDesigns();
  if ($("confirm").open || saved.answer) answerConfirm(false);
  closeSheet(true);
  $("login").hidden = true;
  $("onboarding").hidden = false;
  $("onboard-error").textContent = "";
  $("page-main").hidden = true;
  $("page-grid").hidden = true;
  $("page-setup").hidden = true;
  $("tabs").hidden = true;
  $("station-state").hidden = true;
}

function showPages() {
  state.paused = false;
  $("login").hidden = true;
  $("onboarding").hidden = true;
  $("tabs").hidden = false;
  $("station-state").hidden = false;
  showTab(state.tab);
}

function enterStudio(hasPassword) {
  $("logout").hidden = !hasPassword;
  showPages();
  if (design.editor) design.editor.refresh();
  dropLostImports();
  poll(true);
}

function showTab(name) {
  state.tab = name;
  for (const tab of document.querySelectorAll(".tab")) {
    tab.setAttribute("aria-pressed", String(tab.dataset.tab === name));
  }
  $("page-main").hidden = name !== "main";
  $("page-grid").hidden = name !== "grid";
  $("page-setup").hidden = name !== "setup";
  if (name === "grid" && window.LaserTestGrid) window.LaserTestGrid.refresh();
  if (name === "setup") {
    if (window.LaserLenses) window.LaserLenses.refresh();
    if (window.LaserControls) window.LaserControls.renderPresetsManager();
    loadSetup();
  }
}

function bindPages() {
  for (const tab of document.querySelectorAll(".tab")) {
    tab.addEventListener("click", () => showTab(tab.dataset.tab));
  }
  $("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    $("login-error").textContent = "";
    try {
      await api("POST", "/api/v1/login", { password: $("password").value });
      $("password").value = "";
      enterStudio(true);
    } catch (error) {
      $("login-error").textContent = error.message;
    }
  });
  $("onboard-none").addEventListener("click", async () => {
    $("onboard-error").textContent = "";
    $("onboard-none").disabled = true;
    $("onboard-save").disabled = true;
    try {
      await api("POST", "/api/v1/password", { mode: "none" });
      $("onboard-password").value = "";
      $("onboard-confirm").value = "";
      enterStudio(false);
      toast("Studio is open without a password.", "ok");
    } catch (error) {
      $("onboard-error").textContent = error.message;
    } finally {
      $("onboard-none").disabled = false;
      $("onboard-save").disabled = false;
    }
  });
  $("onboard-password-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    $("onboard-error").textContent = "";
    const pw = $("onboard-password").value;
    const confirm = $("onboard-confirm").value;
    if (pw.length < 8) {
      $("onboard-error").textContent = "A password needs at least 8 characters.";
      $("onboard-password").focus();
      return;
    }
    if (pw !== confirm) {
      $("onboard-error").textContent = "The two passwords do not match.";
      $("onboard-confirm").focus();
      return;
    }
    $("onboard-none").disabled = true;
    $("onboard-save").disabled = true;
    try {
      await api("POST", "/api/v1/password", { mode: "password", new_password: pw });
      $("onboard-password").value = "";
      $("onboard-confirm").value = "";
      enterStudio(true);
      toast("Studio password saved.", "ok");
    } catch (error) {
      $("onboard-error").textContent = error.message;
    } finally {
      $("onboard-none").disabled = false;
      $("onboard-save").disabled = false;
    }
  });
  $("logout").addEventListener("click", async () => {
    try {
      await api("POST", "/api/v1/logout", {});
    } finally {
      $("logout").hidden = true;
      showLogin("");
    }
  });
}

// ------------------------------------------------------------------------- the station

// The loop and an extra look after an action can overlap: only the newest answer is shown. A 503
// here is passing (the Pi busy, the spool unreadable); "no password set" is found at start.
let pollSeq = 0;
async function poll(once) {
  if (!state.paused) {
    const seq = ++pollSeq;
    try {
      const data = await api("GET", "/api/v1/status", undefined, undefined, 10000);
      if (seq === pollSeq && !state.paused) render(data);
    } catch (error) {
      if (seq === pollSeq && !state.paused && error.status !== 401) showUnreachable(error.message);
    }
  }
  if (!once) setTimeout(poll, POLL_MS);
}

function showUnreachable(message) {
  setText($("station-state"), "Not reachable.");
  $("station-state").dataset.mode = "not_running";
  setText($("station-message"), message);
  setText($("station-detail"), "");
  $("station-progress").hidden = true;
  $("machine-steps").hidden = true;
  $("station").classList.add("compact");
  $("station").dataset.tone = "";
}

function render(data) {
  $("version").textContent = `Version ${data.version}`;
  state.storeId = typeof data.store_id === "string" ? data.store_id : "";
  state.face = data.face;
  state.materials = data.materials;
  state.limits = data.limits || {};
  state.jobs = data.jobs;
  if (Object.keys(state.limits).length) rough.limits = state.limits;
  if (window.LaserControls) window.LaserControls.setContext({ limits: state.limits, materials: state.materials });
  if (window.LaserLenses) {
    window.LaserLenses.init({
      api,
      toast,
      askConfirm,
      onLensChanged: async () => {
        await poll(true);
        if (state.tab === "setup") loadSetup();
      },
      onOpenLensSetup: () => {
        showTab("setup");
        const card = $("lenses-card");
        if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
      },
    });
  }
  if (window.LaserTestGrid) {
    window.LaserTestGrid.setContext({ face: state.face, limits: state.limits, materials: state.materials });
  }
  if (data.active_lens && window.LaserLenses) {
    window.LaserLenses.updateActivePill(data.active_lens);
  }
  applyFace();
  syncDraftStorage();
  renderJobs(data.jobs);
  renderMaterials(data.settings_error);
  renderStation(data.station);
  syncRedPreview(data.preview_settings);
  if (design.mode === "edit") renderPreviewButton();
}

// Which step at the machine is lit: {past, now} (steps before `past` are done), or null when
// none of this page's jobs is at the machine. It follows the station only: its mode, its last
// outcome and the page's own job list (which the server keeps), never the page's memory, so a
// reload shows the same.
function machineSteps(station) {
  const job = station.job && station.job.job_id ? station.job : null;
  if (!station.running) return null;
  if (station.last_outcome === "done" && !job && station.mode !== "laser_off" && !STEP_OF_MODE[station.mode]) {
    const last = latestJob();
    return last && last.stage === "done" ? { past: 4, now: 4 } : null;
  }
  if (!job || !job.ours) return null;
  if (station.mode === "laser_off") return { past: 1, now: 1 };
  if (STEP_OF_MODE[station.mode]) return { past: STEP_OF_MODE[station.mode], now: STEP_OF_MODE[station.mode] };
  if (station.mode === "not_armed") return { past: 2, now: 0 };
  return { past: 1, now: 0 };
}

// The page's job that the station spoke of last (by its newest event).
function latestJob() {
  let best = null;
  let bestAt = "";
  for (const job of state.jobs || []) {
    const events = job.events || [];
    const at = events.length ? String(events[events.length - 1].at) : "";
    if (at > bestAt) {
      best = job;
      bestAt = at;
    }
  }
  return best;
}

function renderSteps(station) {
  const steps = machineSteps(station);
  const list = $("machine-steps");
  list.hidden = !steps;
  if (!steps) return false;
  for (const item of list.children) {
    const n = Number(item.dataset.step);
    item.classList.toggle("past", n < steps.past);
    item.classList.toggle("now", n === steps.now);
    item.classList.toggle("finished", n === 4 && steps.now === 4);
    if (n === steps.now) item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
  }
  return true;
}

// The job card of the job at the machine is outlined and shows the station's progress.
function renderActiveJob(station) {
  const job = station.job && station.job.job_id ? station.job : null;
  const marking = station.mode === "marking" && typeof station.progress === "number";
  for (const card of document.querySelectorAll(".job")) {
    const here = Boolean(job && card.dataset.jobId === job.job_id && card.dataset.attempt === String(job.attempt));
    card.classList.toggle("at-machine", here);
    const bar = card.querySelector(".progress");
    if (!bar) continue;
    bar.hidden = !(here && marking);
    if (here && marking) bar.firstChild.style.width = `${Math.round(station.progress * 100)}%`;
  }
}

function renderStation(station) {
  const chip = $("station-state");
  setText(chip, MODE_WORDS[station.mode] || station.mode);
  chip.dataset.mode = station.mode;
  const card = $("station");
  card.dataset.tone = HOT_MODES.has(station.mode) ? "hot" : LIVE_MODES.has(station.mode) ? "live" : "";
  const shown = renderSteps(station);
  const busy = station.job && station.job.job_id;
  card.classList.toggle("compact", !station.running || (!shown && !busy && IDLE_MODES.has(station.mode)));
  renderActiveJob(station);
  followBurn(station);
  setText($("station-message"), station.message);
  const detail = [];
  if (station.problem_detail) detail.push(station.problem_detail);
  if (!station.running) {
    detail.push(
      station.age_s === null
        ? "The station has not written its status here."
        : `Last heard from ${ago(station.age_s)} ago.`,
    );
  } else if (station.warming_up) {
    const left = typeof station.seconds_left === "number" ? Math.ceil(station.seconds_left) : null;
    detail.push(left && left > 0 ? `Warming up: ${left} s left.` : "Warming up.");
  } else if (station.can_button_arm) {
    detail.push("Laser is already on: press Button B on the Pi to arm without power cycling.");
  }
  const marking = station.mode === "marking" && typeof station.progress === "number";
  $("station-progress").hidden = !marking;
  if (marking) {
    $("station-bar").style.width = `${Math.round(station.progress * 100)}%`;
    const left = typeof station.seconds_left === "number" ? `, ${Math.ceil(station.seconds_left)} s left` : "";
    setText($("station-detail"), `${Math.round(station.progress * 100)} %${left}.`);
  } else {
    setText($("station-detail"), detail.join(" "));
  }
  setText($("station-next"), nextText(station));
  setText($("station-age"), station.running && station.age_s > 8 ? `${ago(station.age_s)} ago` : "");
}

function nextText(station) {
  const job = station.job;
  if (!job || !job.job_id) return station.queue_length ? `${station.queue_length} waiting at the station.` : "";
  const what = job.ours
    ? `"${job.label}"${job.attempt > 1 ? `, attempt ${job.attempt}` : ""}`
    : `a job made at the station (${job.job_id})`;
  const material = job.material ? ` on ${materialName(job.material)}` : "";
  return `At the machine: ${what}${material}.`;
}

function materialName(name) {
  const found = state.materials.find((m) => m.name === name);
  return found ? found.display_name : name;
}

// ---------------------------------------------------------------------------- the jobs

// Job cards are kept by job and attempt: a card is built again only when its own job changed,
// and only a new card rises in. Moving a card between the lists keeps it as it is.
const cards = new Map();

const WAITING_RANK = { started: 0, marking: 1, previewing: 2, ready: 3, queued: 4, received: 5, taken: 6, sent: 7 };

function renderJobs(jobs) {
  const key = JSON.stringify(jobs);
  if (key === state.jobsKey) return;
  state.jobsKey = key;
  const waiting = jobs
    .filter((job) => !job.finished)
    .sort((a, b) => {
      const ra = WAITING_RANK[a.stage] ?? 9;
      const rb = WAITING_RANK[b.stage] ?? 9;
      if (ra !== rb) return ra - rb;
      return String(a.created_at || "").localeCompare(String(b.created_at || ""));
    });
  const history = jobs.filter((job) => job.finished);
  const seen = new Set();
  const cardFor = (job) => {
    const id = `${job.job_id}/${job.attempt}`;
    seen.add(id);
    const json = JSON.stringify(job);
    const had = cards.get(id);
    if (had && had.json === json) return had.node;
    const node = jobItem(job);
    if (had) {
      node.className = had.node.className.replace(/\bfresh\b/, "").trim();
      node.classList.add("job");
      const oldPart = had.node.querySelector(".part");
      if (
        had.artwork === job.artwork &&
        had.material === job.material &&
        had.surface === (job.material_surface || "") &&
        oldPart
      ) {
        node.querySelector(".part").replaceWith(oldPart); // the artwork is not fetched again
      }
    } else {
      node.classList.add("fresh");
      // once it has risen it is settled: moving it later must not play the rise again
      setTimeout(() => node.classList.remove("fresh"), 400);
    }
    cards.set(id, {
      json,
      node,
      artwork: job.artwork,
      material: job.material,
      surface: job.material_surface || "",
    });
    return node;
  };
  // a card rebuilt under the keyboard gives the focus to the same button of the new card
  const active = document.activeElement;
  const was = active && active.closest ? active.closest(".job") : null;
  const at = was ? [...was.querySelectorAll("button")].indexOf(active) : -1;
  placeCards($("waiting"), waiting.map(cardFor));
  placeCards($("history"), history.map(cardFor));
  if (was && !was.isConnected) {
    const card = document.querySelector(
      `.job[data-job-id="${CSS.escape(was.dataset.jobId)}"][data-attempt="${CSS.escape(was.dataset.attempt)}"]`,
    );
    const buttons = card ? card.querySelectorAll("button") : [];
    const target = buttons[Math.min(at, buttons.length - 1)] || null;
    if (target) target.focus({ preventScroll: true });
  }
  for (const id of [...cards.keys()]) if (!seen.has(id)) cards.delete(id);
  $("waiting-empty").hidden = waiting.length > 0;
  $("history-empty").hidden = history.length > 0;
  $("waiting-count").textContent = waiting.length ? String(waiting.length) : "";
  $("history-count").textContent = history.length ? String(history.length) : "";
}

function placeCards(list, nodes) {
  const now = [...list.children];
  if (now.length === nodes.length && nodes.every((node, i) => now[i] === node)) return;
  list.replaceChildren(...nodes);
}

function jobItem(job) {
  const words = STAGE_WORDS[job.stage] || job.stage;
  const [chipText, tone] = STAGE_CHIPS[job.stage] || [job.stage, ""];
  const facts = [job.material_name];
  if (job.attempt > 1) facts.push(`attempt ${job.attempt}`);
  if (typeof job.estimate_s === "number") facts.push(`about ${Math.ceil(job.estimate_s)} s`);
  facts.push(shortWhen(job.created_at));
  let settingsLine = "";
  if (job.is_testgrid && job.grid_summary) {
    const g = job.grid_summary;
    settingsLine = `Test grid ${g.grid_id || ""} · ${g.cell_count || 0} cells`.trim();
  } else if (Array.isArray(job.passes) && job.passes.length && window.LaserControls) {
    settingsLine = window.LaserControls.summaryText(job.passes);
  }
  const buttons = el("div", { class: "buttons" });
  if (job.can_cancel) {
    buttons.append(
      el(
        "button",
        { type: "button", class: "quiet", onclick: () => cancelJob(job) },
        icon("x"),
        el("span", { text: job.cancel_asked ? "Cancel asked" : "Cancel" }),
      ),
    );
  }
  if (job.can_again) {
    buttons.append(
      el("button", { type: "button", onclick: () => againJob(job) }, icon("repeat"), el("span", { text: "Engrave again" })),
    );
  }
  if (job.has_design) {
    buttons.append(
      el("button", { type: "button", class: "quiet", onclick: () => openJobDesign(job) }, icon("edit"), el("span", { text: "Open in editor" })),
    );
  }
  const part = el("div", { class: "part" }, el("img", { src: job.artwork, alt: "", loading: "lazy" }));
  const mat = state.materials.find((m) => m.name === job.material);
  paintPart(
    part,
    LaserPalette.forMaterial(job.material_surface || (mat && mat.surface) || job.material, job.material_name),
  );
  return el(
    "li",
    { class: "job", "data-stage": job.stage, "data-tone": tone, "data-job-id": job.job_id, "data-attempt": String(job.attempt) },
    part,
    el(
      "div",
      { class: "job-body" },
      el(
        "div",
        { class: "job-top" },
        el("p", { class: "job-title", text: job.label }),
        el("span", { class: "stage", "data-tone": tone, text: chipText }),
      ),
      el("p", { class: "job-stage", text: job.detail ? `${words} ${job.detail}` : words }),
      el("p", { class: "job-facts", text: facts.join(" · ") }),
      settingsLine ? el("p", { class: "job-settings", text: settingsLine }) : null,
      el("div", { class: "progress", hidden: "" }, el("div", { class: "bar" })),
      buttons,
    ),
  );
}

// A double tap sends one request: a job's button does nothing while its request is out.
const jobBusy = new Set();

async function cancelJob(job) {
  const key = `cancel ${job.job_id}/${job.attempt}`;
  if (jobBusy.has(key)) return;
  jobBusy.add(key);
  try {
    const answer = await api("POST", `/api/v1/jobs/${job.job_id}/${job.attempt}/cancel`, {});
    toast(answer.message, "ok");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    jobBusy.delete(key);
  }
  poll(true);
}

async function againJob(job) {
  const key = `again ${job.job_id}`;
  if (jobBusy.has(key)) return;
  jobBusy.add(key);
  try {
    const answer = await api("POST", `/api/v1/jobs/${job.job_id}/again`, {});
    toast(`"${job.label}" is queued again, as attempt ${answer.attempt}.`, "ok");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    jobBusy.delete(key);
  }
  poll(true);
}

// --------------------------------------------------------------------------- the design
//
// The Design section is the editor (editor.js) drawn on the work area, with a context bar above it
// (what the selected thing can do), a tool dock under it, and a preview bar that takes the
// dock's place while the converted shape is shown. The editor keeps the design in the browser.

const SHAPE_NAMES = {
  rect: "Rectangle",
  round: "Rounded",
  ellipse: "Ellipse",
  line: "Line",
  triangle: "Triangle",
  star: "Star",
  heart: "Heart",
  hexagon: "Hexagon",
};
const SHAPE_TILES = {
  rect: [30, 18],
  round: [30, 18],
  ellipse: [26, 18],
  line: [30, 1.6],
  triangle: [22, 20],
  star: [22, 21],
  heart: [22, 20],
  hexagon: [22, 19],
};
const BLACK = "#000000";

const design = {
  editor: null,
  fonts: {},
  last: null, // the editor's last state
  pane: "",
  paneId: "",
  mode: "edit", // "edit", "preview" or "queued"
  pending: false, // a preview request is out
  asked: 0, // counts preview requests; only the newest answer is used
  check: null, // the shown preview: the answer of designs/check, with its material
  alert: "",
  alertKey: "",
  labelEdited: false,
  sheet: null,
  opener: null,
  stampMode: "one",
  stampGroup: "basics",
  picks: [],
  patternSize: 8,
  patternGap: 2,
  play: 0,
  playEnd: 0,
  playLoop: false,
  queuedRef: null,
  replacingRef: null,
  following: false,
  faceKey: "",
  paletteKey: "",
  storageKey: "",
  lostCheck: 0,
};

function reducedMotion() {
  return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

function chosenMaterial() {
  return state.materials.find((m) => m.name === $("material").value) || null;
}

function currentPalette() {
  const m = chosenMaterial();
  return LaserPalette.forMaterial((m && (m.surface || m.name)) || "", m && m.display_name);
}

function applyPalette() {
  const palette = currentPalette();
  const key = JSON.stringify(palette);
  if (!design.editor || key === design.paletteKey) return;
  design.paletteKey = key;
  design.editor.setPalette(palette);
  paintPart($("starters"), palette);
}

function applyFace() {
  const key = JSON.stringify(state.face);
  if (!design.editor || key === design.faceKey) return;
  design.faceKey = key;
  design.editor.setFace(state.face);
  buildStarters();
}

const FONT_WAIT_MS = 12000;

// A file of the page's own, given up when stop is aborted.
async function fetchWithin(url, as, stop) {
  const response = await fetch(url, { cache: "no-cache", signal: stop.signal });
  if (!response.ok) throw new Error(`${url} answered ${response.status}.`);
  return await response[as]();
}

// The fonts. At start-up: the list (fonts.json), the picker's samples (samples.json) and Plex
// Mono, the default, the fallback and the starters' face. Any other face is fetched only when it
// is chosen or a design that uses it is opened. design.fonts is the object the editor holds, so
// a face that arrives later reaches the editor too.
const fonts = { list: [], samples: {}, loading: new Map() };
const START_FACES = ["plex", "plex-bold"];

// The file of a face id ("<family>", "<family>-bold" or "line"), or null when not installed.
function faceUrl(id) {
  if (id === "line") return "/static/fonts/line.json";
  const bold = /-bold$/.test(id);
  const entry = fonts.list.find((e) => e.id === (bold ? id.slice(0, -5) : id));
  const file = entry && (bold ? entry.bold : entry.file);
  return file ? `/static/fonts/${file}` : null;
}

// Fetches one face, given up after FONT_WAIT_MS. Resolves true once it is in design.fonts; a
// failed one is tried again next time.
function loadFace(id) {
  if (design.fonts[id]) return Promise.resolve(true);
  const url = faceUrl(id);
  if (!url) return Promise.resolve(false);
  if (!fonts.loading.has(id)) {
    const job = (async () => {
      const stop = new AbortController();
      const timer = setTimeout(() => stop.abort(), FONT_WAIT_MS);
      try {
        design.fonts[id] =
          id === "line"
            ? LaserFont.strokeFont(await fetchWithin(url, "json", stop)) // geometry/strokefont.py
            : LaserFont.parse(await fetchWithin(url, "arrayBuffer", stop));
        // text already in this face (shown in Plex Mono while it came) is drawn in it now
        if (design.editor) design.editor.refresh();
        return true;
      } finally {
        clearTimeout(timer);
        fonts.loading.delete(id);
      }
    })();
    fonts.loading.set(id, job);
  }
  return fonts.loading.get(id);
}

// Fetches the installed faces a design names; true when every one of them is here.
async function loadFacesOf(value) {
  const ids = LaserEditor.fontsOf(value).filter((id) => faceUrl(id));
  const done = await Promise.allSettled(ids.map((id) => loadFace(id)));
  return done.every((r) => r.status === "fulfilled" && r.value);
}

// True when every face the design names is loaded (or not installed, so drawn in Plex Mono).
function facesReady(value) {
  return LaserEditor.fontsOf(value).every((id) => design.fonts[id] || !faceUrl(id));
}

// The list, the samples and Plex Mono. Throws when the list or Plex Mono cannot be had.
async function loadFonts() {
  const stop = new AbortController();
  const timer = setTimeout(() => stop.abort(), FONT_WAIT_MS);
  try {
    if (!fonts.list.length) {
      const list = await fetchWithin("/static/fonts/fonts.json", "json", stop);
      fonts.list = Array.isArray(list) ? list : [];
      const ids = ["line"];
      for (const entry of fonts.list) {
        ids.push(entry.id);
        if (entry.bold) ids.push(`${entry.id}-bold`);
      }
      LaserEditor.installFonts(ids);
    }
    try {
      fonts.samples = (await fetchWithin("/static/fonts/samples.json", "json", stop)) || {};
    } catch (error) {
      fonts.samples = {}; // the picker shows the names in plain letters instead
    }
  } finally {
    clearTimeout(timer);
  }
  buildFontList();
  const done = await Promise.all(START_FACES.map((id) => loadFace(id)));
  if (!done.every(Boolean)) throw new Error("Plex Mono did not load.");
}

function showFontTrouble(shown) {
  $("fonts-note").hidden = !shown;
  $("fonts-retry").disabled = false;
}

async function retryFonts() {
  $("fonts-retry").disabled = true;
  try {
    await loadFonts();
  } catch (error) {
    showFontTrouble(true);
    return;
  }
  showFontTrouble(false);
  design.editor.refresh(); // the text already on the work area is drawn with its letters now
  buildStarters();
  onDesignChange(design.editor.state());
}

const DRAFT_KEY_PREFIX = "laserweb-design:";
const LEGACY_DRAFT_KEY = "laserweb-design";
const MAX_STORED_DRAFTS = 8;

function draftStorageKey(storeId) {
  return storeId ? `${DRAFT_KEY_PREFIX}${storeId}` : "";
}

function pruneDraftStorage(activeKey) {
  try {
    window.localStorage.removeItem(LEGACY_DRAFT_KEY);
    const others = [];
    for (let i = 0; i < window.localStorage.length; i += 1) {
      const k = window.localStorage.key(i);
      if (k && k.startsWith(DRAFT_KEY_PREFIX) && k !== activeKey) others.push(k);
    }
    const excess = others.length + (activeKey ? 1 : 0) - MAX_STORED_DRAFTS;
    for (let i = 0; i < excess; i += 1) {
      window.localStorage.removeItem(others[i]);
    }
  } catch (error) {
    // storage blocked: ignore
  }
}

function preloadDraftFonts(key) {
  if (!key) return Promise.resolve();
  try {
    const kept = window.localStorage.getItem(key);
    const parsed = kept ? JSON.parse(kept) : null;
    // without the list, the fonts it names stay as they are (shown in Plex Mono) rather than
    // being rewritten to Plex Mono and saved so
    if (parsed && !fonts.list.length) LaserEditor.installFonts(LaserEditor.fontsOf(parsed));
    if (parsed) return loadFacesOf(parsed);
  } catch (error) {
    // unreadable or blocked: the editor says so itself, and a face that failed shows in Plex Mono
  }
  return Promise.resolve();
}

async function syncDraftStorage() {
  if (!design.editor || !state.storeId) return;
  const key = draftStorageKey(state.storeId);
  if (!key || key === design.storageKey) return;
  design.storageKey = key;
  pruneDraftStorage(key);
  if (design.editor.state().empty) {
    await preloadDraftFonts(key);
    if (design.storageKey !== key || !design.editor) return;
    if (design.editor.state().empty) {
      design.editor.openStorage(key);
      onDesignChange(design.editor.state());
      dropLostImports();
    } else {
      design.editor.setStorageKey(key);
    }
  } else {
    design.editor.setStorageKey(key);
  }
}

async function startDesign() {
  bindDesign();
  $("fonts-retry").addEventListener("click", retryFonts);
  try {
    await loadFonts();
  } catch (error) {
    showFontTrouble(true);
  }
  // Scope the browser draft to this Pi's web.db store_id so a fresh SD card or second Pi on
  // laser-pi.local never inherits stale objects from another machine or lens size.
  const initialKey = draftStorageKey(state.storeId);
  if (initialKey) {
    design.storageKey = initialKey;
    pruneDraftStorage(initialKey);
    await preloadDraftFonts(initialKey);
  }
  design.faceKey = JSON.stringify(state.face);
  design.paletteKey = JSON.stringify(currentPalette());
  design.editor = LaserEditor.create({
    svg: $("face"),
    face: state.face,
    fonts: design.fonts,
    palette: currentPalette(),
    storageKey: initialKey || null,
    grid: gridKept(),
    onView: renderZoom,
    onChange: onDesignChange,
    onNote: (sentence) => toast(sentence, "error"),
    onSnap: () => {
      try {
        if (navigator.vibrate) navigator.vibrate(5);
      } catch (error) {
        // no vibration here
      }
    },
    onDoubleTap: (id) => {
      const sel = design.editor.selected();
      if (sel && sel.id === id && sel.type === "text") focusText();
    },
  });
  $("zoom-in").addEventListener("click", () => design.editor.zoomIn());
  $("zoom-out").addEventListener("click", () => design.editor.zoomOut());
  $("zoom-fit").addEventListener("click", () => design.editor.fit());
  renderZoom();
  $("grid-toggle").setAttribute("aria-pressed", String(design.editor.grid()));
  $("grid-toggle").addEventListener("click", () => setGrid(!design.editor.grid()));
  paintPart($("starters"), currentPalette());
  buildStarters();
  // a design kept from before draws inside create(), which sends no onChange
  onDesignChange(design.editor.state());
  buildTiles();
  $("face").addEventListener("error", () => dropLostImports(), true);
  dropLostImports();
  syncDraftStorage();
}

// Zoom: + and - by half again, Fit back to the whole work area; the editor keeps the view.
function renderZoom() {
  const editor = design.editor;
  if (!editor) return;
  const z = editor.zoom();
  // at 1x only the plus shows: the work area stays calm until someone zooms
  $("zoom-out").hidden = z <= 1;
  $("zoom-fit").hidden = z <= 1;
  $("zoom-in").disabled = z >= LaserEditor.ZOOM_MAX - 1e-6;
  $("zoom-fit").textContent = z <= 1 ? "Fit" : `${Math.round(z * 10) / 10}×`;
  // zoomed on an empty work area (Ctrl and the wheel, two fingers), the way back still shows
  $("zoom").hidden = Boolean(design.last && design.last.empty) && z <= 1;
}

// The grid is the person's own setting, kept in this browser, never in the design or Undo.
const GRID_KEY = "laserweb-grid";

function gridKept() {
  try {
    return window.localStorage.getItem(GRID_KEY) === "on";
  } catch (error) {
    return false; // a private window: off
  }
}

function setGrid(on) {
  design.editor.setGrid(on);
  $("grid-toggle").setAttribute("aria-pressed", String(on));
  try {
    window.localStorage.setItem(GRID_KEY, on ? "on" : "off");
  } catch (error) {
    // not kept; the grid still works on this page
  }
}

// Every change in the editor comes through here: the bars follow the editor, never the other
// way round (a tap on the work area or an Undo can leave the preview inside the editor).
function onDesignChange(s) {
  design.last = s;
  if (!s.preview && design.mode !== "edit") leavePreviewMode();
  const key = designKey();
  if (design.alert && key !== design.alertKey) design.alert = "";
  const before = design.pane;
  renderContext(s);
  renderDock(s);
  renderAlert(s);
  renderLabel();
  $("invite").hidden = !s.empty || s.tool === "draw" || s.preview;
  $("zoom").hidden = s.empty && design.editor.zoom() <= 1;
  renderPreviewButton();
  if (design.sheet === "layers") renderLayers();
  // what the selected thing can do comes into view with it, without hiding the work area
  if (design.pane !== before && design.pane !== "none" && design.pane !== "preview") slotIntoView();
  placeGo();
}

function designKey() {
  const passes = window.LaserControls ? JSON.stringify(window.LaserControls.expandedPasses()) : "";
  return design.editor ? `${$("material").value}|${passes}|${JSON.stringify(design.editor.design())}` : "";
}

// ------------------------------------------------------------------ the slot
//
// One slot under the work area holds the tool dock, or what the selected thing can do, or the
// preview: they take turns, so the work area above never moves and nothing is kept free for them.

function paneOf(s) {
  if (design.mode !== "edit") return "preview";
  if (s.tool === "draw") return "draw";
  // a drawn line, selected: what any selected thing can do (the pen is for drawing new ones)
  if (s.selected && s.selected.type === "draw") return "drawing";
  if (s.selected) return s.selected.type;
  return "none";
}

function focused(node) {
  return document.activeElement === node;
}

function renderSlot() {
  const pane = design.pane;
  const show = pane === "preview" ? (design.check ? "preview" : "dock") : pane === "none" ? "dock" : "context";
  const slot = $("slot");
  if (slot.dataset.show === show) return;
  slot.dataset.show = show;
  $("dock").hidden = show !== "dock";
  $("context").hidden = show !== "context";
  $("preview-bar").hidden = show !== "preview";
  if (show !== "dock" && design.sheet !== "text") closeSheet(true);
}

// The hints say how a tool works until the person has used it once; then never again.
const HINTS = {
  text: "Bold, plain letters read best when small.",
  draw: "Draw on the work area with a finger or the mouse. Bold lines engrave best.",
  shape: "Drag to move it, a corner to size it, the knob above to turn it.",
  stamp: "Drag to move it, a corner to size it, the knob above to turn it.",
};
const HINT_KEY = "laserweb-hints-seen";

function hintsSeen() {
  try {
    return JSON.parse(window.localStorage.getItem(HINT_KEY) || "{}") || {};
  } catch (error) {
    return {};
  }
}

function hintSeen(pane) {
  if (!HINTS[pane]) return;
  const seen = hintsSeen();
  if (seen[pane]) return;
  seen[pane] = true;
  if (pane === "shape" || pane === "stamp") seen.shape = seen.stamp = true;
  try {
    window.localStorage.setItem(HINT_KEY, JSON.stringify(seen));
  } catch (error) {
    // private window: the hint shows again next time
  }
}

function setNote(text, bad) {
  const note = $("ctx-note");
  note.textContent = text || "";
  note.hidden = !text;
  note.classList.toggle("bad", Boolean(bad));
}

function hintFor(pane) {
  return HINTS[pane] && !hintsSeen()[pane] ? HINTS[pane] : "";
}

function renderContext(s) {
  const pane = paneOf(s);
  const id = s.selected ? s.selected.id : "";
  const bar = $("context");
  if (pane !== design.pane) {
    // the hint of the pane being left has been read: it is not shown again
    if (design.pane) hintSeen(design.pane);
    design.pane = pane;
    bar.dataset.pane = pane;
    for (const node of bar.querySelectorAll("[data-for]")) {
      node.hidden = !node.dataset.for.split(" ").includes(pane);
    }
    $("ctx-done").setAttribute("aria-label", pane === "draw" ? "Done drawing" : "Done");
    bar.querySelector(".ctx-strip").scrollLeft = 0;
  }
  if (!s.selected || pane === "preview" || pane === "draw") showExact(false);
  if (design.sheet === "text" && pane !== "text") closeSheet(true);
  if (pane !== "text") closeFontMenu();
  renderSlot();
  design.paneId = id;
  const sel = s.selected;
  if (pane === "text") fillText(sel);
  else if (pane === "shape") fillShape(sel);
  else if (pane === "stamp") fillStamp(sel);
  else if (pane === "import") fillImport(sel);
  else if (pane === "draw") fillPen();
  else if (pane === "drawing") setNote("");
  if (sel) fillExact(sel);
}

function capRatio(fontId) {
  const font = design.fonts[fontId] || Object.values(design.fonts)[0];
  if (!font) return 0.7;
  if (!font.capRatio) {
    const lay = LaserFont.layout(font, "H", font.unitsPerEm);
    font.capRatio = lay.bounds ? (lay.bounds[3] - lay.bounds[1]) / font.unitsPerEm : 0.7;
  }
  return font.capRatio;
}

const LINE_HAS =
  "Line draws single strokes, quick to engrave: capitals A to Z (small letters become capitals), digits, space and . , : - + / % # = ( )";

// Draws a font family's name in its own SVG outline (from samples.json), or plain text fallback.
function makeFontSample(id, name) {
  const sample = fonts.samples[id];
  if (sample && Array.isArray(sample.box) && typeof sample.d === "string") {
    const [x, y, w, h] = sample.box;
    const art = document.createElementNS(SVG_NS, "svg");
    art.setAttribute("viewBox", `${x} ${y} ${Math.max(w, 1)} ${Math.max(h, 1)}`);
    art.setAttribute("preserveAspectRatio", "xMinYMid meet");
    art.setAttribute("aria-hidden", "true");
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", sample.d);
    if (sample.stroke) {
      path.setAttribute("fill", "none");
      path.setAttribute("stroke", "currentColor");
      path.setAttribute("stroke-width", "1.4");
      path.setAttribute("stroke-linecap", "round");
      path.setAttribute("stroke-linejoin", "round");
    } else {
      path.setAttribute("fill", "currentColor");
    }
    art.append(path);
    return art;
  }
  return el("span", { text: name });
}

function openFontMenu() {
  const list = $("ctx-font");
  const btn = $("ctx-font-btn");
  if (!list || !btn) return;
  closeSheet(true);
  const rect = btn.getBoundingClientRect();
  const spaceBelow = window.innerHeight - rect.bottom;
  const spaceAbove = rect.top;
  list.dataset.drop = spaceBelow < 260 && spaceAbove > spaceBelow ? "up" : "down";
  list.hidden = false;
  btn.setAttribute("aria-expanded", "true");
  const chev = $("ctx-font-chevron");
  if (chev) chev.className = "icon i-up";
  const active = list.querySelector('.font-row[aria-pressed="true"]');
  if (active) {
    list.scrollTop = Math.max(0, active.offsetTop - list.clientHeight / 2 + active.offsetHeight / 2);
  }
}

function closeFontMenu() {
  const list = $("ctx-font");
  const btn = $("ctx-font-btn");
  if (!list || !btn || list.hidden) return;
  list.hidden = true;
  btn.setAttribute("aria-expanded", "false");
  const chev = $("ctx-font-chevron");
  if (chev) chev.className = "icon i-down";
}

function toggleFontMenu() {
  const list = $("ctx-font");
  if (!list) return;
  if (list.hidden) openFontMenu();
  else closeFontMenu();
}

// The font dropdown's list: a heading per kind, then a row per family showing its name drawn
// in its own face (samples.json, so no font is fetched to show the list), and Single line last.
function buildFontList() {
  const list = $("ctx-font");
  const rows = [];
  const kinds = [];
  for (const entry of fonts.list) if (!kinds.includes(entry.category)) kinds.push(entry.category);
  const row = (id, name) =>
    el(
      "button",
      {
        type: "button",
        role: "option",
        class: "font-row",
        "data-family": id,
        "aria-pressed": "false",
        "aria-label": name,
        title: name,
      },
      makeFontSample(id, name),
    );
  for (const kind of kinds) {
    rows.push(el("p", { class: "font-cat", text: kind, "aria-hidden": "true" }));
    for (const entry of fonts.list.filter((e) => e.category === kind)) rows.push(row(entry.id, entry.name));
  }
  rows.push(el("p", { class: "font-cat", text: "Single stroke", "aria-hidden": "true" }));
  rows.push(row("line", "Single line"));
  list.replaceChildren(...rows);

  const sel = design.editor && design.editor.selected();
  if (sel && sel.type === "text") fillFontList(sel.font);
}

function fillFontList(font) {
  const family = font === "line" ? "line" : String(font).replace(/-bold$/, "");
  for (const button of $("ctx-font").querySelectorAll("button[data-family]")) {
    button.setAttribute("aria-pressed", String(button.dataset.family === family));
  }
  const entry = fonts.list.find((e) => e.id === family);
  const displayName = family === "line" ? "Single line" : (entry && entry.name) || family;
  const current = $("ctx-font-current");
  if (current) current.replaceChildren(makeFontSample(family, displayName));
  const btn = $("ctx-font-btn");
  if (btn) btn.setAttribute("aria-label", `Font: ${displayName}`);
  const canBold = Boolean(entry && entry.bold);
  const isBold = /-bold$/.test(font);
  const bold = $("font-bold");
  bold.disabled = !canBold;
  bold.setAttribute("aria-pressed", String(isBold));
}

// Puts the selected text in another face, fetching it first; the text keeps its face meanwhile.
async function chooseFont(id, button) {
  const editor = design.editor;
  const sel = editor && editor.selected();
  if (!sel || sel.type !== "text" || sel.font === id) return;
  const was = sel.id;
  button.setAttribute("aria-busy", "true");
  let ok = false;
  try {
    ok = await loadFace(id);
  } catch (error) {
    ok = false;
  }
  button.removeAttribute("aria-busy");
  if (!ok) {
    toast("That font did not load. Try again in a moment.", "error");
    return;
  }
  const now = editor.selected();
  if (now && now.id === was) editor.update({ font: id });
}

// The text field is one line that grows to two (Enter makes a new line).
function fitTextField() {
  const field = $("ctx-text");
  field.style.height = "";
  const style = window.getComputedStyle(field);
  const line = parseFloat(style.lineHeight) || 22;
  const pad = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom) + 2;
  const height = Math.min(field.scrollHeight + 2, Math.ceil(line * 2 + pad));
  if (height > field.offsetHeight + 1) field.style.height = `${height}px`;
}

function fillText(sel) {
  const field = $("ctx-text");
  if (!focused(field) && field.value !== sel.text) field.value = sel.text;
  fitTextField();
  fillFontList(sel.font);
  $("ctx-more-aa").className = `aa ${sel.font === "line" ? "aa-line" : /-bold$/.test(sel.font) ? "aa-bold" : ""}`;
  fillTextOptions(sel);
  $("ctx-text-size").textContent = `${fmt(sel.size * capRatio(sel.font), 1)} mm`;
  const font = design.fonts[sel.font];
  const missing = font ? LaserFont.layout(font, sel.text, sel.size).missing : [];
  const line = sel.font === "line";
  if (missing.length) {
    const names = missing.map((c) => (c === " " ? "space" : `"${c}"`)).join(", ");
    const what = line ? "Line lettering" : "The font";
    setNote(`${what} has no ${names}, so ${missing.length > 1 ? "they are" : "it is"} left out.${line ? ` ${LINE_HAS}` : ""}`, true);
  } else {
    setNote(line ? LINE_HAS : hintFor("text"));
  }
}

// The Text sheet: curve, spacing, the pen of Line lettering and the alignment of several lines.
// A slider being dragged is not set back from the editor, so it never jumps under the finger.
function setSlider(id, value) {
  const input = $(id);
  if (!focused(input) || input.dataset.dragging !== "1") input.value = String(value);
}

function fillTextOptions(sel) {
  setSlider("opt-arc", sel.arc || 0);
  const arc = Math.round(sel.arc || 0);
  $("opt-arc-value").textContent = arc ? `${arc > 0 ? "up" : "down"} ${Math.abs(arc)}°` : "Straight";
  $("opt-arc-reset").disabled = !arc;
  const spacing = Math.round((sel.spacing || 0) * 100);
  setSlider("opt-spacing", spacing);
  $("opt-spacing-value").textContent = `${spacing} %`;
  const line = sel.font === "line";
  $("opt-pen-row").hidden = !line;
  if (line) {
    setSlider("opt-pen", sel.pen);
    $("opt-pen-value").textContent = `${fmt(sel.pen, 1)} mm`;
  }
  const lines = String(sel.text).includes("\n");
  for (const button of $("opt-align").children) {
    button.setAttribute("aria-pressed", String(button.dataset.align === (sel.align || "center")));
    button.disabled = !lines;
  }
  $("opt-note").textContent = lines ? "" : "Align lines up several lines: Enter in the text makes a new line.";
}

function bindTextOptions() {
  const editor = () => design.editor;
  // one drag of a slider is one undo step: its merge key changes when the drag ends
  let drag = 0;
  const live = (id, read) => {
    const input = $(id);
    input.addEventListener("input", () => {
      input.dataset.dragging = "1";
      editor().update(read(Number(input.value), input), { merge: `${id}-${drag}` });
    });
    input.addEventListener("change", () => {
      input.dataset.dragging = "";
      drag += 1;
    });
  };
  live("opt-arc", (v, input) => {
    const arc = Math.abs(v) <= 6 ? 0 : v; // a detent at straight
    if (arc !== v) input.value = "0";
    return { arc };
  });
  live("opt-spacing", (v) => ({ spacing: v / 100 }));
  live("opt-pen", (v) => ({ pen: v }));
  $("opt-arc-reset").addEventListener("click", () => editor().update({ arc: 0 }));
  $("opt-align").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-align]");
    if (button && !button.disabled) editor().update({ align: button.dataset.align });
  });
  $("ctx-more").addEventListener("click", () => toggleSheet("text", $("ctx-more")));
}

function fillShape(sel) {
  const line = sel.kind === "line";
  $("ctx-fill").hidden = line;
  for (const button of $("ctx-fill").children) {
    button.setAttribute("aria-pressed", String(String(sel.filled) === button.dataset.filled));
  }
  $("ctx-stroke-row").hidden = sel.filled && !line;
  const slider = $("ctx-stroke");
  if (!focused(slider) || slider.dataset.dragging !== "1") slider.value = String(sel.stroke);
  $("ctx-stroke-value").textContent = `${fmt(sel.stroke, 1)} mm`;
  setNote(hintFor("shape"));
}

function fillStamp(sel) {
  $("ctx-stamp-size").textContent = `${fmt(sel.size, 1)} mm`;
  setNote(hintFor("stamp"));
}

function fillPen() {
  const mm = Number($("ctx-pen").value);
  $("ctx-pen-value").textContent = `${fmt(mm, 1)} mm`;
  const dot = $("ctx-pen-dot");
  dot.style.width = `${Math.round(mm * 9)}px`;
  dot.style.height = `${Math.round(mm * 9)}px`;
  setNote(hintFor("draw"));
}

function fillImport(sel) {
  setNote(`${sel.name}: tick the colours that engrave.`);
  const list = $("ctx-colours");
  const found = (sel.found_colours && sel.found_colours.length ? sel.found_colours : sel.colours).slice();
  if (!found.includes(BLACK)) found.unshift(BLACK);
  const key = `${sel.id}|${found.join(",")}|${sel.colours.join(",")}`;
  if (list.dataset.key === key) return;
  list.dataset.key = key;
  list.replaceChildren(
    ...found.map((colour) => {
      const box = el("input", { type: "checkbox", value: colour });
      box.checked = colour === BLACK || sel.colours.includes(colour);
      box.disabled = colour === BLACK;
      box.addEventListener("change", () => {
        const chosen = [...list.querySelectorAll("input:checked")].map((b) => b.value).filter((c) => c !== BLACK);
        design.editor.update({ colours: chosen });
      });
      const swatch = el("span", { class: "swatch" });
      swatch.style.background = colour;
      const name = colour === BLACK ? "black, always" : colour === "#ffffff" ? "white" : colour;
      return el("label", { class: "colour" }, box, swatch, el("span", { text: name }));
    }),
  );
}

function fillExact(sel) {
  for (const input of document.querySelectorAll("[data-exact]")) {
    if (focused(input)) continue;
    const value = sel[input.dataset.exact];
    input.value = typeof value === "number" ? fmt(value, input.dataset.exact === "rot" ? 1 : 2) : "";
  }
}

function showExact(open) {
  $("exact").hidden = !open;
  $("exact-toggle").setAttribute("aria-expanded", String(open));
  $("exact-toggle").classList.toggle("on", open);
}

function stepSelected(which, by) {
  const editor = design.editor;
  const sel = editor.selected();
  if (!sel) return;
  if (which === "text-size") {
    const ratio = capRatio(sel.font);
    const cap = Math.max(2, Math.round((sel.size * ratio + by) * 2) / 2);
    editor.update({ size: cap / ratio });
  } else if (which === "stamp-size") {
    editor.update({ size: Math.max(2, Math.round(sel.size + by)) });
  } else if (which === "turn") {
    editor.turnBy(by);
  }
}

// The text field takes the cursor with the text selected, so typing replaces it at once. Called
// in the same tap as what selected the text, so a phone opens its keyboard.
function focusText() {
  const field = $("ctx-text");
  if (field.offsetParent === null) return;
  field.focus({ preventScroll: true });
  field.select();
}

function doneEditing() {
  const editor = design.editor;
  if (editor.state().tool === "draw") editor.setTool("select");
  editor.select(null);
}

function bindContext() {
  const editor = () => design.editor;
  $("ctx-text").addEventListener("input", (event) => {
    editor().update({ text: event.target.value }, { merge: "text" });
    fitTextField();
  });
  $("ctx-text").addEventListener("focus", () => setTimeout(() => keepInView($("ctx-text")), 320));
  $("ctx-font-btn").addEventListener("click", toggleFontMenu);
  $("ctx-font").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-family]");
    const sel = editor().selected();
    if (!button || !sel || sel.type !== "text") return;
    const family = button.dataset.family;
    const entry = fonts.list.find((e) => e.id === family);
    // the Bold toggle carries over to a family that has a bold face
    const bold = /-bold$/.test(sel.font) && entry && entry.bold;
    chooseFont(family === "line" ? "line" : bold ? `${family}-bold` : family, button);
    closeFontMenu();
  });
  document.addEventListener("pointerdown", (event) => {
    const picker = $("ctx-font-picker");
    if (picker && !$("ctx-font").hidden && !picker.contains(event.target)) closeFontMenu();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && $("ctx-font") && !$("ctx-font").hidden) {
      closeFontMenu();
      $("ctx-font-btn").focus({ preventScroll: true });
      event.stopPropagation();
    }
  });
  $("font-bold").addEventListener("click", () => {
    const sel = editor().selected();
    if (!sel || sel.type !== "text" || sel.font === "line") return;
    const family = sel.font.replace(/-bold$/, "");
    chooseFont(/-bold$/.test(sel.font) ? family : `${family}-bold`, $("font-bold"));
  });
  $("ctx-fill").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-filled]");
    if (button) editor().update({ filled: button.dataset.filled === "true" });
  });
  // one drag of the slider is one undo step, as with the Text sheet's sliders
  const stroke = $("ctx-stroke");
  let strokeDrag = 0;
  stroke.addEventListener("input", () => {
    stroke.dataset.dragging = "1";
    editor().update({ stroke: Number(stroke.value) }, { merge: `stroke-${strokeDrag}` });
  });
  stroke.addEventListener("change", () => {
    stroke.dataset.dragging = "";
    strokeDrag += 1;
  });
  $("ctx-pen").addEventListener("input", () => {
    editor().setPen(Number($("ctx-pen").value));
    fillPen();
  });
  $("ctx-done").addEventListener("click", doneEditing);
  for (const button of document.querySelectorAll("[data-step]")) {
    button.addEventListener("click", () => {
      const which = button.dataset.step;
      const by = Number(button.dataset.by);
      if (which.startsWith("pattern-")) stepPattern(which, by);
      else stepSelected(which, by);
    });
  }
  $("exact").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-align-to]");
    if (button) editor().align(button.dataset.alignTo);
  });
  $("context").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-act]");
    if (!button) return;
    const act = button.dataset.act;
    if (act === "centre") editor().centre("both");
    else if (act === "duplicate") editor().duplicate();
    else if (act === "front") editor().toFront();
    else if (act === "back") editor().toBack();
    else if (act === "remove") editor().remove();
    else if (act === "exact") showExact($("exact").hidden);
    else if (act === "flip-x") editor().flip("x");
    else if (act === "flip-y") editor().flip("y");
  });
  for (const input of document.querySelectorAll("[data-exact]")) {
    input.addEventListener("change", () => {
      const value = Number(input.value);
      if (input.value === "" || !Number.isFinite(value)) {
        fillExact(editor().selected());
        return;
      }
      const key = input.dataset.exact;
      if ((key === "w" || key === "h") && value <= 0) {
        fillExact(editor().selected());
        return;
      }
      editor().update({ [key]: value });
    });
  }
}

// --------------------------------------------------------------------- the starters

// Four one-tap designs for an empty work area, each drawn as a small picture of itself.
function buildStarters() {
  const box = $("starters");
  if (!box || !window.LaserStarters) return;
  const face = state.face;
  const fonts = design.fonts;
  const W = face.width_mm;
  const H = face.height_mm;
  box.style.setProperty("--face-ratio", `${W} / ${H}`); // the pictures take the work area's shape
  box.replaceChildren(
    ...LaserStarters.map((starter) => {
      const built = starter.build(face);
      const art = document.createElementNS(SVG_NS, "svg");
      art.setAttribute("viewBox", `0 0 ${W} ${H}`);
      art.setAttribute("aria-hidden", "true");
      art.setAttribute("class", "starter-art");
      for (const o of built.objects) {
        if (o.type === "text" && !Object.keys(fonts).length) continue;
        const b = LaserEditor.box(o, fonts);
        const side = Math.max(b.w, b.h, 1) * 1.12;
        const one = document.createElementNS(SVG_NS, "svg");
        one.setAttribute("x", String(o.x - side / 2));
        one.setAttribute("y", String(o.y - side / 2));
        one.setAttribute("width", String(side));
        one.setAttribute("height", String(side));
        one.setAttribute("overflow", "visible");
        LaserEditor.thumbnail(one, o, fonts);
        art.append(one);
      }
      return el(
        "button",
        { type: "button", class: "starter", "data-starter": starter.id, title: starter.name },
        el("span", { class: "starter-part" }, art),
        el("span", { class: "starter-name", text: starter.name }),
      );
    }),
  );
}

function useStarter(id) {
  const editor = design.editor;
  const starter = window.LaserStarters && LaserStarters.find((s) => s.id === id);
  if (!editor || !starter) return;
  const built = starter.build(state.face);
  if (built.main >= 0 && !Object.keys(design.fonts).length) {
    toast("The fonts did not load, so text cannot be added. Reload the page.", "error");
    return;
  }
  editor.setTool("select");
  let main = null;
  editor.batch(() => {
    built.objects.forEach((o, i) => {
      const added = editor.add(o);
      if (i === built.main) main = added;
    });
  });
  if (main) {
    editor.select(main.id);
    focusText(); // in the same tap, so a phone opens its keyboard
  }
}

function bindStarters() {
  $("starters").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-starter]");
    if (button) useStarter(button.dataset.starter);
  });
}

// ------------------------------------------------------------------ keeping things in view

function headerBottom() {
  const top = document.querySelector(".top");
  if (!top || window.getComputedStyle(top).position !== "sticky") return 0;
  return top.getBoundingClientRect().bottom;
}

function viewHeight() {
  return window.visualViewport ? window.visualViewport.height : window.innerHeight;
}

// Scrolls as little as it takes for `target` to show whole, keeping the work area's top in view:
// the work area is what a person is changing (also with a phone's keyboard up, under the text field).
function keepInView(target) {
  if (!target || target.offsetParent === null) return;
  const wrap = $("face").closest(".face-wrap").getBoundingClientRect();
  const r = target.getBoundingClientRect();
  const top = headerBottom() + 4;
  const bottom = viewHeight() - 8 - goHeight();
  let by = 0;
  if (r.bottom > bottom) by = r.bottom - bottom;
  if (wrap.top - by < top) by = Math.max(wrap.top - top, Math.min(by, r.top - top));
  if (Math.abs(by) >= 1) window.scrollBy(0, by);
}

// Not while a finger is on the work area: a scroll under it would read as a drag. It waits for the lift.
let fingerDown = false;
let slotWanted = false;
function slotIntoView() {
  if (fingerDown) slotWanted = true;
  else keepInView($("slot"));
}

function watchFingers() {
  $("face").addEventListener("pointerdown", () => {
    fingerDown = true;
  });
  const lift = () => {
    if (!fingerDown) return;
    fingerDown = false;
    if (slotWanted) {
      slotWanted = false;
      setTimeout(() => keepInView($("slot")), 0);
    }
  };
  window.addEventListener("pointerup", lift);
  window.addEventListener("pointercancel", lift);
}

// A short window (a phone with its keyboard up): the header stops sticking and the work area shrinks
// to leave room for the text field under it.
function watchViewport() {
  const apply = () => {
    // a pinch zoom shrinks the visual viewport too: that is not a short window
    const vv = window.visualViewport;
    const height = vv ? vv.height * (vv.scale || 1) : window.innerHeight;
    document.documentElement.classList.toggle("short", height < 560);
    document.documentElement.style.setProperty("--view-h", `${Math.round(height)}px`);
    placeGo();
    if (document.activeElement === $("ctx-text")) keepInView($("ctx-text"));
  };
  if (window.visualViewport) window.visualViewport.addEventListener("resize", apply);
  window.addEventListener("resize", apply);
  apply();
}

// ----------------------------------------------------------------- the primary button

// The primary button sticks to the bottom of the screen while the Design card is in view, but
// only where it covers nothing of the slot (and never while typing: a phone's keyboard is up).
function goHeight() {
  const go = $("go");
  return go && go.classList.contains("stuck") ? go.offsetHeight : 0;
}

function placeGo() {
  const go = $("go");
  if (!go) return;
  const typing = document.activeElement && document.activeElement.matches("input, textarea");
  let stick = false;
  if (!typing && !go.hidden && !$("page-main").hidden) {
    const card = $("new-job").getBoundingClientRect();
    const slot = $("slot").getBoundingClientRect();
    const height = window.innerHeight;
    const room = go.querySelector("button:not([hidden])");
    const needed = (room ? room.offsetHeight : 52) + 24;
    stick = card.top < height && card.bottom > height && slot.bottom <= height - needed;
  }
  if (go.classList.contains("stuck") !== stick) go.classList.toggle("stuck", stick);
}

function bindGo() {
  let raf = 0;
  const scheduleGo = () => {
    if (!raf) {
      raf = requestAnimationFrame(() => {
        raf = 0;
        placeGo();
      });
    }
  };
  window.addEventListener("scroll", placeGo, { passive: true });
  document.addEventListener("focusin", placeGo);
  document.addEventListener("focusout", () => setTimeout(placeGo, 0));
  if (window.ResizeObserver) new ResizeObserver(scheduleGo).observe($("new-job"));
}

// ---------------------------------------------------------------------- the dock

function renderDock(s) {
  const dock = $("dock");
  dock.querySelector('[data-tool="undo"]').disabled = !s.canUndo;
  dock.querySelector('[data-tool="redo"]').disabled = !s.canRedo;
  const draw = dock.querySelector('[data-tool="draw"]');
  draw.setAttribute("aria-pressed", String(s.tool === "draw"));
}

function bindDock() {
  $("dock").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-tool]");
    if (!button || !design.editor) return;
    const editor = design.editor;
    const tool = button.dataset.tool;
    if (tool === "undo") return editor.undo();
    if (tool === "redo") return editor.redo();
    if (tool === "shapes" || tool === "stamps") return toggleSheet(tool, button);
    if (tool === "layers") {
      renderLayers();
      return toggleSheet(tool, button);
    }
    if (tool === "draw") return editor.setTool(editor.state().tool === "draw" ? "select" : "draw");
    if (tool === "import") return $("import-file").click();
    if (tool === "text") {
      if (!Object.keys(design.fonts).length) {
        toast("The fonts did not load, so text cannot be added. Reload the page.", "error");
        return;
      }
      editor.setTool("select");
      editor.addText();
      focusText(); // in the same tap, so a phone opens its keyboard
    }
  });
  $("import-file").addEventListener("change", () => {
    const file = $("import-file").files[0];
    if (file) importFile(file);
  });
}

async function importFile(file) {
  const reading = toast("Reading the file…", "info");
  try {
    const answer = await api(
      "POST",
      "/api/v1/uploads",
      file,
      { "X-Filename": encodeURIComponent(file.name), "Content-Type": "image/svg+xml" },
      LONG_WAIT_MS,
    );
    const text = await file.text();
    design.editor.setTool("select");
    design.editor.addImport({ ...answer, text });
  } catch (error) {
    toast(error.message, "error");
  } finally {
    dismissToast(reading);
    $("import-file").value = "";
  }
}

// An import whose upload the Pi no longer keeps cannot be converted: it is taken off the work area
// (without an undo step, so Undo cannot bring back something that cannot be engraved).
async function dropLostImports() {
  const editor = design.editor;
  if (!editor) return;
  const asked = ++design.lostCheck;
  const imports = editor.design().objects.filter((o) => o.type === "import");
  const lost = new Map();
  for (const o of imports) {
    try {
      const response = await fetch(`/api/v1/uploads/${encodeURIComponent(o.upload_id)}/original.svg`, {
        headers: { "X-Laserweb": "1" },
      });
      if (response.status === 404 || response.status === 410) lost.set(o.upload_id, o.name);
    } catch (error) {
      // the Pi cannot be reached: keep it, the next look decides
    }
  }
  if (asked !== design.lostCheck || !lost.size) return;
  const now = editor.design();
  editor.load({ ...now, objects: now.objects.filter((o) => !(o.type === "import" && lost.has(o.upload_id))) });
  for (const name of new Set(lost.values())) {
    toast(`"${name}" is no longer kept on the Pi, so it was taken off the work area. Import it again.`, "error");
  }
}

// --------------------------------------------------------------------- the sheets

function buildTiles() {
  const fonts = design.fonts;
  $("shape-tiles").replaceChildren(
    ...LaserEditor.SHAPES.map((kind) => {
      const [w, h] = SHAPE_TILES[kind];
      const art = document.createElementNS(SVG_NS, "svg");
      art.setAttribute("aria-hidden", "true");
      LaserEditor.thumbnail(art, { type: "shape", kind, w, h, filled: kind !== "line", stroke: 1.6 }, fonts);
      return el(
        "button",
        { type: "button", class: "tile", "data-shape": kind },
        art,
        el("span", { text: SHAPE_NAMES[kind] || kind }),
      );
    }),
  );
  $("stamp-tiles").replaceChildren(
    ...LaserStamps.map((stamp) => {
      const art = document.createElementNS(SVG_NS, "svg");
      art.setAttribute("aria-hidden", "true");
      LaserEditor.thumbnail(art, { type: "stamp", stamp: stamp.id, size: 24 }, fonts);
      return el(
        "button",
        { type: "button", class: "tile", "data-stamp": stamp.id, "data-group": stamp.group || "basics", "aria-pressed": "false" },
        art,
        el("span", { text: stamp.name }),
        el("span", { class: "pick", "aria-hidden": "true" }),
      );
    }),
  );
  setStampGroup(design.stampGroup);
}

// The Layers sheet: every object, front first, with a picture and a name. A tap selects it
// (the way to reach something small or covered on a phone); up, down and delete act in place.
function layerName(o) {
  if (o.type === "text") {
    const words = o.text.replace(/\s+/g, " ").trim();
    return words ? (words.length > 28 ? `${words.slice(0, 27)}…` : words) : "Empty text";
  }
  if (o.type === "shape") return SHAPE_NAMES[o.kind] || "Shape";
  if (o.type === "stamp") {
    const stamp = LaserStamps.find((x) => x.id === o.stamp);
    return stamp ? stamp.name : "Stamp";
  }
  if (o.type === "draw") return "Drawing";
  return o.name || "Imported file";
}

function renderLayers() {
  const editor = design.editor;
  if (!editor) return;
  const list = editor.layers();
  const sel = design.last && design.last.selected;
  const selectedId = sel ? sel.id : "";
  const had = document.activeElement && document.activeElement.closest("#layer-list") ? document.activeElement : null;
  const keep = had ? `${had.dataset.id}|${had.dataset.layer}` : "";
  $("layers-empty").hidden = list.length > 0;
  $("layer-list").replaceChildren(
    ...list.map((o, i) => {
      let art;
      if (o.type === "import") {
        art = icon("upload");
      } else {
        art = document.createElementNS(SVG_NS, "svg");
        art.setAttribute("aria-hidden", "true");
        LaserEditor.thumbnail(art, o, design.fonts);
      }
      const name = layerName(o);
      const pick = el("button", { type: "button", class: "layer-pick", "data-id": o.id, "data-layer": "pick" }, art, el("span", { class: "layer-name", text: name }));
      const up = el("button", { type: "button", class: "icon-only", "data-id": o.id, "data-layer": "up", "aria-label": `${name}: nearer the front`, title: "Nearer the front" }, icon("up"));
      const down = el("button", { type: "button", class: "icon-only", "data-id": o.id, "data-layer": "down", "aria-label": `${name}: further back`, title: "Further back" }, icon("down"));
      const del = el("button", { type: "button", class: "icon-only danger", "data-id": o.id, "data-layer": "remove", "aria-label": `Delete ${name}`, title: "Delete" }, icon("trash"));
      up.disabled = i === 0;
      down.disabled = i === list.length - 1;
      return el("li", { class: o.id === selectedId ? "layer on" : "layer" }, pick, up, down, del);
    }),
  );
  if (keep) {
    const [id, what] = keep.split("|");
    const again = $("layer-list").querySelector(`[data-id="${CSS.escape(id)}"][data-layer="${what}"]`);
    (again && !again.disabled ? again : $("layer-list").querySelector(`[data-id="${CSS.escape(id)}"]`))?.focus({ preventScroll: true });
  }
}

function bindLayers() {
  $("layer-list").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-layer]");
    if (!button || !design.editor) return;
    const editor = design.editor;
    const id = button.dataset.id;
    const what = button.dataset.layer;
    if (what === "pick") {
      // the focus goes to the work area, where the arrow keys move what was picked
      closeSheet(true);
      editor.select(id);
      $("face").focus({ preventScroll: true });
    } else if (what === "up") editor.moveLayer(id, 1);
    else if (what === "down") editor.moveLayer(id, -1);
    else if (what === "remove") editor.removeObject(id);
  });
}

function toggleSheet(name, button) {
  if (design.sheet === name) closeSheet();
  else openSheet(name, button);
}

function openSheet(name, button) {
  closeSheet(true);
  closeFontMenu();
  if (design.editor) design.editor.setTool("select");
  const sheet = $(`sheet-${name}`);
  design.sheet = name;
  design.opener = button;
  sheet.hidden = false;
  $("scrim").hidden = false;
  $("scrim").classList.toggle("clear", name === "text");
  button.setAttribute("aria-expanded", "true");
  if (name === "text" && window.getComputedStyle(sheet).position === "fixed") {
    // mobile bottom sheet: only nudge the work area down/up if the fixed bottom sheet covers it
    const faceRect = $("face").getBoundingClientRect();
    const top = faceRect.top - headerBottom() - 8;
    if (top > 0 && faceRect.bottom > window.innerHeight - sheet.offsetHeight) {
      window.scrollBy({ top, behavior: reducedMotion() ? "auto" : "smooth" });
    }
    return;
  }
  sheet.scrollIntoView({ block: "nearest", behavior: reducedMotion() ? "auto" : "smooth" });
  // in order of preference, not of the page: the close button comes first in every sheet
  const first =
    sheet.querySelector(".tile:not([hidden])") || sheet.querySelector(".layer-pick") || sheet.querySelector("[data-close]");
  if (first) first.focus({ preventScroll: true });
}

function closeSheet(quiet) {
  if (!design.sheet) return;
  $(`sheet-${design.sheet}`).hidden = true;
  $("scrim").hidden = true;
  if (design.opener) {
    design.opener.setAttribute("aria-expanded", "false");
    if (!quiet) design.opener.focus({ preventScroll: true });
  }
  design.sheet = null;
  design.opener = null;
}

// The stamps come in groups, one tab each; a pattern may take stamps from several groups, so the
// tiles all stay (with their picks) and only the shown group changes.
function setStampGroup(group) {
  design.stampGroup = group;
  for (const button of $("stamp-groups").children) {
    button.setAttribute("aria-pressed", String(button.dataset.group === group));
  }
  for (const tile of $("stamp-tiles").children) tile.hidden = tile.dataset.group !== group;
}

function setStampMode(mode) {
  design.stampMode = mode;
  for (const button of $("stamp-mode").children) {
    button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
  }
  $("pattern-controls").hidden = mode !== "pattern";
  $("sheet-stamps").classList.toggle("picking", mode === "pattern");
  renderPattern();
}

function renderPattern() {
  const pattern = design.stampMode === "pattern";
  $("stamp-hint").textContent = pattern
    ? `Choose up to ${LaserPattern.MAX_STAMPS} stamps, a size and a spacing, then fill the work area.`
    : "Tap a stamp to put it on the work area.";
  for (const tile of $("stamp-tiles").children) {
    const at = design.picks.indexOf(tile.dataset.stamp);
    tile.setAttribute("aria-pressed", String(pattern && at >= 0));
    tile.querySelector(".pick").textContent = pattern && at >= 0 ? String(at + 1) : "";
  }
  $("pattern-size").textContent = `${fmt(design.patternSize, 1)} mm`;
  $("pattern-gap").textContent = `${fmt(design.patternGap, 1)} mm`;
  const tiles = patternTiles();
  const fill = $("pattern-fill");
  fill.disabled = !tiles.length;
  fill.textContent = design.picks.length
    ? tiles.length
      ? `Fill the work area: ${tiles.length} stamps`
      : "Too big for the engrave area"
    : "Choose a stamp first";
}

function patternTiles() {
  if (!design.picks.length) return [];
  const face = state.face;
  return LaserPattern.fill({
    window: face.window_mm || [0, 0, face.width_mm, face.height_mm],
    size: design.patternSize,
    spacing: design.patternGap,
    stamps: design.picks,
  });
}

function stepPattern(which, by) {
  if (which === "pattern-size") design.patternSize = Math.min(30, Math.max(3, design.patternSize + by));
  else design.patternGap = Math.min(10, Math.max(0, design.patternGap + by));
  renderPattern();
}

function fillPattern() {
  const tiles = patternTiles();
  if (!tiles.length || !design.editor) return;
  const editor = design.editor;
  const size = design.patternSize;
  if (editor.state().count + tiles.length > LaserEditor.MAX_OBJECTS) {
    toast(
      `The work area holds at most ${LaserEditor.MAX_OBJECTS} things, so this pattern does not fit: delete some first, or choose bigger stamps.`,
      "error",
    );
    return;
  }
  editor.setTool("select");
  editor.batch(() => {
    for (const tile of tiles) editor.add({ type: "stamp", x: tile.x, y: tile.y, rot: 0, stamp: tile.stamp, size });
  });
  closeSheet();
  toast(`${tiles.length} stamps on the work area. Undo takes them all back at once.`, "ok");
}

function bindSheets() {
  $("shape-tiles").addEventListener("click", (event) => {
    const tile = event.target.closest(".tile");
    if (!tile || !design.editor) return;
    design.editor.addShape(tile.dataset.shape);
    closeSheet();
  });
  $("stamp-tiles").addEventListener("click", (event) => {
    const tile = event.target.closest(".tile");
    if (!tile || !design.editor) return;
    const id = tile.dataset.stamp;
    if (design.stampMode !== "pattern") {
      design.editor.addStamp(id);
      closeSheet();
      return;
    }
    const at = design.picks.indexOf(id);
    if (at >= 0) design.picks.splice(at, 1);
    else if (design.picks.length < LaserPattern.MAX_STAMPS) design.picks.push(id);
    else toast(`A pattern takes up to ${LaserPattern.MAX_STAMPS} stamps.`, "info");
    renderPattern();
  });
  $("stamp-groups").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-group]");
    if (button) setStampGroup(button.dataset.group);
  });
  $("stamp-mode").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-mode]");
    if (button) setStampMode(button.dataset.mode);
  });
  $("pattern-fill").addEventListener("click", fillPattern);
  for (const sheet of document.querySelectorAll(".sheet")) {
    sheet.querySelector("[data-close]").addEventListener("click", () => closeSheet());
  }
  $("scrim").addEventListener("click", () => closeSheet());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && design.sheet) {
      event.preventDefault();
      closeSheet();
    }
  });
  setStampMode("one");
  setStampGroup("basics");
}

// ------------------------------------------------------------------- label, alerts

// A label the station takes, from any text ("José ★" gives "Jose"): LaserEditor.asciiLabel.
function asciiLabel(text) {
  return LaserEditor.asciiLabel(text);
}

function autoLabel() {
  const text = design.editor ? design.editor.design().objects.find((o) => o.type === "text") : null;
  return (text && asciiLabel(text.text)) || "design";
}

function currentLabel() {
  return asciiLabel($("label").value) || autoLabel();
}

function renderLabel() {
  const field = $("label");
  if (!design.labelEdited && !focused(field)) field.value = autoLabel();
}

function bindLabel() {
  const field = $("label");
  field.addEventListener("input", () => {
    design.labelEdited = field.value.trim() !== "";
  });
  field.addEventListener("blur", () => {
    if (!design.labelEdited) field.value = autoLabel();
  });
}

function setAlert(text) {
  design.alert = text;
  design.alertKey = designKey();
  if (design.last) renderAlert(design.last);
}

function renderAlert(s) {
  const node = $("design-alert");
  let text = design.alert;
  const showBringInside = Boolean(!text && s.outside && !s.preview);
  if (showBringInside) {
    text =
      s.outside === 1
        ? "One thing is outside the engrave area. Move it inside the dashed line."
        : `${s.outside} things are outside the engrave area. Move them inside the dashed line.`;
  }
  $("design-alert-row").hidden = !text;
  $("bring-inside").hidden = !showBringInside;
  setText(node, text);
}

// ------------------------------------------------------------------- preview and queue

const WAITING_STAGES = new Set(["sent", "taken", "received", "queued", "ready", "previewing"]);

function findJobByRef(ref) {
  if (!ref || !state.jobs) return null;
  return state.jobs.find((j) => j.job_id === ref.job_id && j.attempt === ref.attempt) || null;
}

function activeReplacingRef() {
  if (!design.replacingRef) return null;
  const job = findJobByRef(design.replacingRef);
  if (job && !WAITING_STAGES.has(job.stage)) {
    design.replacingRef = null;
    return null;
  }
  return design.replacingRef;
}

function hasWaitingPreview() {
  if (activeReplacingRef()) return true;
  if ((state.jobs || []).some((j) => WAITING_STAGES.has(j.stage) && !j.cancel_asked)) return true;
  const cur = state.station && state.station.job;
  return Boolean(cur && cur.ours && ["queued", "ready", "previewing"].includes(cur.state));
}

function renderPreviewButton() {
  const s = design.last;
  const button = $("preview");
  const busy = design.pending && design.mode === "edit";
  button.disabled = !s || s.empty || busy;
  button.classList.toggle("busy", busy);
  button.hidden = design.mode !== "edit";
  $("go").hidden = design.mode !== "edit";
  $("preview-text").textContent = busy
    ? "Sending preview to laser…"
    : hasWaitingPreview()
      ? "Update laser preview"
      : "Preview & send to laser";
  $("editor").dataset.mode = design.mode;
  if (design.mode !== "edit") {
    $("rough").hidden = true;
    $("rough-note").hidden = true;
    rough.key = ""; // drawn again on the way back to editing
  } else {
    scheduleRough();
  }
  placeGo();
}

async function runPreview() {
  const editor = design.editor;
  if (!editor || editor.state().empty) return;
  const dropStalePreview = () => {
    if (design.mode !== "edit") {
      editor.showPreview(null);
      if (design.mode !== "edit") leavePreviewMode();
    }
  };
  // the converter must get the letters the design names, never Plex Mono in their place
  if (!(await loadFacesOf(editor.design()))) {
    dropStalePreview();
    renderPreviewBar();
    toast("A font of this design did not load, so it cannot be previewed yet. Try again in a moment.", "error");
    return;
  }
  const material = $("material").value || null;
  if (!material) {
    setAlert("Pick a material preset first.");
    return;
  }
  const passes = window.LaserControls ? window.LaserControls.expandedPasses() : null;
  if (window.LaserControls && window.LaserControls.hasLimitError()) {
    dropStalePreview();
    setAlert(window.LaserControls.limitError());
    return;
  }
  const asked = ++design.asked;
  const key = designKey();
  const label = currentLabel();
  design.pending = true;
  stopPlay();
  renderPreviewButton();
  renderPreviewBar();
  try {
    if (rp.dirty) await saveRedPreviewNow();
    const sent = { svg: editor.toSVG(), name: `${label}.svg`, material, colours: editor.colours() };
    if (passes && passes.length) sent.passes = passes;
    // the design travels with the check, so the job can be opened in the editor again; one the
    // Pi would not keep is left out (the check itself never depends on it)
    const kept = editor.design();
    if (jsonBytes(kept) <= MAX_DESIGN_BYTES) sent.design = kept;
    // the whole body, measured as it is sent: the design goes first, then the check is refused
    if (sent.design && jsonBytes(sent) > MAX_CHECK_BYTES) delete sent.design;
    if (jsonBytes(sent) > MAX_CHECK_BYTES) {
      dropStalePreview();
      setAlert(
        "This design is too large to send to the Pi (over 5,000,000 bytes). Make an imported file smaller, or take something off the work area.",
      );
      return;
    }
    const answer = await api("POST", "/api/v1/designs/check", sent, undefined, LONG_WAIT_MS);
    if (asked !== design.asked || key !== designKey()) return;
    if (answer.refusal) {
      dropStalePreview();
      setAlert(`The station cannot engrave this: ${answer.refusal}`);
      return;
    }
    design.replacingRef = null;
    const payload = { sha256: answer.sha256, material, label, replace_waiting: true };
    if (passes && passes.length) payload.passes = passes;
    const queued = await api("POST", "/api/v1/jobs", payload);
    if (asked !== design.asked) {
      toast(`Sent "${label}" to the station for red-light preview.`, "ok");
      poll(true);
      return;
    }
    design.check = { ...answer, material, passes };
    design.queuedRef = { job_id: queued.job_id, attempt: queued.attempt || 1 };
    design.mode = "queued";
    editor.showPreview(answer.paths);
    renderPreviewBar();
    $("face").closest(".face-wrap").scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "nearest" });
    startBurnLoop();
    toast(`Sent "${label}" to the station for red-light preview.`, "ok");
    poll(true);
  } catch (error) {
    if (asked === design.asked) {
      dropStalePreview();
      setAlert(error.message);
    }
  } finally {
    if (asked === design.asked) {
      design.pending = false;
      renderPreviewButton();
      renderPreviewBar();
      if (design.last) renderContext(design.last);
    }
  }
}

function leavePreviewMode() {
  if (design.queuedRef) {
    const job = findJobByRef(design.queuedRef);
    if (!job || (WAITING_STAGES.has(job.stage) && !job.cancel_asked)) {
      design.replacingRef = design.queuedRef;
    }
  }
  design.queuedRef = null;
  design.mode = "edit";
  design.check = null;
  design.following = false;
  stopPlay();
  renderPreviewButton();
}

function queuedJob() {
  const byRef = findJobByRef(design.queuedRef);
  if (byRef) return byRef;
  const sha = design.check && design.check.sha256;
  if (!sha || !state.jobs) return null;
  const ours = state.jobs.filter((job) => job.artwork.includes(sha));
  // the same design queued twice: the newest job is this one
  return ours.reduce((a, b) => (!a || String(b.created_at || "") > String(a.created_at || "") ? b : a), null);
}

function renderPreviewBar() {
  const bar = $("preview-bar");
  const shown = design.mode !== "edit" && Boolean(design.check);
  if (design.last) renderContext(design.last);
  if (!shown) return;
  const check = design.check;
  bar.dataset.state = "queued";
  const material = chosenMaterial();
  const job = queuedJob();
  const engraved = Boolean(job && job.stage === "done");
  const terminal = Boolean(job && !WAITING_STAGES.has(job.stage) && job.stage !== "marking" && job.stage !== "started");
  if ((engraved || terminal) && design.playLoop) {
    stopPlay();
    if (design.editor) design.editor.setBurnProgress(null);
    $("pv-scrub").value = "1000";
  }
  $("pv-title").textContent = engraved
    ? "Engraved."
    : terminal
      ? STAGE_WORDS[job.stage] || "Finished."
      : "Sent to laser — red preview ready.";
  $("pv-time").textContent = typeof check.estimate_s === "number" ? `about ${Math.ceil(check.estimate_s)} s` : "";
  const stageText = job ? STAGE_WORDS[job.stage] || job.stage : "Waiting for the station…";
  const bits = [stageText];
  if (material) bits.push(`On ${material.display_name}`);
  if (typeof check.pass_count === "number" && check.pass_count > 1) bits.push(`${check.pass_count} passes`);
  if (typeof check.total_dose_j_mm2 === "number") bits.push(`${check.total_dose_j_mm2.toFixed(2)} J/mm²`);
  $("pv-detail").textContent = bits.join(" · ");
  const ignored = check.ignored || [];
  $("pv-ignored").hidden = !ignored.length;
  const count = ignored.reduce((sum, item) => sum + Number(item[1] || 0), 0);
  $("pv-ignored-sum").textContent = `Not engraved: ${count} ${count === 1 ? "thing" : "things"}`;
  $("pv-ignored-list").replaceChildren(
    ...ignored.map(([reason, n]) => el("li", { text: `${reason} (${n})` })),
  );
  const warnings = Array.isArray(check.warnings) ? check.warnings : [];
  const warnEl = $("pv-warnings");
  if (warnEl) {
    warnEl.hidden = !warnings.length;
    warnEl.textContent = warnings.join(" ");
  }
  $("pv-note").textContent = "";
  const canCancel =
    !design.pending &&
    Boolean(design.queuedRef) &&
    (!job || (WAITING_STAGES.has(job.stage) && !job.cancel_asked));
  $("pv-cancel").hidden = !canCancel;
  $("pv-cancel").disabled = false;
  $("pv-new").hidden = false;
  $("pv-again").hidden = false;
  $("pv-save").hidden = false;
}

async function cancelQueuedPreview() {
  const ref = design.queuedRef;
  if (!ref) return;
  $("pv-cancel").disabled = true;
  try {
    await api("POST", `/api/v1/jobs/${ref.job_id}/${ref.attempt}/cancel`, {});
    design.queuedRef = null;
    design.replacingRef = null;
    if (design.editor) design.editor.showPreview(null);
    toast("Cancelled preview on the station.", "ok");
    poll(true);
  } catch (error) {
    toast(error.message, "error");
    $("pv-cancel").disabled = false;
  }
}

function stopPlay() {
  design.playLoop = false;
  if (design.play) cancelAnimationFrame(design.play);
  clearTimeout(design.playEnd);
  design.play = 0;
  setPlayButton(false);
}

// Play becomes Pause while the burn plays.
function setPlayButton(playing) {
  const button = $("pv-play");
  button.classList.toggle("playing", playing);
  button.setAttribute("aria-label", playing ? "Pause the burn" : "Play the burn");
  button.title = playing ? "Pause" : "Play";
  $("pv-play-icon").className = `icon ${playing ? "i-pause" : "i-play"}`;
}

function startBurnLoop() {
  const editor = design.editor;
  if (!editor) return;
  stopPlay();
  const scrub = $("pv-scrub");
  if (reducedMotion()) {
    scrub.value = "1000";
    editor.setBurnProgress(null);
    return;
  }
  const sweepMs = 2500;
  const holdMs = 700;
  const cycleMs = sweepMs + holdMs;
  const from = Number(scrub.value) >= 1000 ? 0 : Number(scrub.value) / 1000;
  const start = performance.now() - from * sweepMs;
  design.playLoop = true;
  setPlayButton(true);
  const step = (now) => {
    if (!design.playLoop || design.mode === "edit") {
      stopPlay();
      return;
    }
    const phase = (now - start) % cycleMs;
    if (phase < sweepMs) {
      const t = phase / sweepMs;
      scrub.value = String(Math.round(t * 1000));
      editor.setBurnProgress(t);
    } else {
      scrub.value = "1000";
      editor.setBurnProgress(null);
    }
    design.play = requestAnimationFrame(step);
  };
  design.play = requestAnimationFrame(step);
}

// Play runs here, not in the editor, so the scrubber moves with the sweep.
function playBurn() {
  const editor = design.editor;
  if (design.play) {
    stopPlay();
    return;
  }
  const job = queuedJob();
  const stillWaiting = !job || WAITING_STAGES.has(job.stage);
  if (stillWaiting) {
    startBurnLoop();
    return;
  }
  const scrub = $("pv-scrub");
  if (reducedMotion()) {
    scrub.value = "1000";
    editor.setBurnProgress(null);
    return;
  }
  const length = 2500;
  const from = Number(scrub.value) >= 1000 ? 0 : Number(scrub.value) / 1000;
  const start = performance.now() - from * length;
  setPlayButton(true);
  const step = (now) => {
    const t = Math.min(1, (now - start) / length);
    scrub.value = String(Math.round(t * 1000));
    if (t >= 1) {
      editor.setBurnProgress(null);
      stopPlay();
      return;
    }
    editor.setBurnProgress(t);
    design.play = requestAnimationFrame(step);
  };
  design.play = requestAnimationFrame(step);
  // a hidden tab gets no animation frames: the play still ends, with the burn whole
  design.playEnd = setTimeout(() => step(start + length), length * (1 - from) + 100);
}

// While the station engraves the previewed job, the work area follows its progress.
function followBurn(station) {
  if (!design.editor || design.mode === "edit" || !design.check) return;
  const sha = design.check.sha256;
  const job = station.job && station.job.job_id ? station.job : null;
  const ours =
    job &&
    (state.jobs || []).some(
      (j) => j.job_id === job.job_id && j.attempt === job.attempt && j.artwork.includes(sha),
    );
  if (ours && station.mode === "marking" && typeof station.progress === "number") {
    stopPlay();
    design.following = true;
    design.editor.setBurnProgress(station.progress);
    $("pv-scrub").value = String(Math.round(station.progress * 1000));
  } else if (design.following) {
    design.following = false;
    design.editor.setBurnProgress(null);
    $("pv-scrub").value = "1000";
  }
  if (design.mode === "queued") renderPreviewBar();
}

// ------------------------------------------------------------------ the rough time
//
// "≈ N s" beside the primary button, about 400 ms after the last change: the composed design is
// drawn into a canvas through an <img> from a blob: URL, its covered pixels give the engraved
// area, and LaserEditor.roughSeconds turns that into a time with the material's passes. Nothing
// is asked of the server while editing: the passes and limits come from the setup, read once
// when the station's materials change. Anything it cannot judge shows nothing.

const rough = { timer: 0, seq: 0, key: "", passes: null, limits: null, setupKey: "", canvas: null };
const ROUGH_MM_PER_PX = 0.05;

async function loadRoughSetup() {
  const key = JSON.stringify(state.materials);
  if (rough.setupKey === key) return;
  rough.setupKey = key;
  try {
    const data = await api("GET", "/api/v1/setup");
    const passes = {};
    for (const m of data.station.materials || []) passes[m.name] = m.passes;
    rough.passes = passes;
    rough.limits = data.station.plan_limits || null;
  } catch (error) {
    rough.setupKey = ""; // asked again with the next status
    rough.passes = null;
  }
  rough.key = "";
  scheduleRough();
}

function scheduleRough() {
  const key = design.editor ? `${designKey()}|${Boolean(rough.passes)}` : "";
  if (key === rough.key) return;
  rough.key = key;
  clearTimeout(rough.timer);
  rough.seq += 1; // an answer still being drawn is not shown
  rough.timer = setTimeout(measureRough, 400);
}

// An import whose file paints a colour left unticked: the picture would count it, the laser not.
function roughCannotJudge(value) {
  return value.objects.some(
    (o) => o.type === "import" && (o.found_colours || []).some((c) => c !== BLACK && !(o.colours || []).includes(c)),
  );
}

function measureRough() {
  const seq = ++rough.seq;
  const editor = design.editor;
  const material = chosenMaterial();
  const active = window.LaserControls ? window.LaserControls.expandedPasses() : null;
  const passes = active && active.length ? active : material && rough.passes ? rough.passes[material.name] : null;
  const limitsObj = Object.keys(state.limits || {}).length ? state.limits : rough.limits;
  const value = editor ? editor.design() : null;
  // something outside the engrave area: Preview refuses it, so no figure either
  const outside = design.last && design.last.outside;
  if (!value || !value.objects.length || outside || !passes || !limitsObj || roughCannotJudge(value) || !facesReady(value)) {
    showRough(null);
    return;
  }
  const face = state.face;
  const width = Math.min(2400, Math.ceil(face.width_mm / ROUGH_MM_PER_PX));
  const mm = face.width_mm / width;
  const height = Math.max(1, Math.round(face.height_mm / mm));
  // drawn at the canvas's own size, in pixels, whatever the browser does with millimetres
  const svg = editor.toSVG().replace(new RegExp(' width="[^"]*" height="[^"]*"'), ` width="${width}" height="${height}"`);
  let url = "";
  try {
    url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
  } catch (error) {
    showRough(null);
    return;
  }
  const img = new Image();
  const done = (seconds) => {
    URL.revokeObjectURL(url);
    if (seq === rough.seq) showRough(seconds);
  };
  img.onload = () => {
    let seconds = null;
    try {
      const canvas = rough.canvas || (rough.canvas = document.createElement("canvas"));
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      ctx.drawImage(img, 0, 0, width, height);
      const data = ctx.getImageData(0, 0, width, height).data;
      seconds = LaserEditor.roughSeconds({ data, width, height, mm, stride: 4 }, passes, limitsObj);
    } catch (error) {
      seconds = null; // a browser that will not read the picture back: no figure
    }
    done(seconds);
  };
  img.onerror = () => done(null);
  img.src = url;
}

function showRough(seconds) {
  const out = $("rough");
  const note = $("rough-note");
  // nothing covered (a text with no letters drawn) is nothing to engrave: no figure
  const shown = typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0 && design.mode === "edit";
  out.hidden = !shown;
  if (!shown) {
    note.hidden = true;
    out.classList.remove("over");
    return;
  }
  const n = Math.max(1, Math.round(seconds));
  const limit = rough.limits && rough.limits.max_seconds;
  const over = typeof limit === "number" && seconds > limit;
  out.textContent = `≈ ${n} s`;
  out.title = `A rough time to engrave: about ${n} s. Preview gives the station's own figure.`;
  out.setAttribute("aria-label", `Rough time to engrave: about ${n} seconds`);
  out.classList.toggle("over", over);
  note.hidden = !over;
  note.textContent = over ? `Too long for one job (the limit is ${Math.round(limit)} s).` : "";
}

function onMaterialChange() {
  if (window.LaserControls) window.LaserControls.loadMaterial(chosenMaterial());
  scheduleRough();
  renderMaterialNote();
  applyPalette();
  if (design.mode !== "edit") {
    if (design.editor) design.editor.showPreview(null);
    if (design.mode !== "edit") leavePreviewMode();
  }
  renderPreviewBar();
}

function onPassesChange() {
  scheduleRough();
  if (design.mode !== "edit") {
    if (design.editor) design.editor.showPreview(null);
    if (design.mode !== "edit") leavePreviewMode();
  }
  renderPreviewBar();
}

function bindPreview() {
  $("preview").addEventListener("click", runPreview);
  $("pv-again").addEventListener("click", () => design.editor.showPreview(null));
  $("pv-cancel").addEventListener("click", cancelQueuedPreview);
  $("pv-new").addEventListener("click", () => {
    design.queuedRef = null;
    design.replacingRef = null;
    design.labelEdited = false;
    design.editor.setTool("select");
    design.editor.clear();
    toast("A new design. Undo brings the last one back.", "info");
  });
  $("pv-save").addEventListener("click", () => openDesigns($("pv-save")));
  $("pv-play").addEventListener("click", playBurn);
  $("pv-scrub").addEventListener("input", () => {
    stopPlay();
    const t = Number($("pv-scrub").value) / 1000;
    design.editor.setBurnProgress(t >= 1 ? null : t);
  });
}

function stickDesign() {
  const card = $("new-job");
  let raf = 0;
  const place = () => {
    raf = 0;
    card.classList.toggle("tall", card.offsetHeight > window.innerHeight - 100);
    const top = Math.min(84, window.innerHeight - card.offsetHeight - 16);
    card.style.setProperty("--sticky-top", `${top}px`);
  };
  const schedule = () => {
    if (!raf) raf = requestAnimationFrame(place);
  };
  if (window.ResizeObserver) new ResizeObserver(schedule).observe(card);
  window.addEventListener("resize", schedule);
  place();
}

function bindDesign() {
  stickDesign();
  watchViewport();
  watchFingers();
  bindGo();
  bindStarters();
  bindContext();
  bindTextOptions();
  bindLayers();
  bindDock();
  bindSheets();
  bindLabel();
  bindPreview();
  bindSaved();
  $("bring-inside").addEventListener("click", () => {
    if (design.editor) design.editor.bringInside();
  });
}

// --------------------------------------------------------- designs you can come back to
//
// Saved designs are kept on the Pi (/api/v1/designs), for every phone and laptop; a job made
// from the editor keeps its design too, so History can open it again. Both sheets are <dialog>s
// in the browser's top layer, so toasts would hide behind them: what happens in the Designs
// sheet is said in the sheet itself.

const MAX_DESIGN_BYTES = 1000000;
const MAX_CHECK_BYTES = 5000000; // the server's limit for a designs/check body
const saved = { gen: 0, urls: [], renaming: "", opener: null, answer: null, busy: false, watcher: null };

function jsonBytes(value) {
  return new TextEncoder().encode(JSON.stringify(value)).length;
}

// The small confirm sheet: resolves true for the yes button; Keep, Escape or a tap outside
// resolve false. Never window.confirm. The buttons answer at once: a dialog's close event can
// come late (with no animation frames it waited until the next one), so nothing waits on it.
function askConfirm(text, yes) {
  const box = $("confirm");
  if (box.open || saved.answer) return Promise.resolve(false);
  $("confirm-text").textContent = text;
  $("confirm-yes").textContent = yes;
  return new Promise((resolve) => {
    saved.answer = resolve;
    box.showModal();
    $("confirm-keep").focus();
  });
}

function answerConfirm(yes) {
  const resolve = saved.answer;
  saved.answer = null;
  if ($("confirm").open) $("confirm").close();
  if (resolve) resolve(yes);
}

// A tap on a dialog's backdrop lands on the dialog itself, outside its box.
function closeOnBackdrop(box, close) {
  let armed = true;
  box.addEventListener("pointerdown", (event) => {
    const r = box.getBoundingClientRect();
    armed =
      event.target === box &&
      (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom);
  });
  box.addEventListener("click", (event) => {
    if (!armed || event.target !== box) {
      armed = true;
      return;
    }
    const r = box.getBoundingClientRect();
    const inside = event.clientX >= r.left && event.clientX <= r.right && event.clientY >= r.top && event.clientY <= r.bottom;
    if (!inside) close();
  });
}

// Puts a design on the work area, asking first when the work area is not empty. True when it did.
async function replaceDesign(value, name) {
  const editor = design.editor;
  if (!editor) return false;
  // its fonts first, so the sizes are checked against the right letters
  const arrived = await loadFacesOf(value);
  // it came from the Pi, written by any device: read it before anything on the work area is touched
  const check = LaserEditor.validate(value, design.fonts);
  if (check.damaged || (!check.objects.length && (check.dropped || check.stamps))) {
    const sentence = check.dropped || check.damaged
      ? "This design could not be read, so the work area was left as it was."
      : `${LaserEditor.loadNotes(check).join(" ")} Nothing else was left, so the work area was left as it was.`;
    // a toast would be hidden behind the Designs sheet: it is said in the sheet then
    if ($("designs-sheet").open) setDesignsNote(sentence, true);
    else toast(sentence, "error");
    return false;
  }
  if (!editor.state().empty && !(await askConfirm("Replace the design on the work area?", "Replace"))) return false;
  design.queuedRef = null;
  design.replacingRef = null;
  editor.setTool("select");
  const result = editor.load(value);
  const notes = LaserEditor.loadNotes(result);
  if (result.dropped) {
    const what = result.dropped === 1 ? "One thing" : `${result.dropped} things`;
    notes.unshift(`${what} of this design could not be read, so ${result.dropped === 1 ? "it was" : "they were"} left out.`);
  }
  if (!arrived) notes.push("A font of this design did not load, so Preview waits until it does: try again in a moment.");
  if (notes.length) toast(notes.join(" "), "error");
  const label = asciiLabel(name || "");
  design.labelEdited = Boolean(label);
  $("label").value = label || autoLabel();
  dropLostImports(); // an import whose upload the Pi no longer keeps is taken off, with a toast
  return true;
}

async function openJobDesign(job) {
  try {
    const answer = await api("GET", `/api/v1/jobs/${job.job_id}/${job.attempt}/design`);
    if (await replaceDesign(answer.design, job.label)) {
      toast(`"${job.label}" is on the work area again.`, "ok");
      $("new-job").scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "start" });
    }
  } catch (error) {
    toast(error.message, "error");
  }
}

function setDesignsNote(text, bad) {
  const note = $("designs-note");
  note.textContent = text;
  note.classList.toggle("bad", Boolean(bad));
}

function renderSaveRow() {
  const empty = !design.editor || design.editor.state().empty;
  $("save-go").disabled = empty;
  if (empty) setDesignsNote("Put something on the work area to save it.");
}

function openDesigns(opener) {
  closeSheet(true);
  const box = $("designs-sheet");
  if (!box.open) resetDesigns();
  saved.opener = opener || null;
  saved.renaming = "";
  $("save-name").value = currentLabel();
  setDesignsNote("");
  renderSaveRow();
  if (!box.open) box.showModal();
  if (!$("save-go").disabled) $("save-name").focus();
  else $("designs-close").focus();
  loadSaved();
}

function revokeThumbs() {
  for (const url of saved.urls) URL.revokeObjectURL(url);
  saved.urls = [];
}

// The pictures' blob: URLs are let go, and anything still on its way for the sheet is dropped:
// when it closes, whichever way (the close event), and again before it opens, in case that event
// has not come yet.
function resetDesigns() {
  saved.gen += 1;
  saved.renaming = "";
  if (saved.watcher) saved.watcher.disconnect();
  saved.watcher = null;
  revokeThumbs();
  $("design-list").replaceChildren();
}

function closeDesigns() {
  const box = $("designs-sheet");
  if (box.open) box.close();
  resetDesigns();
  if (saved.opener) saved.opener.focus({ preventScroll: true });
  saved.opener = null;
}

async function loadSaved() {
  const gen = ++saved.gen;
  let list;
  try {
    list = (await api("GET", "/api/v1/designs")).designs;
  } catch (error) {
    if (gen === saved.gen) setDesignsNote(error.message, true);
    return;
  }
  if (gen !== saved.gen || !$("designs-sheet").open) return;
  revokeThumbs();
  saved.renaming = ""; // the rows are new: a rename that was open has gone with them
  $("designs-empty").hidden = list.length > 0;
  $("design-list").replaceChildren(...list.map(savedRow));
  // the list carries no bodies: a row's picture is fetched when the row comes into view, one
  // request at a time; the rows are measured now too, as an observer may not report at once
  if (saved.watcher) saved.watcher.disconnect();
  saved.watcher = window.IntersectionObserver ? new IntersectionObserver(() => thumbsInView(gen)) : null;
  for (const row of $("design-list").children) if (saved.watcher) saved.watcher.observe(row);
  thumbsInView(gen);
}

// Marks the rows that can be seen in the sheet as wanted, and fetches their pictures.
function thumbsInView(gen) {
  const box = $("designs-sheet");
  if (gen !== saved.gen || !box.open) return;
  const view = box.getBoundingClientRect();
  for (const row of $("design-list").children) {
    if (row.dataset.thumb) continue;
    const r = row.getBoundingClientRect();
    if (r.height > 0 && r.bottom > view.top && r.top < view.bottom) row.dataset.thumb = "wanted";
  }
  pumpThumbs();
}

async function pumpThumbs() {
  if (saved.busy) return; // one request at a time
  saved.busy = true;
  const gen = saved.gen;
  try {
    for (;;) {
      if (gen !== saved.gen || !$("designs-sheet").open) return;
      const row = $("design-list").querySelector('li[data-thumb="wanted"]');
      if (!row) return;
      row.dataset.thumb = "asked";
      let body;
      try {
        body = await api("GET", `/api/v1/designs/${encodeURIComponent(row.dataset.id)}`);
      } catch (error) {
        continue; // no picture, the row still works
      }
      if (gen !== saved.gen) return;
      await showThumb(gen, row.dataset.id, body.design);
    }
  } finally {
    saved.busy = false;
    // the sheet was opened again while a request was out: carry on with its rows
    if (gen !== saved.gen) thumbsInView(saved.gen);
  }
}

function savedRow(item) {
  const part = el("div", { class: "part" }, el("img", { alt: "", "data-id": item.id }));
  paintPart(part, currentPalette());
  const name = el("p", { class: "saved-name", text: item.name, title: item.name });
  const actions = el(
    "div",
    { class: "saved-actions" },
    el("button", { type: "button", class: "small primary", "data-saved": "open" }, el("span", { text: "Open" })),
    el("button", { type: "button", class: "small", "data-saved": "rename" }, el("span", { text: "Rename" })),
    el("button", { type: "button", class: "small danger", "data-saved": "delete" }, el("span", { text: "Delete" })),
  );
  return el("li", { class: "saved-row", "data-id": item.id, "data-name": item.name }, part, el("div", { class: "saved-body" }, name, actions));
}

// The picture: the design composed here, as the page sends it, shown through a blob: URL on a
// small picture of the work area in the chosen material's colour.
async function showThumb(gen, id, value) {
  await loadFacesOf(value); // a face that does not come is drawn in Plex Mono, in the picture only
  if (gen !== saved.gen || !$("designs-sheet").open) return;
  const img = $("design-list").querySelector(`img[data-id="${CSS.escape(id)}"]`);
  if (!img) return;
  let svg;
  try {
    svg = LaserEditor.compose(value, state.face, design.fonts);
  } catch (error) {
    return; // no picture, the row still works
  }
  const url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
  saved.urls.push(url);
  img.src = url;
}

async function saveCurrent() {
  const editor = design.editor;
  // Enter in the name field must not save a second time while the first is on its way
  if (!editor || editor.state().empty || $("save-go").disabled) return;
  const name = $("save-name").value.trim();
  if (!name) {
    setDesignsNote("Give the design a name first.", true);
    $("save-name").focus();
    return;
  }
  const value = editor.design();
  if (jsonBytes(value) > MAX_DESIGN_BYTES) {
    setDesignsNote("This design is larger than 1,000,000 bytes, so the Pi cannot keep it.", true);
    return;
  }
  $("save-go").disabled = true;
  try {
    await api("POST", "/api/v1/designs", { name, design: value });
    setDesignsNote(`Saved "${name}".`);
    await loadSaved();
  } catch (error) {
    setDesignsNote(error.message, true);
  } finally {
    renderSaveRow();
  }
}

async function openSaved(id, name) {
  try {
    const answer = await api("GET", `/api/v1/designs/${id}`);
    if (!(await replaceDesign(answer.design, answer.name))) return;
    closeDesigns();
    toast(`"${answer.name}" is on the work area.`, "ok");
  } catch (error) {
    setDesignsNote(error.message, true);
  }
}

function startRename(row) {
  if (saved.renaming) return;
  saved.renaming = row.dataset.id;
  const field = el("input", { type: "text", maxlength: "80", autocomplete: "off", enterkeyhint: "done", "aria-label": "New name" });
  field.value = row.dataset.name;
  row.querySelector(".saved-name").replaceChildren(field);
  const actions = row.querySelector(".saved-actions");
  actions.replaceChildren(
    el("button", { type: "button", class: "small primary", "data-saved": "rename-save" }, el("span", { text: "Save name" })),
    el("button", { type: "button", class: "small", "data-saved": "rename-cancel" }, el("span", { text: "Cancel" })),
  );
  field.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      finishRename(row);
    } else if (event.key === "Escape") {
      event.preventDefault(); // the sheet stays open: Escape only leaves the field
      event.stopPropagation();
      cancelRename(row);
    }
  });
  field.focus();
  field.select();
}

function cancelRename(row) {
  saved.renaming = "";
  row.replaceWith(savedRow({ id: row.dataset.id, name: row.dataset.name }));
  const fresh = $("design-list").querySelector(`li[data-id="${CSS.escape(row.dataset.id)}"]`);
  // the picture comes back with the next look at the list
  const img = row.querySelector("img");
  if (fresh && img && img.src) fresh.querySelector("img").src = img.src;
}

async function finishRename(row) {
  const field = row.querySelector(".saved-name input");
  const name = field ? field.value.trim() : "";
  if (!name) {
    setDesignsNote("A name needs at least one letter.", true);
    return;
  }
  try {
    await api("POST", `/api/v1/designs/${row.dataset.id}`, { name });
    row.dataset.name = name;
    cancelRename(row);
    setDesignsNote(`Renamed to "${name}".`);
  } catch (error) {
    setDesignsNote(error.message, true);
  }
}

async function deleteSaved(row) {
  const name = row.dataset.name;
  if (row.dataset.busy) return;
  if (!(await askConfirm(`Delete "${name}"? It cannot be brought back.`, "Delete"))) return;
  row.dataset.busy = "1";
  try {
    await api("POST", `/api/v1/designs/${row.dataset.id}/delete`, {});
    setDesignsNote(`Deleted "${name}".`);
    await loadSaved();
  } catch (error) {
    setDesignsNote(error.message, true);
  } finally {
    delete row.dataset.busy;
  }
}

function bindSaved() {
  const box = $("designs-sheet");
  $("designs-open").addEventListener("click", () => openDesigns($("designs-open")));
  $("designs-close").addEventListener("click", closeDesigns);
  box.addEventListener("close", () => {
    if (!box.open) closeDesigns(); // Escape; a late event after a reopen is left alone
  });
  closeOnBackdrop(box, closeDesigns);
  $("save-go").addEventListener("click", saveCurrent);
  $("save-name").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      saveCurrent();
    }
  });
  // scrolling the list brings rows into view (the observer does too, where it reports)
  $("designs-sheet").addEventListener("scroll", () => thumbsInView(saved.gen), { capture: true, passive: true });
  $("design-list").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-saved]");
    const row = button && button.closest(".saved-row");
    if (!row) return;
    const what = button.dataset.saved;
    if (what === "open") openSaved(row.dataset.id, row.dataset.name);
    else if (what === "rename") startRename(row);
    else if (what === "rename-save") finishRename(row);
    else if (what === "rename-cancel") cancelRename(row);
    else if (what === "delete") deleteSaved(row);
  });
  $("confirm-yes").addEventListener("click", () => answerConfirm(true));
  $("confirm-keep").addEventListener("click", () => answerConfirm(false));
  $("confirm").addEventListener("close", () => {
    if (!$("confirm").open) answerConfirm(false); // Escape
  });
  closeOnBackdrop($("confirm"), () => answerConfirm(false));
}

// The materials are chips with a swatch. The hidden <select id="material"> stays the one place
// the chosen material is read from; a chip sets it and goes the same way as a change of it.
function renderMaterials(settingsError) {
  const select = $("material");
  const current = select.value;
  const key = JSON.stringify(state.materials);
  if (select.dataset.key !== key) {
    select.dataset.key = key;
    select.replaceChildren(
      ...state.materials.map((m) => el("option", { value: m.name, text: m.display_name })),
    );
    const keep = state.materials.find((m) => m.name === current);
    const first = keep || state.materials[0];
    if (first) select.value = first.name;
    $("material-chips").replaceChildren(...state.materials.map(materialChip));
    if (select.value !== current) onMaterialChange();
  }
  loadRoughSetup(); // asks only when the materials changed, or the last asking failed
  $("material-note").dataset.settingsError = settingsError || "";
  renderMaterialNote();
}

function materialChip(m) {
  const swatch = el("span", { class: "swatch", "aria-hidden": "true" });
  paintPart(swatch, LaserPalette.forMaterial(m.surface || m.name, m.display_name));
  const text = el("span", { class: "mchip-text" }, el("span", { class: "mchip-name", text: m.display_name }));
  let chipTitle = m.display_name;
  if (!m.calibrated) {
    text.append(el("span", { class: "mchip-sub", text: "suggested" }));
    chipTitle = `${m.display_name} — starting estimate; run a quick Test Grid on your own material to dial it in.`;
  } else if (m.builtin && m.edited) {
    text.append(el("span", { class: "mchip-sub edited", text: "edited" }));
  } else if (m.builtin === false) {
    text.append(el("span", { class: "mchip-sub", text: "custom" }));
  }
  return el(
    "button",
    {
      type: "button",
      class: "mchip",
      title: chipTitle,
      "data-material": m.name,
      "aria-pressed": String($("material").value === m.name),
      onclick: () => {
        if ($("material").value === m.name && !(window.LaserControls && window.LaserControls.isCustomized())) return;
        $("material").value = m.name;
        onMaterialChange();
      },
    },
    swatch,
    text,
  );
}

function renderMaterialNote() {
  const note = $("material-note");
  const chosen = chosenMaterial();
  for (const chip of $("material-chips").children) {
    chip.setAttribute("aria-pressed", String(Boolean(chosen) && chip.dataset.material === chosen.name));
  }
  const parts = [];
  if (note.dataset.settingsError) parts.push(`The station's settings could not be read: ${note.dataset.settingsError}`);
  if (!state.materials.length) parts.push("The station has no materials set up.");
  else if (chosen && chosen.note) parts.push(chosen.note);
  note.textContent = parts.join(" ");
}

// -------------------------------------------------------------------------- setup

async function loadSetup() {
  const box = $("setup");
  try {
    const data = await api("GET", "/api/v1/setup");
    renderSetupNetwork(data.network);
    renderSetupAccess(data.web);
    box.replaceChildren(...setupSections(data));
  } catch (error) {
    box.replaceChildren(el("p", { class: "error", text: error.message }));
  }
}

function accessModeLabel(web) {
  const mode = web && web.auth_mode;
  if (mode === "password") return "Password protected";
  if (mode === "none") return "No password (open on LAN)";
  if (mode === "config_off" || (web && !web.require_password)) {
    return "Disabled in web.toml (require_password = false)";
  }
  return "Not configured yet";
}

function renderSetupNetwork(net) {
  const host = $("setup-network");
  if (!host) return;
  if (!net || typeof net !== "object") {
    host.replaceChildren();
    return;
  }
  const rows = [];
  if (net.mode === "hotspot") {
    rows.push(["Mode", "Setup hotspot active"]);
    if (net.ssid) rows.push(["Hotspot Wi-Fi", net.ssid]);
  } else {
    let conn = "Connected";
    if (net.connection === "ethernet") conn = "Ethernet";
    else if (net.connection === "wifi") conn = net.ssid ? `Wi-Fi (${net.ssid})` : "Wi-Fi";
    rows.push(["Connection", conn]);
  }
  if (net.lan_url) rows.push(["Studio address", net.lan_url]);
  else if (net.hostname) rows.push(["Hostname", `${net.hostname}.local`]);
  if (net.ip4) rows.push(["LAN IP", net.ip4]);
  host.replaceChildren(el("h3", { text: "Network" }), table(rows));
}

function renderSetupAccess(web) {
  const host = $("setup-access");
  const badge = $("access-mode-badge");
  if (!host) return;
  const mode = (web && web.auth_mode) || (web && !web.require_password ? "config_off" : "unconfigured");
  $("logout").hidden = mode !== "password";
  if (badge) {
    badge.hidden = false;
    if (mode === "password") {
      badge.className = "badge verified";
      badge.textContent = "Password protected";
    } else if (mode === "none") {
      badge.className = "badge";
      badge.textContent = "No password (open on LAN)";
    } else if (mode === "config_off") {
      badge.className = "badge";
      badge.textContent = "Disabled in web.toml";
    } else {
      badge.className = "badge custom";
      badge.textContent = "Not configured";
    }
  }
  if (mode === "config_off") {
    host.replaceChildren(
      el("h3", { text: "Studio Access" }),
      el("p", {
        class: "note",
        text: "Password settings are turned off because require_password = false is set in /etc/laser-station/web.toml. Change it there and restart laser-web to manage a password from the browser.",
      }),
    );
    return;
  }
  if (mode === "none" || mode === "unconfigured") {
    const err = el("p", { class: "error", role: "alert" });
    const pwInput = el("input", {
      id: "access-new-password",
      type: "password",
      autocomplete: "new-password",
      minlength: "8",
      required: "",
    });
    const confirmInput = el("input", {
      id: "access-new-confirm",
      type: "password",
      autocomplete: "new-password",
      minlength: "8",
      required: "",
    });
    const submitBtn = el("button", { type: "submit", class: "primary", text: "Turn on password" });
    const form = el(
      "form",
      {
        id: "access-enable-form",
        class: "access-form access-card-form",
        onsubmit: async (event) => {
          event.preventDefault();
          err.textContent = "";
          const pw = pwInput.value;
          if (pw.length < 8) {
            err.textContent = "A password needs at least 8 characters.";
            pwInput.focus();
            return;
          }
          if (pw !== confirmInput.value) {
            err.textContent = "The two passwords do not match.";
            confirmInput.focus();
            return;
          }
          submitBtn.disabled = true;
          try {
            await api("POST", "/api/v1/password", { mode: "password", new_password: pw });
            pwInput.value = "";
            confirmInput.value = "";
            $("logout").hidden = false;
            toast("Studio password turned on.", "ok");
            await loadSetup();
          } catch (error) {
            err.textContent = error.message;
          } finally {
            submitBtn.disabled = false;
          }
        },
      },
      el("label", { for: "access-new-password", text: "New password" }),
      pwInput,
      el("label", { for: "access-new-confirm", text: "Confirm password" }),
      confirmInput,
      err,
      submitBtn,
    );
    host.replaceChildren(
      el("h3", { text: "Studio Access" }),
      el("p", {
        class: "note",
        text: "Anyone on your local network can open the studio and queue red-dot previews. Only the physical foot pedal at the machine can fire the laser. Turn on a password below for events or shared Wi-Fi.",
      }),
      form,
    );
    return;
  }

  const changeErr = el("p", { class: "error", role: "alert" });
  const curChange = el("input", {
    id: "access-cur-password",
    type: "password",
    autocomplete: "current-password",
    required: "",
  });
  const nextPw = el("input", {
    id: "access-change-password",
    type: "password",
    autocomplete: "new-password",
    minlength: "8",
    required: "",
  });
  const nextConfirm = el("input", {
    id: "access-change-confirm",
    type: "password",
    autocomplete: "new-password",
    minlength: "8",
    required: "",
  });
  const changeBtn = el("button", { type: "submit", class: "primary", text: "Update password" });
  const changeForm = el(
    "form",
    {
      id: "access-change-form",
      class: "access-form",
      onsubmit: async (event) => {
        event.preventDefault();
        changeErr.textContent = "";
        if (!curChange.value) {
          changeErr.textContent = "Enter your current password.";
          curChange.focus();
          return;
        }
        if (nextPw.value.length < 8) {
          changeErr.textContent = "A password needs at least 8 characters.";
          nextPw.focus();
          return;
        }
        if (nextPw.value !== nextConfirm.value) {
          changeErr.textContent = "The two new passwords do not match.";
          nextConfirm.focus();
          return;
        }
        changeBtn.disabled = true;
        try {
          await api("POST", "/api/v1/password", {
            mode: "password",
            current_password: curChange.value,
            new_password: nextPw.value,
          });
          curChange.value = "";
          nextPw.value = "";
          nextConfirm.value = "";
          $("logout").hidden = false;
          toast("Studio password updated.", "ok");
          await loadSetup();
        } catch (error) {
          changeErr.textContent = error.message;
        } finally {
          changeBtn.disabled = false;
        }
      },
    },
    el("label", { for: "access-cur-password", text: "Current password" }),
    curChange,
    el("label", { for: "access-change-password", text: "New password" }),
    nextPw,
    el("label", { for: "access-change-confirm", text: "Confirm new password" }),
    nextConfirm,
    changeErr,
    changeBtn,
  );

  const disableErr = el("p", { class: "error", role: "alert" });
  const curDisable = el("input", {
    id: "access-disable-password",
    type: "password",
    autocomplete: "current-password",
    required: "",
  });
  const disableBtn = el("button", { type: "submit", class: "danger", text: "Switch to no password" });
  const disableForm = el(
    "form",
    {
      id: "access-disable-form",
      class: "access-form",
      onsubmit: async (event) => {
        event.preventDefault();
        disableErr.textContent = "";
        if (!curDisable.value) {
          disableErr.textContent = "Enter your current password.";
          curDisable.focus();
          return;
        }
        disableBtn.disabled = true;
        try {
          await api("POST", "/api/v1/password", {
            mode: "none",
            current_password: curDisable.value,
          });
          curDisable.value = "";
          $("logout").hidden = true;
          toast("Studio now runs without a password.", "ok");
          await loadSetup();
        } catch (error) {
          disableErr.textContent = error.message;
        } finally {
          disableBtn.disabled = false;
        }
      },
    },
    el("label", { for: "access-disable-password", text: "Current password" }),
    curDisable,
    disableErr,
    disableBtn,
  );

  host.replaceChildren(
    el("h3", { text: "Studio Access" }),
    el("p", {
      class: "note",
      text: "A password is required to open this studio. Changing or turning off the password signs out other browsers.",
    }),
    el(
      "div",
      { class: "access-panels" },
      el("div", { class: "access-subcard" }, el("h4", { text: "Change password" }), changeForm),
      el(
        "div",
        { class: "access-subcard" },
        el("h4", { text: "Switch to no password" }),
        el("p", {
          class: "access-copy",
          text: "Open the studio to everyone on your trusted home Wi-Fi without logging in. Only the physical foot pedal can fire the laser.",
        }),
        disableForm,
      ),
    ),
  );
}

function table(rows) {
  return el(
    "table",
    { class: "facts" },
    el("tbody", null, ...rows.map(([name, value]) => el("tr", null, el("th", { text: name }), el("td", { text: value })))),
  );
}

function yesNo(value) {
  if (value === true) return "yes";
  if (value === false) return "no";
  return "not known";
}

function setupSections(data) {
  const s = data.station;
  const sections = [];
  if (s.error) sections.push(el("p", { class: "error", text: s.error }));
  sections.push(
    el("h3", { text: "The station" }),
    table([
      ["Name", s.station_id || "not set"],
      ["Mode", s.mode === "simulated" ? "simulated (no laser)" : s.mode],
      ["Commissioned", yesNo(s.commissioned)],
      ["Mark button on the head", s.mark_button],
      ["Replays a list by itself", s.replays_by_itself],
      ["Pedal learnt (doctor pedal-learn)", yesNo(s.pedal_known)],
      ["Red-dot preview mode", s.preview_mode || "two-list"],
      ["Red-dot preview speed", typeof s.preview_speed_mm_s === "number" ? `${fmt(s.preview_speed_mm_s, 0)} mm/s` : "4000 mm/s"],
      ["Red-dot preview shape", s.preview_outline === false ? "bounding box only" : "bounding box + design outline"],
      ["Warm-up time", typeof s.warmup_s === "number" ? `${fmt(s.warmup_s, 1)} s` : "15 s"],
      ["Auto-arm when laser is on", yesNo(Boolean(s.auto_arm))],
      ["Auto-start red preview", yesNo(Boolean(s.auto_preview))],
      ["Lens correction file", s.correction],
      ["Settings read", when(s.read_at)],
    ]),
    el("h3", { text: "The work area" }),
    table([
      ["Face", `${fmt(s.face_mm[0], 2)} × ${fmt(s.face_mm[1], 2)} mm`],
      ["Engrave window", s.engrave_window_mm.map((v) => fmt(v, 2)).join(", ") + " mm (left, top, right, bottom)"],
      ["Face centre in the field", s.jig_centre_mm.map((v) => fmt(v, 2)).join(", ") + " mm"],
      ["Face turned", `${fmt(s.jig_rotation_deg, 2)}°`],
      ["Field window", (s.field.window_mm || []).join(", ") + " mm"],
    ]),
    el("h3", { text: "Materials" }),
  );
  for (const m of s.materials) {
    sections.push(
      el("h4", { text: `${m.display_name} (${m.name}): ${m.calibrated ? "calibrated" : "not calibrated yet"}` }),
    );
    if (m.calibration_note) sections.push(el("p", { class: "muted", text: m.calibration_note }));
    sections.push(
      el(
        "table",
        { class: "passes" },
        el(
          "thead",
          null,
          el("tr", null, ...["Pass", "Kind", "Power %", "Speed mm/s", "kHz", "Spacing mm", "Angle °", "Both ways"].map((t) => el("th", { text: t }))),
        ),
        el(
          "tbody",
          null,
          ...m.passes.map((p) =>
            el(
              "tr",
              null,
              ...[p.name, p.kind, fmt(p.power_pct, 1), fmt(p.speed_mm_s, 1), fmt(p.frequency_khz, 1), fmt(p.line_spacing_mm, 3), fmt(p.angle_deg, 1), yesNo(p.bidirectional)].map((t) => el("td", { text: t })),
            ),
          ),
        ),
      ),
    );
  }
  sections.push(
    el("h3", { text: "Limits every job must keep" }),
    table(Object.entries(s.plan_limits).map(([k, v]) => [k.replaceAll("_", " "), String(v)])),
    el("h3", { text: "This page" }),
    table([
      ["Listens on", `${data.web.listen} port ${data.web.port}`],
      ["Other names it answers to", data.web.allowed_hosts.join(", ") || "none"],
      ["Studio access", accessModeLabel(data.web)],
      ["Jobs waiting for the station to take them", data.inbox_waiting === null ? "not known" : String(data.inbox_waiting)],
      ["Version", data.version],
    ]),
  );
  return sections;
}

// ----------------------------------------------------------------- red preview settings

const rp = {
  speed_mm_s: 4000,
  outline: true,
  tolerance_mm: 0.25,
  station_allows_outline: true,
  station_defaults: { speed_mm_s: 4000, outline: true, tolerance_mm: 0.25 },
  loaded: false,
  dirty: false,
  saving: false,
  applying: false,
  saveTimer: null,
};

const RP_DETAILS = [
  { tol: 0.6, label: "Fast" },
  { tol: 0.25, label: "Balanced" },
  { tol: 0.12, label: "Detailed" },
];

function rpDetailLabel(tol) {
  let best = RP_DETAILS[1];
  let bestDiff = Infinity;
  for (const item of RP_DETAILS) {
    const diff = Math.abs(item.tol - tol);
    if (diff < bestDiff) {
      best = item;
      bestDiff = diff;
    }
  }
  return best.label;
}

function rpIsCustom() {
  const d = rp.station_defaults;
  return (
    Math.abs(rp.speed_mm_s - d.speed_mm_s) > 1 ||
    Boolean(rp.outline) !== Boolean(d.outline) ||
    Math.abs(rp.tolerance_mm - d.tolerance_mm) > 0.01
  );
}

const RP_MIN_SPEED = 500;
const RP_MAX_SPEED = 20000;

function clampRpSpeed(raw) {
  return Math.min(RP_MAX_SPEED, Math.max(RP_MIN_SPEED, Math.round(raw)));
}

function hasActivePreviewJob() {
  return (state.jobs || []).some(
    (job) => !job.finished && job.can_cancel && !job.cancel_asked,
  );
}

function renderRedPreviewUI() {
  const summaryParts = [
    `${Math.round(rp.speed_mm_s)} mm/s`,
    rp.outline ? "Box + outline" : "Box only",
  ];
  if (rp.outline) summaryParts.push(rpDetailLabel(rp.tolerance_mm));
  setText($("rp-summary"), summaryParts.join(" · "));
  $("rp-custom-badge").hidden = !rpIsCustom();
  $("rp-reset").hidden = !rpIsCustom();

  const num = $("rp-speed-num");
  const range = $("rp-speed-range");
  if (document.activeElement !== num) num.value = String(Math.round(rp.speed_mm_s));
  range.value = String(clampRpSpeed(rp.speed_mm_s));

  for (const btn of $("rp-speed-pills").querySelectorAll("button[data-rp-speed]")) {
    const target = Number(btn.dataset.rpSpeed);
    btn.setAttribute("aria-pressed", String(Math.abs(rp.speed_mm_s - target) < 1));
  }

  for (const btn of $("rp-shape").querySelectorAll("button[data-rp-outline]")) {
    const want = btn.dataset.rpOutline === "1";
    btn.setAttribute("aria-pressed", String(Boolean(rp.outline) === want));
    btn.disabled = want && !rp.station_allows_outline;
  }

  $("rp-detail-group").hidden = !rp.outline;
  const activeLabel = rpDetailLabel(rp.tolerance_mm);
  for (const btn of $("rp-detail").querySelectorAll("button[data-rp-tol]")) {
    const tol = Number(btn.dataset.rpTol);
    btn.setAttribute("aria-pressed", String(rpDetailLabel(tol) === activeLabel));
  }

  const live = hasActivePreviewJob();
  const applyBtn = $("rp-apply");
  applyBtn.hidden = !live;
  applyBtn.disabled = rp.applying || rp.saving;
  setText(applyBtn, rp.applying ? "Updating…" : "Apply to live preview");
}

function syncRedPreview(data) {
  if (!data || typeof data !== "object") {
    renderRedPreviewUI();
    return;
  }
  if (data.station_defaults) {
    rp.station_defaults = {
      speed_mm_s: Number(data.station_defaults.speed_mm_s) || 4000,
      outline: Boolean(data.station_defaults.outline),
      tolerance_mm: Number(data.station_defaults.tolerance_mm) || 0.25,
    };
  }
  rp.station_allows_outline = data.station_allows_outline !== false;
  if (!rp.dirty && !rp.saving) {
    rp.speed_mm_s = Number(data.speed_mm_s) || rp.station_defaults.speed_mm_s;
    rp.outline = Boolean(rp.station_allows_outline && data.outline);
    rp.tolerance_mm = Number(data.tolerance_mm) || rp.station_defaults.tolerance_mm;
    rp.loaded = true;
  }
  renderRedPreviewUI();
}

function onRedPreviewEdit() {
  rp.dirty = true;
  renderRedPreviewUI();
  clearTimeout(rp.saveTimer);
  if (hasActivePreviewJob()) {
    // Let the user finish tweaking speed/shape/detail before restarting the live red dot.
    setText($("rp-status"), "Click Apply to update live preview");
  } else {
    setText($("rp-status"), "Saving…");
    rp.saveTimer = setTimeout(saveRedPreviewNow, 250);
  }
}

async function saveRedPreviewNow() {
  clearTimeout(rp.saveTimer);
  rp.saving = true;
  try {
    const saved = await api("POST", "/api/v1/preview-settings", {
      speed_mm_s: rp.speed_mm_s,
      outline: rp.outline,
      tolerance_mm: rp.tolerance_mm,
    });
    rp.dirty = false;
    rp.saving = false;
    syncRedPreview(saved);
    setText($("rp-status"), "Saved");
  } catch (error) {
    rp.saving = false;
    setText($("rp-status"), error.message);
    toast(error.message, "error");
  }
}

async function applyRedPreviewToActive() {
  if (rp.applying || rp.saving) return;
  clearTimeout(rp.saveTimer);
  const raw = Number($("rp-speed-num").value);
  if (Number.isFinite(raw) && raw > 0) rp.speed_mm_s = clampRpSpeed(raw);
  rp.applying = true;
  renderRedPreviewUI();
  setText($("rp-status"), "Updating live preview…");
  try {
    const saved = await api("POST", "/api/v1/preview-settings", {
      speed_mm_s: rp.speed_mm_s,
      outline: rp.outline,
      tolerance_mm: rp.tolerance_mm,
    });
    rp.dirty = false;
    syncRedPreview(saved);
    setText($("rp-status"), "Updating live preview (~5 s)…");
    toast(`Red preview set to ${Math.round(saved.speed_mm_s)} mm/s (~5 s).`, "ok");
    await poll(true);
  } catch (error) {
    setText($("rp-status"), error.message);
    toast(error.message, "error");
  } finally {
    rp.applying = false;
    renderRedPreviewUI();
  }
}

function bindRedPreview() {
  $("rp-toggle").addEventListener("click", () => {
    const body = $("rp-body");
    const open = body.hidden;
    body.hidden = !open;
    $("rp-toggle").setAttribute("aria-expanded", String(open));
  });
  $("rp-speed-range").addEventListener("input", (event) => {
    rp.speed_mm_s = clampRpSpeed(Number(event.target.value));
    onRedPreviewEdit();
  });
  const onSpeedNum = (commit) => {
    const raw = Number($("rp-speed-num").value);
    if (!Number.isFinite(raw) || raw <= 0) {
      if (commit) renderRedPreviewUI();
      return;
    }
    rp.speed_mm_s = clampRpSpeed(raw);
    if (commit) $("rp-speed-num").value = String(rp.speed_mm_s);
    onRedPreviewEdit();
  };
  $("rp-speed-num").addEventListener("input", () => onSpeedNum(false));
  $("rp-speed-num").addEventListener("change", () => onSpeedNum(true));
  $("rp-speed-pills").addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-rp-speed]");
    if (!btn) return;
    rp.speed_mm_s = clampRpSpeed(Number(btn.dataset.rpSpeed));
    onRedPreviewEdit();
  });
  $("rp-shape").addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-rp-outline]");
    if (!btn || btn.disabled) return;
    rp.outline = btn.dataset.rpOutline === "1";
    onRedPreviewEdit();
  });
  $("rp-detail").addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-rp-tol]");
    if (!btn) return;
    rp.tolerance_mm = Number(btn.dataset.rpTol);
    onRedPreviewEdit();
  });
  $("rp-apply").addEventListener("click", applyRedPreviewToActive);
  $("rp-reset").addEventListener("click", async () => {
    clearTimeout(rp.saveTimer);
    rp.saving = true;
    try {
      const saved = await api("POST", "/api/v1/preview-settings", { reset: true });
      rp.dirty = false;
      rp.saving = false;
      syncRedPreview(saved);
      setText($("rp-status"), hasActivePreviewJob() ? "Resetting live preview (~5 s)…" : "Reset to default");
      if (hasActivePreviewJob()) toast("Reset red preview to station default (~5 s).", "ok");
    } catch (error) {
      rp.saving = false;
      toast(error.message, "error");
    }
  });
  renderRedPreviewUI();
}

// ------------------------------------------------------------------------------ start

async function start() {
  bindPages();
  bindRedPreview();
  if (window.LaserControls) {
    window.LaserControls.init({
      api,
      toast,
      askConfirm,
      onPassesChange,
      onSelectMaterial: (name) => {
        $("material").value = name;
        onMaterialChange();
        showTab("main");
      },
      onPresetsChanged: async (selectName) => {
        await poll(true);
        if (selectName && state.materials.some((m) => m.name === selectName)) {
          $("material").value = selectName;
          onMaterialChange();
        }
      },
      paintPart,
      paletteFor: LaserPalette.forMaterial,
    });
  }
  if (window.LaserLenses) {
    window.LaserLenses.init({
      api,
      toast,
      askConfirm,
      onLensChanged: async () => {
        await poll(true);
        if (state.tab === "setup") loadSetup();
      },
      onOpenLensSetup: () => {
        showTab("setup");
        const card = $("lenses-card");
        if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
      },
    });
  }
  if (window.LaserTestGrid) {
    window.LaserTestGrid.init({
      api,
      toast,
      onQueued: () => {
        poll(true);
        showTab("main");
      },
      paletteFor: LaserPalette.forMaterial,
    });
  }
  startDesign();
  let session = { auth_mode: "config_off", needed: false, configured: true, password_set: true, valid: true };
  try {
    session = await api("GET", "/api/v1/session");
  } catch (error) {
    showUnreachable(error.message);
  }
  $("logout").hidden = !(session.needed && session.valid);
  if (session.configured === false) {
    showOnboarding();
  } else if (session.needed && !session.valid) {
    showLogin("");
  } else {
    showPages();
  }
  poll();
}

document.addEventListener("DOMContentLoaded", start);
