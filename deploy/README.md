# Deploying `b4-engraving` on a Raspberry Pi

Everything in this folder targets a Raspberry Pi 4 running Raspberry Pi OS Lite (Debian 13). No secrets belong in this folder.

## Pre-built OS image (recommended)

Tagged `v*` releases automatically run `.github/workflows/build-pi-image.yml` (`deploy/build-image.sh` on GitHub's native `ubuntu-24.04-arm` runner) to customize official Raspberry Pi OS Lite (64-bit, Debian 13 Trixie) with `bootstrap.sh`, `install.sh`, Mini PiTFT support (`st7789` + `two` buttons + `dtparam=spi=on`), hostname `laser-pi`, and the `B4-Laser-Setup` wireless onboarding hotspot, then publish `b4-engraving-os-<version>-arm64.img.xz` (+ `.sha256` + `b4-engraving-imager.json`) to GitHub Releases.

To build an image locally on an ARM64 Linux host:

```sh
sudo VERSION=local OUT_DIR=dist bash deploy/build-image.sh
```

## Fresh Raspberry Pi setup (from source)

1. **Flash and boot Raspberry Pi OS Lite** (64-bit) with SSH enabled and Wi-Fi configured.
2. **Bootstrap and deploy from your PC:**

   ```powershell
   deploy\deploy.ps1 -Bootstrap
   ```

   This packs the latest commit, installs required Debian packages (including `dnsmasq-base` for the Wi-Fi setup hotspot) and pinned `svgelements` (`requirements-pi.txt`), creates the `laser` and `laserweb` system users, installs the USB udev rule and all three systemd services, puts the release in `/opt/laser-station`, and starts:
   - `laser-station` in **simulated mode** (no real laser is touched until you commission it)
   - `laser-web` on port 80 for your home network
   - `laser-netsetup` to monitor LAN/Wi-Fi and open the setup hotspot automatically if the Pi has no network
3. **Verify the sandboxes on the Pi:**

   ```sh
   sudo sh /opt/laser-station/current/deploy/check-sandbox.sh
   ```

   Every probe should print `ok`.
4. **Choose Studio Access** on first visit (or over SSH):

   Open `http://laser-pi.local` (or the Pi's LAN IP) from any phone or laptop on your home network and choose either passwordless access for a trusted home Wi-Fi or a studio password. You can also set or clear the password over SSH (only its scrypt hash is stored):

   ```sh
   sudo -u laserweb env PYTHONPATH=/opt/laser-station/current/src \
     python3 -m laserstation.webd --config /etc/laser-station/web.toml set-password
   ```

   To switch to passwordless mode over SSH:

   ```sh
   sudo -u laserweb env PYTHONPATH=/opt/laser-station/current/src \
     python3 -m laserstation.webd --config /etc/laser-station/web.toml clear-password
   ```
5. **Commission the real laser:** Work through `docs/commissioning.md` step by step while standing at the machine before switching `/etc/laser-station/station.toml` from `simulated` to `hardware`.

## Wi-Fi Auto-Hotspot & Captive Portal (`laser-netsetup`)

If the Pi boots without Ethernet or a reachable Wi-Fi network (for example, moving the laser to a new shop, event, or router), `laser-netsetup` waits `boot_grace_s` (default 20 s; or `disconnect_grace_s`, default 45 s, after a mid-session Wi-Fi drop) and then:

1. Temporarily stops `laser-web` to free port 80 and brings up the `B4-Laser-Setup` Wi-Fi hotspot (`10.42.0.1`) via NetworkManager (`dnsmasq-base`).
2. Writes `/run/laser-netsetup/status.json` so the Mini PiTFT automatically shows a scannable Wi-Fi QR code while the laser is idle.
3. Serves an offline captive portal at `http://10.42.0.1/` where you can pick a Wi-Fi network, enter its password, and (on first boot only) choose Studio Access. Existing Studio Access settings can never be overwritten from the hotspot.
4. Tears down the hotspot, connects to the chosen Wi-Fi, updates `/run/laser-netsetup/status.json` with the LAN IP, and starts `laser-web`. Plugging in Ethernet exits the hotspot automatically.

Customize hotspot SSID, optional WPA2 hotspot password, regulatory country code, or grace timers in `/etc/laser-station/netsetup.toml` (template: `station/config/netsetup.example.toml`), then restart `laser-netsetup`:

```sh
sudo systemctl restart laser-netsetup
```

To disable the auto-hotspot completely on an Ethernet-only Pi, mask or disable the unit (`sudo systemctl disable --now laser-netsetup.service`); future runs of `bootstrap.sh` preserve disabled and masked units.

To wipe all saved Wi-Fi profiles (including Raspberry Pi Imager's `cloud-init`/`netplan` seed) and test the first-boot hotspot flow — or prep a configured SD card to hand to someone else — run:

```sh
sudo env PYTHONPATH=/opt/laser-station/current/src \
  python3 -m laserstation.netsetup forget-wifi --reset-studio-access && sudo reboot
```

*(Omit `--reset-studio-access` to keep the existing Studio Access choice while only forgetting saved Wi-Fi networks.)*

## Later updates

Commit your changes and run `deploy\deploy.ps1`. It refuses to install while a job is armed or engraving, and refuses a release that cannot parse `/etc/laser-station/station.toml`.

When a release adds a new required key to `station.toml`, stage the updated file at `/etc/laser-station/station.toml.next` before deploying; `install.sh` validates both together and swaps them atomically.

After changing `station.toml` directly, validate it with `load_station_config` and restart both services so the web UI picks up a fresh credential copy:

```sh
sudo systemctl restart laser-station laser-web
```

## Installed paths

| Path | Purpose | Access |
|---|---|---|
| `/opt/laser-station/current/` | Active release code, example configs, deploy scripts | `root` writes, all read |
| `/etc/laser-station/station.toml` | Station configuration | `root` writes, `laser` reads (`0640`) |
| `/etc/laser-station/web.toml` | Web UI listen address, port, auth setting | `root` writes, `laserweb` reads (`0640`) |
| `/etc/laser-station/netsetup.toml` | Wi-Fi auto-hotspot & captive portal configuration | `root` writes, all read (`0644`) |
| `/var/lib/laser-station/` | Station job journal (`station.db`) | `laser` only |
| `/var/lib/laser-web/` | Web UI designs, uploads, password hash | `laserweb` only |
| `/var/spool/laser-station/` | Spool folders between `laser-web` and `laser-station` | Group `laserspool` writes inside subfolders |
| `/run/laser-station/status.json` | Live station status snapshot | `laser` writes, all read |
| `/run/laser-netsetup/status.json` | Live Wi-Fi / hotspot status snapshot for screen & web UI | `root` writes, all read (`0644`) |
| `/usr/local/bin/laserctl` | Operator CLI (runs as `laser`) | `sudo` |

## The three services

| | `laser-station` | `laser-web` | `laser-netsetup` |
|---|---|---|---|
| Runs as | `laser` | `laserweb` | `root` |
| Network | None (no IP sockets) | Home LAN + Tailscale only, port 80 | NetworkManager + setup captive portal on port 80 when offline |
| Hardware | USB (BJJCZ LMC1), GPIO (buttons/LEDs), SPI (Mini PiTFT) | None (`PrivateDevices=yes`, `DevicePolicy=closed`) | Wi-Fi radio only (`InaccessiblePaths=-/dev/bus/usb`) |
| Station DB | Read/write | Inaccessible | Inaccessible |
| On stop | Runs `safeoff`, `screenoff`, `lampback`, then restarts | Restarts after 5 s | Tears down setup hotspot & dnsmasq drop-in |

Logs: `journalctl -u laser-station -f`, `journalctl -u laser-web -f`, and `journalctl -u laser-netsetup -f`.
