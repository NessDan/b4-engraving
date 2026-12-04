# The web page

> Read this first when you work on the web page.

## What it is

This is the web page of an open, generic Raspberry Pi station for the ComMarker B4 fibre laser: phones and laptops on the home network design a mark, check it, queue it and follow it, so nobody needs desktop engraving software or a laptop tied to the laser. It runs as its own service on the Pi (`laser-web`, `python -m laserstation.webd`), beside the station, and it has no laser: it reaches the station only through the spool folder and two files it may read. Only the foot pedal at the machine fires; the page can queue, cancel, tune non-emitting red-preview settings, and read, and never start anything.

## The rules that must never break

**Safety** (the repo's `AGENTS.md`, rules 1–5):
- Only the foot pedal at the machine fires. No route starts, arms, frames or fires, in any mode, the demo included. A test reads every route in `ROUTES` (`server.py`) and fails on the words arm, fire, start, pedal, frame, laser, power and red. It reads only the paths, so keeping the rule is up to you.
- Per-job passes, custom material presets, and web test grids are validated against the station's configurable `[plan_limits]` and calibrated field/engrave window on both preview (`web/child.py`) and station intake (`station.py` + `lmc/verify.py`). Local-only `dark_trial` grids are never accepted through the spool.
- The page writes to the station only through `spool.py`'s own writers: `write_job`, `write_cancel`, `write_preview_settings`, `write_cor_blob`, `write_lens_settings`, and `write_ack` for its own `web-` jobs, only after the event is in its own database (`tracker.py`). It deletes nothing outside its own state file and never opens the station's journal, `/var/lib/laser-station` or the command table.
- Its systemd unit ([`deploy/laser-web.service`](../../../../deploy/laser-web.service)) gives it no devices, hides the station's database, and drops traffic from outside the home network (Tailscale's range is allowed). `test_web_unit.py` keeps the file honest.

**The process boundary:**
- The server imports only the standard library, `laserstation` itself (for `__version__`), `laserstation.errors`, `model`, `spool` and `web.*`. `test_web_isolation.py` checks it twice: by reading every import, and by importing the server side in a fresh process.
- Uploads and designs are converted only in a short-lived child process (`child.py`, run by `runner.py`), one at a time, with a time limit. The child loads `geometry` and `jobs.planner` and nothing of the laser; `test_web_child.py` checks what it loads. Nothing imports `webdemo.py` (tested).

**Generic:**
- The page is for anyone with a B4: generic wording, starters, stamps, and defaults. The canvas is "the work area", sized by the station's settings.
- Store-specific or third-party checkout customisers live in separate repos and integrate over the spool/API; keep this page generic.
- No test checks this. Read your own diff for it.

**The page's rules** (tests in `test_web_server.py`, `test_web_static.py` and `test_web_js.py` enforce all but the last):
- No `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval(` or `Function(` in any script, and no `setAttribute("style", …)`. Build elements with `createElement` and `textContent`; style with classes or `element.style.x`.
- Every URL in a script is `/static/…` or `/api/v1/…`; pictures made in the page use `blob:` URLs. `index.html` has no inline style or script, and the stylesheet fetches only `/static/` and `data:` URLs. The Content-Security-Policy (`PAGE_POLICY` in `server.py`) forbids the rest anyway.
- An upload or a queued job's artwork is shown only through `<img>` or `<image>`, and served under `Content-Security-Policy: sandbox`, so a script inside one never runs.
- `MODE_WORDS` in `app.js` are laserctl's own sentences, copied from `_MODES` in `cli.py`. A test fails when one is missing or worded differently. Copy them; never reword them.
- Static files are served only when the name fits a strict shape and appears, exactly, in the folder's own listing. That keeps Windows' case-insensitive names and device names (`con.js`) from being served.
- No state waits on an animation frame or a dialog's `close` event: a hidden page gets no animation frames, and the close event can come late. No test checks this.

## The map

Server side (this folder, in Python; no third-party package outside `child.py`):

