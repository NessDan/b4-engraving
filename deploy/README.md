# Deploying `b4-engraving` on a Raspberry Pi

Everything in this folder targets a Raspberry Pi 4 running Raspberry Pi OS Lite (Debian 13). No secrets belong in this folder.

## Fresh Raspberry Pi setup

1. **Flash and boot Raspberry Pi OS Lite** (64-bit) with SSH enabled and Wi-Fi configured.
2. **Bootstrap and deploy from your PC:**

   ```powershell
   deploy\deploy.ps1 -Bootstrap
   ```

   This packs the latest commit, installs required Debian packages and pinned `svgelements` (`requirements-pi.txt`), creates the `laser` and `laserweb` system users, installs the USB udev rule and both systemd services, puts the release in `/opt/laser-station`, and starts:
   - `laser-station` in **simulated mode** (no real laser is touched until you commission it)
   - `laser-web` on port 80 for your home network (requires setting a password first)
3. **Verify the sandboxes on the Pi:**

   ```sh
   sudo sh /opt/laser-station/current/deploy/check-sandbox.sh
   ```

   Every probe should print `ok`.
4. **Set the web UI password** over SSH (only its scrypt hash is stored):

   ```sh
   sudo -u laserweb env PYTHONPATH=/opt/laser-station/current/src \
     python3 -m laserstation.webd --config /etc/laser-station/web.toml set-password
   ```

   Open `http://laser-pi.local` (or the Pi's LAN IP) from any phone or laptop on your home network.
5. **Commission the real laser:** Work through `docs/commissioning.md` step by step while standing at the machine before switching `/etc/laser-station/station.toml` from `simulated` to `hardware`.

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
| `/var/lib/laser-station/` | Station job journal (`station.db`) | `laser` only |
| `/var/lib/laser-web/` | Web UI designs, uploads, password hash | `laserweb` only |
| `/var/spool/laser-station/` | Spool folders between `laser-web` and `laser-station` | Group `laserspool` writes inside subfolders |
| `/run/laser-station/status.json` | Live station status snapshot | `laser` writes, all read |
| `/usr/local/bin/laserctl` | Operator CLI (runs as `laser`) | `sudo` |

## The two sandboxed services

| | `laser-station` | `laser-web` |
|---|---|---|
| Runs as | `laser` | `laserweb` |
| Network | None (no IP sockets) | Home LAN + Tailscale only, port 80 |
| Hardware | USB (BJJCZ LMC1), GPIO (buttons/LEDs), SPI (Mini PiTFT) | None (`PrivateDevices=yes`, `DevicePolicy=closed`) |
| Station DB | Read/write | Inaccessible |
| On stop | Runs `safeoff`, `screenoff`, `lampback`, then restarts | Restarts after 5 s |

Logs: `journalctl -u laser-station -f` and `journalctl -u laser-web -f`.
