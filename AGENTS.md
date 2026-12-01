# AGENTS.md — b4-engraving

`b4-engraving` is an open-source Raspberry Pi engraving station and local-network web frontend for the ComMarker B4 fiber laser (BJJCZ LMC1 USB controller). It is completely generic for any B4 owner—no store-specific or cloud backend code lives here.

## Stack and layout

- Python 3.13 (`station/`), vanilla JS/HTML/CSS web UI (`station/src/laserstation/web/static/`: `app.js`, `editor.js`, `laser-controls.js`, `testgrid.js`, `font.js`, `stamps.js`, `pattern.js`, `starters.js`), systemd/udev deploy scripts (`deploy/`), hardware docs and contracts (`docs/`).
- Runtime dependencies on the Pi: stdlib + `numpy`, `shapely`, `PIL`, `pyusb`, `gpiozero`, and `svgelements` 1.9.6 (inside `geometry/normalize.py` only).
- Two sandboxed services on the Pi:
  - `laser-station` (`stationd`): owns USB, GPIO, Mini PiTFT screen + Button B local re-arm (`request_button_arm`), auto-arm (`gate.auto_arm`), endless box+outline red preview (`gate.auto_preview`, `controller.preview_outline`), live non-emitting red-preview overrides (`spool/state/preview.json`), and job journal (`station.db`, schema v3 with `passes_json` and `preview_json`); **no network**.
  - `laser-web` (`webd`): serves the 3-tab local-network web UI on port 80 (`Engrave`, `Test Grid`, `Presets & Setup`), stores custom presets/designs/red-preview preferences in `web.db`, converts artwork & test grids in `web/child.py`, and writes to the station only through `spool.py` (`write_job`, `write_cancel`, `write_ack`, `write_preview_settings`); **no USB or GPIO**.

## Laser safety rules (keep intact)

1. **Only a person at the machine working the physical foot pedal may make the laser emit.** Never add a way to arm, fire, or emit from the web UI, network, file, or timer.
2. **Never run anything against real laser hardware unless the owner is at the machine and explicitly says go for that step** (including `laserctl doctor` and deploys that restart `laser-station`).
3. **Tests never touch real USB.** `station/tests/conftest.py` enforces `LASERSTATION_FORBID_USB=1`. Use `SimLmc` or a fake transport.
4. **`SafeLink` is the only path to `transport.write`, and `lmc/verify.py` stays independent of the compiler/dialect.**
5. **Respect calibrated lens bounds.** Never command galvo coordinates outside the lens's configured field window.
6. **Sensible defaults, not handcuffs.** Unlike the old untrusted-buyer model, the B4 owner should have full web-UI control over power, speed, frequency, line spacing, hatch angle, fill/outline, multi-pass, presets, and test grids—protected by configurable defaults and high-energy warnings rather than un-raisable hard ceilings.

## Commands

From `station/` (Windows laptop uses `.venv\Scripts\python.exe`; Pi uses `/usr/bin/python3`):

- Targeted tests: `.venv\Scripts\python.exe -m pytest tests/<folder>`
- Lint & format: `.venv\Scripts\python.exe -m ruff check src tests` and `ruff format --check src tests`
- JS syntax check: `Get-ChildItem src\laserstation\web\static\*.js | ForEach-Object { node --check $_.FullName }`
- Local web demo (simulated laser): `.venv\Scripts\python.exe -m laserstation.webdemo`

## Conventions

- Keep text files LF-only (`.gitattributes`), cross-platform (Windows + Linux arm64), and free of secrets (`*.cor`, `markcfg7`, passwords, tokens).
- Web UI security rules: no `innerHTML`, `eval`, or inline `<script>`/`<style>`; only `/static/` and `/api/v1/` URLs.
- Keep `laserstation.spool` and `laserstation.web` free of imports from `lmc`, `interlock`, `ui`, and direct journal access.
- Use handle `NessDan` for public credit.

## Status

For work that runs past one sitting, keep `NOW.md` current so another session or another AI (Claude, Codex, Antigravity) can pick up at any moment. Rewrite it rather than appending to it: when a piece of work finishes, before a long run, and when usage is running low. Keep it to about 20 lines: the goal, the branch, what's done, what's next and open questions. In private repos, commit it with the work it describes; in public repos, exclude it locally via `.git/info/exclude` so scratchpad notes stay out of public history. Skip it for tasks that finish in one sitting.
