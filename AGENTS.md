# AGENTS.md — b4-engraving

Open-source Raspberry Pi engraving station and local-network web studio for the ComMarker B4 fiber laser (BJJCZ LMC1 USB controller). Generic for any B4 owner—no store-specific or cloud code lives here.

## Architecture

- Python 3.13 (`station/`), vanilla JS/HTML/CSS (`station/src/laserstation/web/static/`), Pi systemd/udev deploy scripts (`deploy/`).
- Two isolated services on the Pi:
  - `laser-station` (`stationd`): owns USB (`pyusb`), GPIO (`gpiozero`), Mini PiTFT screen, red-laser framing preview, and job journal (`station.db`); **no network**.
  - `laser-web` (`webd`): serves the local web UI on port 80, converts artwork/grids in `web/child.py` (`svgelements` lives only in `geometry/normalize.py`), stores presets/designs in `web.db`, and talks to `stationd` only via `spool.py`; **no USB or GPIO** (keep `spool` and `web` free of `lmc`, `interlock`, and `ui` imports).
- `deploy\deploy.ps1 -Pi <user>@laser-pi.local` ships the latest commit; `deploy/install.sh` automatically refuses to restart services if a job is currently armed, previewing, or marking.

## Laser safety invariants

1. **Physical foot pedal only:** Only a person at the machine working the physical foot pedal may make the laser emit. Never add a way to arm, fire, or emit from the web UI, network, file, or timer.
2. **Verified, bounded USB packets:** `SafeLink` is the only path to `transport.write`, `lmc/verify.py` stays independent of the compiler, and galvo coordinates stay clamped to the active lens's calibrated field bounds.
3. **No real USB in tests:** `station/tests/conftest.py` enforces `LASERSTATION_FORBID_USB=1`; always test against `SimLmc` or a fake transport.

## Commands & gotchas

From `station/` (Windows `.venv\Scripts\python.exe`; Pi `/usr/bin/python3`):
- Tests: `.venv\Scripts\python.exe -m pytest tests/<folder>`
- Lint & format: `.venv\Scripts\python.exe -m ruff check src tests` and `ruff format --check src tests`
- JS check: `Get-ChildItem src\laserstation\web\static\*.js | ForEach-Object { node --check $_.FullName }`
- Simulated web demo: `.venv\Scripts\python.exe -m laserstation.webdemo`
- Repo hygiene: LF-only (`.gitattributes`); never commit machine-specific `*.cor` / `markcfg7` calibration binaries or secrets.
- Offline/CSP web rules: `webd` serves `Content-Security-Policy: default-src 'self'` (no external URLs, no inline `<script>`/`<style>`, and `tests/web/test_web_server.py` checks static JS/CSS against `innerHTML`/`eval`).
