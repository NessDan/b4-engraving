# B4 Engraving

**Self-hosted Raspberry Pi engraving station and browser studio for the ComMarker B4 (BJJCZ LMC1) fiber laser.**

[![Python 3.13](https://img.shields.io/badge/python-3.13-3776ab.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-2ea44f.svg)](LICENSE)
[![Platform: Raspberry Pi 4](https://img.shields.io/badge/platform-Raspberry%20Pi%204%20(arm64)-c51a4a.svg)](deploy/README.md)
[![Controller: BJJCZ LMC1](https://img.shields.io/badge/controller-ComMarker%20B4%20%2F%20BJJCZ%20LMC1-f29424.svg)](docs/commissioning.md)

Design artwork from any phone or laptop on your local network, preview the exact hatched burn pass in your browser, tune live red-light alignment on the fly, and fire safely from the physical foot pedal at the machine — with **no Windows PC and no EZCAD2 required** after initial commissioning.

<p align="center">
  <img src="docs/images/studio-editor.gif" alt="Interactive design workflow in the browser studio: typing and curving Cinzel text, framing with an outline circle, adding a mountain stamp, sketching freehand, inspecting layers, switching to Gold anodized, and previewing exact laser paths" width="480" />
</p>

> [!CAUTION]
> **Class 4 Laser Safety & Liability Notice**
>
> The ComMarker B4 is an open Class 4 pulsed fiber laser emitting invisible **1064 nm** infrared radiation. Direct beams and specular reflections cause permanent eye damage and fire hazards.
>
> - Always wear certified **1064 nm laser safety goggles (OD 6+ recommended)** before powering on the laser — including during red-light framing.
> - Run adequate **fume extraction** for every mark and keep the beam path clear of hands, tools, and reflective surfaces.
> - This software enforces strict defense-in-depth interlocks (only the physical foot pedal at the machine can fire, using a two-second hold-and-release gesture), **but software is never a substitute for physical laser safety practices, an enclosure, and an accessible emergency stop**.
> - Provided under the [MIT License](LICENSE) **as-is, with no warranty**. You are solely responsible for safe commissioning and operation on your own hardware.

---

## Visual Tour

### Browser Studio & Machine Guide

Design directly in the browser on your phone, tablet, or desktop — add straight or curved text, geometric shapes, stamps and fill patterns, freehand sketches, or colour-filtered SVG imports — then verify the exact burn paths and queue straight to the Raspberry Pi.

![Engrave workspace with B4 STATION artwork, 4-step machine checklist, and queued job](docs/images/engrave-workspace.png)

- **Built-in vector studio:** 11 bundled OFL font families plus single-stroke lettering, live text-on-arc curving, 8 filled or stroked geometric shapes with exact-mm sizing and snapping, 32 stamps plus area pattern fills, freehand pen sketching, colour-filtered SVG imports, and a reorderable layer stack with undo/redo.
- **Exact burn preview:** Before queuing, the station's geometry engine converts, hatches, and verifies the exact vector paths the laser will run, then animates the simulated burn pass (and tracks live progress while engraving).
- **Zero-fire web UI:** The browser can design, preview, queue, cancel, and follow jobs, **never** arm or fire the laser.
- **Shared design library:** Save and reopen multi-layer designs stored directly on the Pi across all devices on your LAN.

<p align="center">
  <img src="docs/images/burn-preview.gif" alt="Animated simulated burn preview sweeping across Black anodized aluminium" width="420" />
</p>

### Multi-Pass Laser Physics & Live Red Preview Tuning

<p align="center">
  <img src="docs/images/laser-controls.png" alt="Multi-pass laser settings with live energy physics and live Red preview controls" width="540" />
</p>

- **Multi-pass hatching:** Stack fill and outline passes with per-pass power (`%`), speed (`mm/s`), frequency (`kHz`), line spacing (`mm`), hatch angle, cross-hatch (`+90°`), and bidirectional scanning.
- **Live physics & hard limits:** Real-time readouts for pulse energy (`mJ`), line energy (`J/mm`), and areal dose (`J/mm²`), checked against safety caps before anything reaches the controller.
- **Instant live red-light preview:** Adjust red-light speed (`500–20,000 mm/s`), switch between **Box + outline** (bounding box + actual artwork contour) and **Box only**, or pick contour fidelity (**Fast / Balanced / Detailed**) and apply live to an active preview without re-queuing.
- **Hands-free framing (`auto_arm` + `auto_preview`):** Optionally auto-arm and launch the red outline as soon as a job is queued, reserving the foot pedal strictly for firing and stopping.

### Built-In Parameter Test Grids

Dial in new anodized colours, bare metals, or lenses in minutes without manually editing SVGs.

![Interactive Test Grid generator showing a 5x4 anodized aluminium sweep](docs/images/test-grid.png)

- One-click starter templates (**Anodized Aluminum**, **Stainless Steel**, **Brass Deep Mark**, **Frequency Sweep**) plus custom row/column sweeps over power, speed, frequency, or line spacing.
- Every cell's areal dose is computed and checked against station limits before queuing, and etched grid IDs and axis labels keep results readable right on the scrap part.
- CLI companion (`laserctl testgrid`) also supports compact grids and opt-in high-energy dark-mark trials (`--dark-trial`).

### Editable Material Presets & Station Setup

![Material presets manager and read-only station hardware configuration](docs/images/presets-setup.png)

- Built-in presets load from `station.toml` and can be customized, duplicated, marked **Verified** after test-grid calibration, or reset back to defaults with one click.
- Custom presets persist on the Pi across all LAN devices; hardware and safety limits stay read-only in `/etc/laser-station/station.toml` (edited only over SSH).
- **Optional passwordless mode & network status:** Choose passwordless access for a trusted home Wi-Fi or protect the studio with a password for shared networks and events — configurable during first-boot or captive-portal onboarding and anytime in **Presets & Setup → Studio Access & Network**. Either way, only the physical foot pedal at the machine can ever fire the laser.

### On-Machine Display & Two-Stage Foot-Pedal Interlock

The optional **Adafruit Mini PiTFT 1.14"** (or headless PNG/status screen) gives high-contrast status readable through laser goggles at every phase of the foot-pedal interlock:

![Four authentic Mini PiTFT states: Queued, Auto-Preview & Warm-Up, 2-Second Hold, and Firing](docs/images/pitft-states.png)

1. **Job Queued (`LOAD`):** Confirms the material and design name while the laser is idle.
2. **Auto-Preview & Warm-Up:** Traces the red outline while counting down source warm-up (`warmup_s`); holding the pedal early cannot fire.
3. **Hold 2 s, Then Lift:** Holding the pedal counts down `2 -> 1` and transitions to `LIFT`. **Emission starts only on a clean release inside the release window** — so a failed switch that shorts closed never fires.
4. **Engraving:** Displays live percentage and time remaining. **Any single pedal tap aborts immediately.**

Pressing **Button A** cycles auxiliary pages (`job`, `how`, `wifi`, `about`) while idle, and live pedal or firing states always take over automatically. The **`wifi`** page shows a scannable Wi-Fi setup QR code automatically when idle and offline in hotspot mode, and displays `http://laser-pi.local`, the Pi's LAN IP, and a scannable studio URL QR code once connected.

---

## Defense-in-Depth Safety Architecture

The station separates untrusted web/SVG handling from USB laser control across separate Linux users, systemd sandboxes, and an independent byte verifier:

| Layer | Process / Module | Privilege & Safety Invariant |
|---|---|---|
| **Web UI (`laser-web`)** | `laserstation.web` (`laserweb` user) | LAN HTTP server with optional password or passwordless access and isolated child SVG converter. **Zero USB access, zero laser imports.** Cannot start, arm, or fire. |
| **Wi-Fi Setup (`laser-netsetup`)** | `laserstation.netsetup` | Auto-hotspot captive portal (`B4-Laser-Setup`) for zero-SSH Wi-Fi and one-step first-boot Studio Access onboarding when offline. **Zero USB or station DB access**; never overwrites existing Studio Access settings. |
| **Spool Boundary** | `laserstation.spool` | Atomic file queue on disk between `laser-web` and `laser-station`. Jobs carry geometry and validated parameters, checked independently on the station side. |
| **Station Daemon (`laser-station`)** | `laserstation.stationd` (`laser` user) | **Zero network access** (`IPAddressDeny=any`). Owns USB, the foot-pedal interlock state machine, Mini PiTFT display, and a sandboxed geometry/compile worker subprocess. |
| **Pedal Interlock** | `laserstation.interlock` | Single-use `Permit` tokens minted only inside the state machine after warm-up, red-preview freshness, clean 2-second hold, and clean release (with screen-confirmed `LIFT`). |
| **SafeLink + Independent Byte Verifier** | `laserstation.lmc.link` & `lmc/verify.py` | `SafeLink` is the **only** code allowed to write USB packets. `verify.py` independently decodes every compiled 12-byte LMC command from scratch (no shared compiler imports) before transmission, checking opcodes, power/frequency bounds, field limits, and self-terminating **~1-second chunks**. |

For complete protocol, interlock, and module specifications, see [`docs/contracts/`](docs/contracts/).

---

## Try It in 30 Seconds (No Hardware Needed)

Run the real station daemon (in USB-forbidden simulated mode) alongside the web studio on **Windows, macOS, or Linux**:

```bash
git clone https://github.com/NessDan/b4-engraving.git
cd b4-engraving/station

# Create a Python 3.13 virtual environment and install runtime dependencies
python3.13 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e .

# Launch the simulated station + web UI on http://127.0.0.1:8080
python -m laserstation.webdemo --port 8080
```

Open **`http://127.0.0.1:8080`** in your browser — design, run the burn preview, queue a job, then type `on`, `tap`, `hold`, and `render` in the terminal to act as the physical power switch and foot pedal. The simulated Mini PiTFT screen is written live to `<demo-folder>/run/screen.png`.

---

## Supported Hardware & Raspberry Pi Deployment

| Component | Tested / Supported Hardware |
|---|---|
| **Laser** | ComMarker B4 20W pulsed fiber laser (1064 nm, 110 mm lens; adaptable via `station.toml`) |
| **Controller** | BJJCZ LMC1 / USBLMCV4 (`VID:PID 9588:9899`, EZCAD2-compatible USB protocol & `.cor` lens correction tables) |
| **Host SBC** | Raspberry Pi 4 Model B running Raspberry Pi OS (Debian 13 Trixie, arm64) |
| **Display (Optional)** | Adafruit Mini PiTFT 1.14" (ST7789 SPI, 240×135, 2 GPIO buttons) — see [`docs/contracts/ui.md`](docs/contracts/ui.md) |
| **Interlock Input** | Standard ComMarker B4 foot pedal connected to the controller's pedal input bit |

### Raspberry Pi Setup (Step-by-Step from a Blank microSD Card)

Follow these steps to set up a fresh Raspberry Pi 4 from a blank microSD card — including how to enable the Mini PiTFT screen and test the zero-SSH Wi-Fi setup hotspot (or prep an SD card to gift someone else).

#### Step 1 · Flash Raspberry Pi OS Lite (64-bit)

1. Open **Raspberry Pi Imager** and choose:
   - **Raspberry Pi Device:** `Raspberry Pi 4`
   - **Operating System:** **Raspberry Pi OS (other) → Raspberry Pi OS Lite (64-bit)** *(Debian 13 Trixie)*
   - **Storage:** your microSD card
2. Click **Next → Edit Settings** (OS Customisation):
   - **General:**
     - **Hostname:** `laser-pi` *(makes the Pi reachable at `http://laser-pi.local`)*
     - **Username & password:** `pi` (or your preferred username, e.g. `nessdan`)
     - **Configure wireless LAN:**
       - *Bootstrapping over an Ethernet cable (easiest way to test the Wi-Fi hotspot right after):* leave **Configure wireless LAN unchecked**.
       - *Bootstrapping over Wi-Fi:* enter your home Wi-Fi SSID, password, and Wireless LAN country (e.g. `US`).
   - **Services:**
     - Tick **Enable SSH** and select **Allow public-key authentication only**, pasting your PC's SSH public key (`~/.ssh/id_ed25519.pub` or `~/.ssh/id_rsa.pub`). `deploy\deploy.ps1` uses non-interactive SSH key authentication.
3. Flash the microSD card, insert it into the Pi, power the Pi on, and wait **60–90 seconds** for first boot to finish.

#### Step 2 · Bootstrap & Install `b4-engraving`

From your Windows PC in this repository:

```powershell
# If you used username 'pi' in Imager:
deploy\deploy.ps1 -Bootstrap

# Or if you chose another username (e.g. nessdan):
deploy\deploy.ps1 -Pi nessdan@laser-pi.local -Bootstrap
```

This installs all required Debian packages (including `dnsmasq-base` for the Wi-Fi hotspot) and hash-pinned `svgelements`, enables SPI, creates the isolated `laser` and `laserweb` users, installs the USB udev rule, and starts `laser-station` (safely in **simulated mode**), `laser-web`, and `laser-netsetup`.

<details>
<summary>Alternative: Install from macOS / Linux or directly on the Pi</summary>

SSH into the Pi and run:

```sh
git clone https://github.com/NessDan/b4-engraving.git /tmp/b4-engraving
cd /tmp/b4-engraving
git show -s --format=%cd-%h --date=format:%Y%m%d-%H%M%S HEAD > VERSION
sudo sh deploy/bootstrap.sh
sudo sh deploy/install.sh
sudo sh /opt/laser-station/current/deploy/check-sandbox.sh
```

</details>

Optional sandbox self-check over SSH (every probe should print `ok`):

```powershell
ssh <your-user>@laser-pi.local "sudo sh /opt/laser-station/current/deploy/check-sandbox.sh"
```

#### Step 3 (Optional) · Enable the Adafruit Mini PiTFT 1.14" Screen & Buttons

Fresh installs start headless (`display.kind = "png"`, `buttons.kind = "none"`). If your Pi has the **Adafruit Mini PiTFT 1.14"** plugged onto its GPIO header, enable it and reboot so `/dev/spidev0.0` is active:

```powershell
ssh <your-user>@laser-pi.local "sudo sed -i -e '/^\[display\]/,/^\[/ s/^kind = \"png\"/kind = \"st7789\"/' -e '/^\[buttons\]/,/^\[/ s/^kind = \"none\"/kind = \"two\"/' /etc/laser-station/station.toml && sudo reboot"
```

#### Step 4 · Open the Studio or Test the Zero-SSH Wi-Fi Captive Portal

- **Option A — Already on your home Wi-Fi / Ethernet:**
  Open **`http://laser-pi.local`** from any phone or laptop on your network. On first visit, pick **No password (trusted home Wi-Fi)** or **Set a studio password** (great for events/shared networks), and explore the studio safely in **simulated mode**. You can switch or change Studio Access anytime under **Presets & Setup → Studio Access & Network**.
- **Option B — Test the `B4-Laser-Setup` Captive Portal & QR Code (or Prep an SD Card to Gift Someone):**
  - *If you bootstrapped over Ethernet:* simply **unplug the Ethernet cable** (and optionally reboot so you see the ~20 s boot flow instead of waiting the 45 s disconnect grace period).
  - *If you bootstrapped over Wi-Fi:* run one command to wipe all saved Wi-Fi profiles (including Raspberry Pi Imager's `cloud-init`/`netplan` seed) and reset first-boot Studio Access, then reboot into clean out-of-the-box mode:
    ```powershell
    ssh <your-user>@laser-pi.local "sudo env PYTHONPATH=/opt/laser-station/current/src python3 -m laserstation.netsetup forget-wifi --reset-studio-access && sudo reboot"
    ```
  - **What happens ~20 seconds after boot:**
    1. With no known network reachable, `laser-netsetup` opens the **`B4-Laser-Setup`** Wi-Fi hotspot (`10.42.0.1`).
    2. If the Mini PiTFT is enabled, it automatically displays a **scannable Wi-Fi QR code** (`WIFI SETUP · B4-LASER-SETUP`).
    3. Scan the QR code with your phone camera (or join **`B4-Laser-Setup`** in Wi-Fi settings). A captive-portal sheet pops up automatically (or browse to `http://10.42.0.1`).
    4. Select your Wi-Fi network, enter its password, choose **No password** or **Protect with a password** for Studio Access, and tap **Connect**.
    5. The hotspot closes, the Pi connects to your Wi-Fi, the Mini PiTFT updates its **`wifi`** page (press **Button A** to view `LASER-PI.LOCAL`, LAN IP, and a scannable studio URL QR code), and **`http://laser-pi.local`** opens straight into B4 Engraving.

#### Step 5 · Commission Before Driving Real Laser Hardware

Every fresh install runs in **`mode = "simulated"`** and never touches real USB laser hardware until commissioned. When you're ready to connect a physical ComMarker B4, follow [`docs/commissioning.md`](docs/commissioning.md) **in order** — or, if you are moving an already-commissioned laser onto a fresh SD card, copy over its `/etc/laser-station/station.toml` and `/etc/laser-station/ezcad/` `.cor` calibration files and restart `laser-station` and `laser-web`.

For full service details, installed paths, and later updates (`deploy\deploy.ps1`), see [`deploy/README.md`](deploy/README.md).

---

## Repository Layout

```text
b4-engraving/
├── station/
│   ├── src/laserstation/
│   │   ├── lmc/            # BJJCZ LMC1 USB transport, compiler, independent verifier, SafeLink, SimLmc
│   │   ├── interlock/      # Debounced foot-pedal monitor, hold-then-release gate, Permit tokens
│   │   ├── geometry/       # Engraving Profile v1 SVG parser, hatcher, red-outline contour builder
│   │   ├── jobs/           # Planner, test-grid generator, SQLite job store
│   │   ├── netsetup/       # Auto-hotspot Wi-Fi captive portal daemon, nmcli backend, offline portal UI
│   │   ├── ui/             # Mini PiTFT ST7789 driver, pure-Python QR & Wi-Fi screen, status screens, buttons
│   │   ├── web/            # Self-hosted LAN web server, child SVG converter, zero-build JS/CSS editor
│   │   ├── station.py      # Station coordinator, laser loop, live preview overrides
│   │   ├── cli.py          # laserctl operator & doctor CLI
│   │   └── webdemo.py      # Single-command simulated station + web studio demo
│   ├── config/             # station.example.toml, web.example.toml, and netsetup.example.toml
│   └── tests/              # Comprehensive unit, oracle, safety-property, and web UI test suite
├── deploy/                 # Pi bootstrap, atomic release installer, systemd units, sandbox checker
└── docs/
    ├── commissioning.md    # Step-by-step hardware bring-up and calibration checklist
    ├── engraving-profile.md# Strict SVG Engraving Profile v1 specification
    ├── contracts/          # Interface & safety contracts (LMC, interlock, jobs, station, UI, web)
    ├── research/           # Reverse-engineering & laser safety reference reports
    └── images/             # README screenshots and burn-preview animation
```

---

## Running Tests & Linters

All tests run completely offline without USB hardware (`LASERSTATION_FORBID_USB=1` is enforced automatically by `station/tests/conftest.py`):

```bash
cd station
pip install -e . pytest ruff

# Lint & formatting
ruff check src tests
ruff format --check src tests

# Targeted fast tests (web, interlock, config, preview)
pytest tests/web tests/interlock tests/station/test_station_config.py tests/lmc/test_lmc_preview_outline.py

# Full suite (includes exhaustive safety-property and EZCAD2 oracle checks)
pytest
```

Frontend JS files in `station/src/laserstation/web/static/` and `station/src/laserstation/netsetup/static/` have zero build step and can be syntax-checked directly with `node --check`.

---

## License

Released under the [MIT License](LICENSE) — Copyright (c) 2026 **NessDan**.