| File | What it is |
|---|---|
| `__init__.py` | The package; it imports nothing |
| `server.py` | The HTTP server and JSON API on `http.server`: `ROUTES`, the checks every request passes, the static files |
| `auth.py` | The password (a salted scrypt hash), sessions in memory, the login throttle, the Host and Origin checks |
| `settings.py` | The page's own `web.toml`; the example is [`station/config/web.example.toml`](../../../config/web.example.toml) |
| `stationfile.py` | `station.toml`, read leniently: materials, the work area, the field, the plan limits, the commissioning record |
| `store.py` | The page's own SQLite database: its jobs and their stages, uploads and checks, saved designs, custom material presets, the designs kept with jobs, the password hash |
| `tracker.py` | Follows the station once a second: the outbox, the spool's status, the inbox, the run folder's status file |
| `runner.py` | Starts the child, one at a time, with a time limit, and reads its answer strictly |
| `child.py` | The child process: inspects an upload, converts it with custom passes and energy warnings, or validates/auto-centers a 2-axis test grid |
| `../webd.py` | The service: `serve` (the default) and `set-password` |
| `../webdemo.py` | The demo: the real station in simulated mode beside the page |

The page (`static/`; plain HTML, CSS and JavaScript, no libraries, no build step):

| File | What it is |
|---|---|
| `index.html` | The 3-tab page (`Engrave`, `Test Grid`, `Presets & Setup`). Loads `font.js`, `stamps.js`, `editor.js`, `pattern.js`, `starters.js`, `laser-controls.js`, `testgrid.js`, `lens-controls.js`, then `app.js`; a test pins that order |
| `app.css` | The look: light and dark tokens, responsive phone-first layout, icons as CSS masks |
| `app.js` | The page shell: 1.5 s polling, station card (including Button B re-arm guidance), job cards with settings summaries, materials, sheets, preview, queue, saved designs, setup tables |
| `laser-controls.js` | `LaserControls`: per-job multi-pass stack editor (fill/outline, power, speed, freq, spacing, angle chips, cross-hatch, bidirectional, repeats), live energy physics & warnings, and Material Presets CRUD dialog |
| `testgrid.js` | `LaserTestGrid`: visual 2-axis test grid builder with 4 quick templates, interactive SVG dose heatmap & cell inspector, auto-centering, verified stroke-font preview, and direct queueing |
| `lens-controls.js` | `LaserLenses`: web-editable F-theta lens & galvo field profiles, `.cor` correction file upload, active-lens header pill, and mandatory 3-step back-to-back safety confirmation wizard |
| `editor.js` | `LaserEditor`: the editor on the work area, and `compose`, which turns a design into the one SVG the server converts |
| `font.js` | `LaserFont`: a TrueType reader that turns text into outlines, and the single-stroke Line letters |
| `stamps.js` | `LaserStamps`: 32 stamps in three groups |
| `pattern.js` | `LaserPattern.fill`: where a stamp pattern's tiles go |
| `starters.js` | `LaserStarters`: four one-tap starting designs |
| `fonts/` | Eleven OFL font families, each with its licence; `fonts.json` (the list), `samples.json` and `line.json` (both generated), `SOURCES.txt` (where each added file came from) |

The five scripts besides `app.js` each set one global and also export it for Node, so the tests can run them.

**Tests** are in [`station/tests/web/`](../../../tests/web/): `test_web_<module>.py` for most modules (the runner is tested in `test_web_child.py`, the demo in `test_web_demo.py`), and `test_web_static.py` (static files), `test_web_isolation.py` (the boundary), `test_web_design.py` and `test_web_designs.py` (the design check, saved designs), `test_web_linefont.py` (`line.json`), `test_web_unit.py` (the systemd unit), `test_web_deploy.py` (what the deploy scripts do for the page) and `test_web_js.py`, which runs the scripts in Node through the small helpers in `tests/web/js/`.

## Run it

The demo runs the real station in simulated mode beside the page. USB is forbidden, everything lives in a temporary folder, the warm-up is 10 s, and gold and black are marked calibrated so jobs can be queued. Nothing real is engraved. Make the environment first, as the repo's [`README.md`](../../../../README.md) says ("Run the tests on the PC").

```bash
cd station
PYTHONPATH=src .venv/Scripts/python.exe -m laserstation.webdemo   # on Linux: .venv/bin/python
```

Then open http://127.0.0.1:8080. The demo's terminal is the machine and its pedal by design: the page never gets a pedal, even in the demo.
- `on` switches the simulated laser on (the waiting job arms), `tap` gives the red outline, `hold` holds the pedal and lifts it (the lift engraves), `render` draws what was engraved to a PNG, and `status` and `quit` do what they say.
- Options: `--port`, `--folder` and `--keep`.
- Without a terminal (an agent's background run, for example), it prints the `laserctl sim` commands that press the pedal instead, and runs until Ctrl-C or TERM.
- The demo listens on 127.0.0.1 without a password, so a phone cannot reach it.
- To see it in the Claude desktop app's browser pane, add a temporary entry for it to `.claude/launch.json` in the folder the app has open, and remove the entry afterwards. The pane gives a hidden page no animation frames.

## Test it

From `station/`. The quick run is 457 tests (2026-11-29); `test_web_js.py` needs Node and skips where it is missing, as on the Pi.

```bash
.venv/Scripts/python.exe -m pytest tests/web -q -p no:cacheprovider -m "not slow"
.venv/Scripts/python.exe -m pytest tests/web -q -p no:cacheprovider -m slow   # the 2 demo tests
.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider \
  tests/interlock/test_interlock_permits.py::test_permit_is_constructed_only_inside_interlock_machine \
  tests/ui/test_ui_rehearsal.py::test_only_laserctl_imports_it_and_only_inside_its_command
.venv/Scripts/ruff.exe check src tests
.venv/Scripts/ruff.exe format --check src tests
for f in src/laserstation/web/static/*.js; do node --check "$f"; done
```

The two tree-scan tests read every source file in the package, so a web change can break them: never call `Permit(` or a `replace(` whose text holds "permit", and never import `laserstation.ui.rehearsal`. Run the whole station suite (about 30 minutes on the old desktop, about an hour on the laptop) only near the end of a piece of work, alone on the PC.

On 2026-11-28 every command above passed on the laptop, on a clean copy of `2a0083e`; the results are under "Where things stand".

**One earlier Windows failure (fixed 2026-11-29):** on 2026-11-28 `test_login_gives_a_session_that_the_api_needs` (`test_web_server.py`) failed once under load on the laptop. `POST /api/v1/logout` (and `cancel`) closed the HTTP/1.0 socket without reading the `{}` request body, so Windows reset the connection with unread bytes; both routes now read `_json_body()`.

## How to change things safely

Change the code and the contract ([`docs/contracts/web.md`](../../../../docs/contracts/web.md)) in the same change. The contract is the authority for routes, limits and gaps.

**A new route:**
1. Add `(method, pattern)` to `ROUTES` in `server.py`. A new `{placeholder}` needs its own strict pattern in `_PATTERN_PARTS`.
2. Add its branch to `Handler._route`. Keep it out of `_PUBLIC`: only the page, its files, health, session, login and logout work without a session.
3. `_handle` runs the checks before your code: the Host (421), `X-Laserweb: 1` and the page's own Origin on every POST (403), and the session when a password is required (503 with none set, else 401). A JSON body is capped at 64 KB unless you pass a limit to `_json_body`.
4. Test it as `DESIGN_ROUTES` in `test_web_designs.py` does (a foreign host, a missing header, a foreign origin and no session are all refused), plus each of its own refusals. Add its row to the contract's route table.

**A new static file:** a file directly in `static/` named in lower-case letters, digits and hyphens with `.html`, `.js`, `.css` or `.json`, or in `static/fonts/` named in letters, digits and hyphens with `.ttf`, `.json` or `.txt`, is served with no other change. Another type or folder needs `STATIC_NAME` or `FONT_NAME`, the matching pattern in `_PATTERN_PARTS`, `STATIC_TYPES` and `test_web_static.py`. A new script also needs its `<script src="/static/….js" defer></script>` in `index.html` and its place in the order that `test_the_page_refers_only_to_its_own_files_and_api` pins. Write it as the others are (one global, exported for Node) and test it through a helper in `tests/web/js/`.

**A new font:**
1. Take a TrueType file (it needs a `glyf` table; `font.js` refuses CFF outlines) from the `ofl/` folder of github.com/google/fonts only, unchanged. Rename it only to fit the name shape (`Cinzel[wght].ttf` became `Cinzel-Regular.ttf`).
2. Put its licence beside it as `OFL-<Family>.txt`, stored with LF.
3. Add a line per file to `fonts/SOURCES.txt`: the family, the file, its `raw.githubusercontent.com/google/fonts/main/ofl/` URL, and the bytes and SHA-256 of the file as stored. Update the total at the end.
4. Add the family to `fonts.json`: `{id, name, file, bold?, category, licence}`, with an id of 1 to 30 lower-case letters or digits, never `line`. Put it next to its category: the picker groups families by category, in the order the categories first appear.
5. Make the picker's previews again, from `station/`: `node tests/web/js/samples.cjs > src/laserstation/web/static/fonts/samples.json`.
6. Run `test_web_js.py` and `test_web_static.py`. Each face must agree with FreeType (Pillow) on A to Z, a to z and 0 to 9, `samples.json` must be fresh, and the added files must stay under 2,500,000 bytes (1,469,229 on 2026-11-28).
7. Add the family to the contract's list, under "The editor".

The Line letters come from `geometry/strokefont.py`. After a change there, write `line.json` again from `station/` with `PYTHONPATH=src .venv/Scripts/python.exe tests/web/test_web_linefont.py`; the test fails while it is stale.

**A new stamp:** add `{id, name, d, evenodd, group}` to `stamps.js`, drawn in a 24 × 24 box with every point from 1 to 23, with path data in `M`, `L`, `C` and `Z` only, and bold enough to read 8 mm tall. Then update the lists and the count of 32 in `test_every_stamp_stays_inside_its_box` (`test_web_js.py`), and the count in the contract. Never rename or remove an id: saved designs and the designs kept with jobs name stamps by id, and the page leaves out a stamp it no longer knows (that is why the target is still `crosshair`).

**A new starter:** add `{id, name, build(face) -> {objects, main}}` to `starters.js`. Size it from the engrave window, use Plex Mono only (the one face loaded at start-up), and make `main` the index of the text to retype ("Your text"). Then update the list of ids and the `range(4)` in the starter tests of `test_web_js.py`.

**The editor's design format.** A design is `{version: 1, objects: [...]}`. Each object has a `type` (`text`, `shape`, `stamp`, `draw` or `import`), its centre `x` and `y` in millimetres on the work area, `rot` in degrees clockwise, and `flipX` and `flipY` only when they are set; the editor gives each an `id`.
- `LaserEditor.compose(design, face, fonts)` in `editor.js` turns a design into one SVG. It is pure and runs in Node. Its output must stay within what `geometry/normalize.py` accepts: no `<text>`, no styles, no opacity. Tests send it through the real converter.
- Every design read from anywhere (this browser's storage, a saved design, a job's design) goes through `LaserEditor.validate` first.
- A new field must leave old designs reading the same (kept only when set, as `flipX` is), be bounded in `validate`, and be drawn alike by `compose`, the work area and the thumbnails.

## Current status

- Full per-job multi-pass laser controls (`laser-controls.js`), editable built-in & custom material presets (`/api/v1/presets*` in `WebStore`), and visual 2-axis Test Grid builder (`testgrid.js`, `/api/v1/testgrid/{check,queue}`).
- Live non-emitting **Red preview** panel (`500–20,000 mm/s`, `Box + outline` vs `Box only`, `Fast / Balanced / Detailed` contour simplification) written to `spool/state/preview.json` via `/api/v1/preview-settings` so active jobs update in place without cancelling or reordering the queue.
- Proven end to end on a Raspberry Pi 4 driving a real ComMarker B4 20 W fiber laser, with full desktop and mobile browser tests.

## Related documents

- [Web contract](../../../../docs/contracts/web.md): what the page reads, writes and promises, every route, the limits, and known gaps.
- [Deploy guide](../../../../deploy/README.md): installing and hardening `laser-web` on a Raspberry Pi.
- [Commissioning guide](../../../../docs/commissioning.md): hardware bring-up and calibration before switching to hardware mode.
