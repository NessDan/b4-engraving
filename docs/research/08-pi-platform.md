# 08. Raspberry Pi platform: GPIO, displays, service hardening, reliability

> CORRECTION (2026-11-15, independent check): three critical claims carry a caveat. `ProtectClock=yes` alone does not close the device list (the unit is still right). The system-call filter needs the three io_uring calls added before it stops every listening socket. galvoplotter does notice an unplug, on its next command. See "Independent verification" at the end.

> Written 2026-11-15 from source code and documentation only. Nothing here was run on the Pi or with the laser.
> Target: Raspberry Pi 4 Model B, Raspberry Pi OS Lite, Debian 13 trixie, arm64, Python 3.13, Wi-Fi only.
> Labels: **[code]** read in source, **[vendor]** official documentation, **[forum]** user report, **[inferred]** my reasoning, untested. Web sources are S1 to S21 and local files L1 to L8, listed at the end.
> Kernel files were read on branches `rpi-6.12.y` and `rpi-6.18.y` of the Raspberry Pi kernel (6.18 is now its default branch). Which one this Pi runs is unknown: check `uname -r`.

## What this means for the design

1. **GPIO: gpiozero on the lgpio backend, installed by apt.** Both are already in the image [code S1]. lgpio has no Python 3.13 wheel on PyPI [vendor S6], so the venv must be made with `--system-site-packages`. Do not use RPi.GPIO.
2. **All Python dependencies can come from apt.** galvoplotter is pure Python and needs only pyusb [code L3], so if it is vendored the Pi installs nothing from PyPI unless another part of the project needs it.
3. **The service runs as a fixed system user `engraver`** in groups `gpio` and `laser`: not root, not a dynamic user. The laser's USB node is `root:laser 0660`, not `0666`.
4. **Linux cannot enforce the pedal rule.** Anyone with root on the Pi, which includes the SSH login through sudo, can talk to the laser. The rule lives in our code, in the device permission, and in the laser being switched off unless the owner is standing there. [inferred]
5. **lgpio needs a writable working folder**, because it creates a pipe file when imported [code S6]. Give it `LG_WD=/run/engraver`. It also changes the process's current directory to that folder, so the service must not use relative paths.
6. **A dead service leaves the LED frozen in its last state**, because this kernel keeps a GPIO output driven after the program lets go [code S4]. States that ask the owner to act should pulse, a steady light should never mean "load this colour", and the unit should clear the pins when the service stops.
7. **The sandbox must leave the devices visible.** `PrivateDevices=yes`, `ProcSubset=pid` and dropping `AF_NETLINK` each break USB or GPIO (section 3).
8. **"No listening sockets" needs three layers**, because the neatest one, `SocketBindDeny=any`, may not be enforced on this kernel: a system-call filter that refuses `listen` and `accept`, the bind filter, and an nftables policy.
9. **Raspberry Pi Connect is preinstalled**, off until someone turns it on, and it is a remote shell [vendor S7]. Remove it.
10. **Logs are kept in RAM by default and vanish at reboot** [code S2]. Turn on persistent logs with a size cap, and keep the job record in our own state folder, with the backend as the source of truth.
11. **The hardware watchdog is already on** [code S2]. Add a service watchdog. A restart must never continue a job: after any restart the job needs both pedal presses again.
12. **The laser being absent is the normal state**, since it is powered only for a job. galvoplotter cannot tell that the laser went away, and it stops trying after 10 attempts [code L1, L2]. Presence should come from a udev symlink, and the service should connect and disconnect explicitly.
13. **Display: one `Display` interface, with a PNG backend today and a framebuffer backend later.** On a Pi 4, HDMI, DSI and SPI panels all end up as a Linux framebuffer in RGB565 [code S4]. An HDMI or official DSI screen needs no vendor driver. A 3.5 inch SPI board needs an overlay and covers header pins 1 to 26. LED pins GPIO16, 20 and 21 stay free with all of them.
14. **Updates:** Debian security updates install themselves at night and are skipped while a job is active. Raspberry Pi kernel and firmware updates are done by hand, followed by a test job.

## 0. What the image contains

| Fact | Evidence |
|---|---|
| Preinstalled: `python3-venv`, `python3-gpiozero`, `python3-rpi-lgpio`, `python3-libgpiod`, `gpiod`, `python3-spidev`, `avahi-daemon`, `rpi-swap`, `raspi-utils`, `rpi-connect-lite`, `usb-modeswitch`, `build-essential`, `network-manager`, `wpasupplicant`, `wireless-tools` | [code] S1 |
| `modemmanager-` is in the list with a trailing minus, which keeps it out. `brltty`, `nftables` and `unattended-upgrades` are not in the lists | [code] S1 |
| The image's own first user gets groups `adm dialout cdrom audio users sudo video games plugdev input gpio spi i2c netdev render`. This Pi's user came from cloud-init `user-data` instead, so check with `id` | [code] S1, [inferred] |
| journald `Storage=volatile`; systemd `RuntimeWatchdogSec=1m` and `RebootWatchdogSec=2m`; timesyncd `SaveIntervalSec=5m` | [code] S2 |
| udev: `SUBSYSTEM=="gpio", GROUP="gpio", MODE="0660"`; `input` devices get group `input`, `spidev` gets group `spi` | [code] S2 |
| cloud-init reads `user-data`, `network-config` and `meta-data` from the boot partition; changing `instance_id` makes it run again | [code] S1, [vendor] S15 |
| Debian trixie versions: python3 3.13.5, python3-usb 1.2.1, python3-numpy 2.2.4, python3-pil 11.1.0, python3-shapely 2.1.0, python3-svgelements 1.7.2, python3-pyudev 0.24.3, python3-evdev 1.9.1, python3-requests 2.32.3, libusb-1.0-0 1.0.28, systemd 257.13, nftables 1.1.3, network-manager 1.52.1, unattended-upgrades 2.12 | [vendor] S9 |
| `python3-lgpio` and `python3-rpi-lgpio` are not in Debian trixie, and Debian's `python3-gpiozero` is 1.6.2. The Pi gets these from Raspberry Pi's own archive, which refused my requests (HTTP 403), so their versions are unverified | [vendor] S9, [inferred] |

## 1. GPIO from Python and the RGB LED

- **Library.** gpiozero tries its pin factories in the order lgpio, rpigpio, pigpio, native, and `GPIOZERO_PIN_FACTORY` overrides that [vendor S5]. Set it to `lgpio` so a missing lgpio is an error and not a silent switch to another backend. [inferred]
- **RPi.GPIO.** The image ships `python3-rpi-lgpio`, a stand-in that offers the RPi.GPIO interface "on top of kernels that only support the gpiochip device"; it cannot be installed beside the original [code S1] [vendor S5]. The original still exists in Debian as `python3-rpi.gpio` 0.7.1~a4 [vendor S9]. New code should use gpiozero. [inferred]
- **Permissions.** `/dev/gpiochip*` is `root:gpio 0660` [code S2]. The documentation says a user "must be a member of the appropriate gpio group" [vendor S7]. On a Pi 4 gpiozero opens chip 0 [code S5], which is `pinctrl-bcm2711` with 58 lines [code S4]. No root and no `/dev/gpiomem` are involved.
- **Board detection.** gpiozero reads `/proc/device-tree/system/linux,revision`, then `/proc/cpuinfo`, and raises `PinUnknownPi` if neither works [code S5]. This is why `ProcSubset=pid` must stay off.
- **PWM.** With lgpio it is "software timed PWM", 0.1 to 10000 Hz [vendor S6]. gpiozero defaults to 100 Hz [vendor S5] and passes the duty as a whole percent, `int(value * 100)` [code S5]. That is fine for an indicator; duties under about 5% will look steppy. [inferred]
- **Pins.** Red GPIO16 (pin 36), green GPIO20 (pin 38), blue GPIO21 (pin 40), ground on pin 34: four neighbouring pins, so one 1x4 plug. They lie outside pins 1 to 26, where a 3.5 inch SPI display board sits; such a board uses pins 11, 18, 19 and 21 to 24 and 26 [vendor S17], which are GPIO17, GPIO24, GPIO25 and SPI0. They are also away from pins 2 and 6, which power the official DSI display [vendor S7]. I believe these three pins have pull-downs at power-on, so a common-cathode LED stays dark until the service starts; check with `pinctrl get 16,20,21`. [inferred]
- **Electrical limits.** 3.3 V logic, pins "aren't 5 V tolerant", 16 mA per pin and 50 mA for all pins together [vendor S7].
- **Common cathode (recommended).** Cathode to ground, one resistor per colour: red 330 Ω (about 4 mA at a 2.0 V forward voltage), green 100 Ω and blue 100 Ω (about 1 to 5 mA, because their forward voltage of 2.8 to 3.2 V is close to 3.3 V). Use `active_high=True`. gpiozero's wiring note agrees: common cathode to ground and "three limiting resistors (one per anode)" [vendor S5]. The values are mine [inferred]; balance the colours with PWM duty.
- **Common anode.** Anode to 3V3 (pin 1 or 17, never 5 V), same resistors, `active_high=False` [vendor S5]. Pins 1 and 17 sit under a 26-pin display board, which is the reason to prefer common cathode. [inferred]
- **If it is too dim for the garage.** Wire a common-anode LED to 5 V and take each cathode through a resistor (red 220 Ω, green and blue 150 Ω, about 12 mA) into a 2N7000 or one ULN2003 channel driven by the GPIO. The GPIO stays active-high. [inferred]

```python
from gpiozero import RGBLED            # the unit sets GPIOZERO_PIN_FACTORY=lgpio and LG_WD
led = RGBLED(red=16, green=20, blue=21, active_high=True, pwm=True)
led.pulse(fade_in_time=1, fade_out_time=1, on_color=(1, 0.35, 0))   # amber, breathing: load a GOLD workpiece
led.pulse(fade_in_time=1, fade_out_time=1, on_color=(1, 1, 1))      # white, breathing: load a BLACK workpiece
led.off()                                                           # idle
```

- **Frozen LED after a crash.** `pinctrl-bcm2835.c` declares `static bool persist_gpio_outputs = true;` on both kernel branches, and a freed output pin is then left as an output [code S4]. gpiozero returns a pin to input only in its own `close()` [code S5]. So after a kill or a watchdog abort the LED keeps whatever level the PWM thread last wrote. The unit in section 3 clears the pins with `gpioget`, which forces lines to input unless `--as-is` is given [vendor S18].

## 2. Displays that could be added later

| Panel | Bring-up on trixie | What appears | Evidence |
|---|---|---|---|
| Any HDMI screen | Nothing; KMS (`vc4-kms-v3d`) is the default | `/dev/fb0`, RGB565 | [code] S4 |
| Official Touch Display 2, 5 or 7 inch, 720x1280, DSI | Auto-detected on a Pi 4. Manual line: `dtoverlay=vc4-kms-dsi-ili9881-7inch` or `-5inch` | `/dev/fb0` in portrait, touch as an input device, power from header pins 2 and 6 | [vendor] S7, [code] S4 |
| Original 7 inch Touch Display, 800x480 | `dtoverlay=vc4-kms-dsi-7inch` | as above | [code] S4 |
| 3.5 inch SPI board with ILI9486 and XPT2046 touch, 480x320 (Waveshare "A", MHS, store-brand copies) | `dtparam=spi=on` and `dtoverlay=piscreen,drm` | one more framebuffer, RGB565; touch through `ads7846` | [code] S4, [inferred] for the copies |
| Small ILI9341 or ST7789 SPI modules | `dtoverlay=fbtft,spi0-0,ili9341,dc_pin=24,reset_pin=25` (or `st7789v`), or `mipi-dbi-spi` with a firmware file | `/dev/fbN`, RGB565 | [code] S4 |

- **SPI boards in detail.** The `piscreen` overlay puts the panel on SPI0 CE0 with DC on GPIO24, reset on GPIO25 and backlight on GPIO22, and an ADS7846-type touch chip on CE1 with its interrupt on GPIO17. Its `drm` option switches to the kernel's DRM driver by setting the compatible string to `waveshare,rpi-lcd-35` [code S4]. The MHS board's pin table matches that wiring [vendor S17]. The DRM driver, the older fbtft driver and the touch driver are all built for this kernel (`CONFIG_TINYDRM_ILI9486=m`, `CONFIG_FB_TFT_ILI9486=m`, `CONFIG_TOUCHSCREEN_ADS7846=m`) [code S4]. Whether a given copy shows correct colours with this driver's start-up sequence is untested. [inferred]
- **Vendor install scripts.** The kernel tree has no `waveshare35a` or `mhs35` overlay [code S4]. Waveshare's manual steps stop at Bookworm and involve turning KMS off and building `fbcp`; the MHS wiki's method is the `LCD-show` script, listed for a 2024 Raspbian [vendor S17]. Those rewrite boot files, so do not run them on this Pi. [inferred]
- **Pixel format.** On a Pi 4 the KMS driver sets up its framebuffer as RGB565: `drm_fbdev_dma_setup(drm, 16)` on 6.12 and `drm_client_setup_with_fourcc(drm, DRM_FORMAT_RGB565)` on 6.18 [code S4]. SPI panels on the MIPI DBI helper support "Native RGB565 and emulated XRGB8888" with `preferred_depth = 16` [code S4]. Never assume: read `bits_per_pixel`, `virtual_size` (printed as `W,H`), `stride` and `name` from `/sys/class/graphics/fbN/` [code S4], and choose the framebuffer by `name`, because its number depends on what is plugged in. [inferred]
- **Pillow.** Its `BGR;16` image modes were deprecated in 10.4 and removed in 12 [vendor S14]; trixie has 11.1. Convert with numpy so the code does not depend on them.
- **Access.** `/dev/fbN` needs group `video` [inferred]. Touch arrives on `/dev/input/event*`, group `input` [code S2], read with `python3-evdev`. A resistive panel reports raw values and needs calibration; DSI and USB touch report screen positions. With goggles on and a pedal underfoot, touch is not needed in the first version. [inferred]
- **Console.** The text console also draws on the framebuffer. The kernel documents `fbcon=map:1` (with a single framebuffer it "tells fbcon not to take over the console") and `echo 0 > /sys/class/vtconsole/vtcon1/bind` [vendor S11]. Also disable `getty@tty1` and add `consoleblank=0` to `cmdline.txt`. [inferred]
- **Rotation.** The Touch Display 2 setting `video=DSI-1:720x1280@60,rotate=90` "only rotates the text-mode console" [vendor S7], so the backend must rotate the image itself.
- **Without a kernel driver.** `python3-luma.lcd` 2.10 is in trixie [vendor S9] and drives ST7789, ILI9341, ILI9486 and ILI9488 panels over `spidev` [vendor S17]. Keep it as a fallback behind the same interface. [inferred]

**Recommended abstraction** [inferred]: a pure function `render(status, size) -> PIL.Image` that tests compare against stored PNGs on the PC, plus a small interface with interchangeable backends. The LED gets the same treatment: `Indicator.set(state)` with a GPIO backend and a logging backend.

```python
class Display(Protocol):
    size: tuple[int, int]
    def show(self, frame: Image.Image) -> None: ...

class PngDisplay:                       # today: writes <state>/screen.png, replaced atomically
    def show(self, frame):
        frame.save(self.tmp, "PNG"); os.replace(self.tmp, self.path)

class FramebufferDisplay:               # later; untested sketch
    def __init__(self, fb="fb0", rotate=0):
        s = f"/sys/class/graphics/{fb}/"
        self.w, self.h = map(int, open(s + "virtual_size").read().split(","))
        self.bpp, self.stride = int(open(s + "bits_per_pixel").read()), int(open(s + "stride").read())
        self.dev, self.rotate = f"/dev/{fb}", rotate
    def show(self, frame):              # frame must come out as h x w after rotation
        a = np.asarray(frame.convert("RGB").rotate(self.rotate, expand=True))
        if self.bpp == 16:              # RGB565, little endian
            r, g, b = (a[..., i].astype(np.uint16) for i in range(3))
            px = ((r >> 3) << 11 | (g >> 2) << 5 | (b >> 3)).astype("<u2").view(np.uint8)
        else:                           # 32 bits: bytes B, G, R, X
            px = np.dstack([a[..., 2], a[..., 1], a[..., 0], np.full(a.shape[:2], 255, np.uint8)])
        rows = np.zeros((self.h, self.stride), np.uint8)
        rows[:, : self.w * self.bpp // 8] = px.reshape(self.h, -1)
        with open(self.dev, "r+b", buffering=0) as f:
            f.write(rows.tobytes())
```

## 3. The systemd unit

**Options that break USB or GPIO**

| Option | Effect here | Evidence |
|---|---|---|
| `PrivateDevices=yes` | Leaves only pseudo devices such as `/dev/null`, "no physical devices", and sets `DevicePolicy=closed`. No USB, no GPIO. Keep it off | [vendor] S8 |
| `ProtectClock=yes` | "DeviceAllow=char-rtc r is implied". The default policy allows all devices only "if no explicit DeviceAllow= is present", so list USB and GPIO yourself | [vendor] S8; that the implied line closes the list is [inferred] |
| `ProcSubset=pid` | Hides `/proc/cpuinfo` and `/proc/device-tree`, so gpiozero cannot identify the board | [vendor] S8, [code] S5 |
| `RestrictAddressFamilies=` without `AF_NETLINK` | libusb fails to start: it opens a udev netlink monitor and returns an error when that fails. `AF_UNIX` is needed for `sd_notify` | [code] S10, [vendor] S8 |
| `ProtectSystem=strict` with no writable working folder | `import lgpio` fails on its pipe file `.lgd-nfy<n>` | [code] S6 |
| `DynamicUser=yes` | Would work with `SupplementaryGroups=`, but the firewall rule by user and the file ownership want a fixed user. Not used | [vendor] S8, [inferred] |
| `MemoryDenyWriteExecute=yes` | pyusb goes through ctypes, and the man page describes the feature as fully available only on x86-64. Leave it off until tested | [vendor] S8, [inferred] |
| `RestrictNamespaces=yes` | Harmless, but the man page lists the supported architectures, says it "enforces no restrictions on other architectures", and arm64 is not listed | [vendor] S8 |
| `SocketBindDeny=`, `IPAddressDeny=` | Both need cgroup BPF. Debian builds arm64 systemd with `-Dbpf-framework=enabled` and the Pi kernel has `CONFIG_CGROUP_BPF=y`, but `CONFIG_DEBUG_INFO_BTF` is absent. Whether the bind filter loads here is untested, and the man page warns that such settings "will have no effect" where unsupported | [code] S9, S4, [vendor] S8 |

```ini
# /etc/sysusers.d/engraver.conf        apply with: sudo systemd-sysusers
g laser    -
u engraver -  "Engraving service"  /var/lib/engraver
m engraver laser
m engraver gpio
```

```ini
# /etc/systemd/system/engraver.service
[Unit]
Description=Fiber laser engraving station
After=network.target time-set.target
StartLimitIntervalSec=0

[Service]
Type=notify
NotifyAccess=main
User=engraver
Group=engraver
SupplementaryGroups=gpio laser
Environment=PYTHONPATH=/opt/engraver/src PYTHONUNBUFFERED=1
Environment=GPIOZERO_PIN_FACTORY=lgpio LG_WD=%t/engraver
LoadCredential=backend-token:/etc/engraver/backend-token
ExecStart=/opt/engraver/venv/bin/python -m engraver
ExecStopPost=-/usr/bin/gpioget -c gpiochip0 16 20 21
WatchdogSec=60
Restart=always
RestartSec=15
TimeoutStopSec=30
StateDirectory=engraver
StateDirectoryMode=0700
RuntimeDirectory=engraver

# Devices: a closed list. PrivateDevices must stay off.
DevicePolicy=closed
DeviceAllow=char-usb_device rw
DeviceAllow=char-gpiochip rw
# Later, with video and input added to SupplementaryGroups:
# DeviceAllow=char-fb rw
# DeviceAllow=char-input r

# Network: outbound only.
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
SocketBindDeny=any
SystemCallFilter=@system-service
SystemCallFilter=~@privileged listen accept accept4
SystemCallErrorNumber=EPERM
SystemCallArchitectures=native

# File system and kernel.
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ProtectProc=invisible
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
NoNewPrivileges=yes
CapabilityBoundingSet=
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RemoveIPC=yes
UMask=0077

[Install]
WantedBy=multi-user.target
```

- **Device names.** `DeviceAllow=` accepts `char-` plus a group name "as listed in /proc/devices" [vendor S8]. The kernel registers USB device nodes as `"usb_device"` and GPIO chips as `"gpiochip"` [code S4]. `fb` and `input` are from memory; confirm with `cat /proc/devices`. libusb opens the node with `O_RDWR` [code S10], hence `rw`.
- **User and groups.** The `u`, `g` and `m` lines are sysusers.d syntax; `-` means an automatic ID [vendor S8].
- **Watchdog.** With `WatchdogSec=` the service has to send `WATCHDOG=1` through `sd_notify` regularly; when it misses the deadline it is ended with `SIGABRT`, and `Restart=always` brings it back [vendor S8]. The `sd_notify(3)` man page contains a dependency-free Python implementation under MIT-0 [vendor S8], so no package is needed. Ping from the main loop only while the worker threads report progress. [inferred]
- **Stopping.** `TimeoutStopSec=30` is the time the `SIGTERM` handler has to stop a running job and close the USB device before `SIGKILL` [vendor S8]. What the laser controller does if the process dies in the middle of a mark is not answered here; see the open questions.
- **Token.** It appears as `$CREDENTIALS_DIRECTORY/backend-token`, and "Access to credentials is restricted to the service's user" [vendor S8]. The source file is `root:root 0600`. The unit will not start if the file is missing, so create it for the first tests. [inferred]
- **Laser settings** live in `/etc/engraver/`, owned by root. `ProtectSystem=strict` makes `/etc` read-only for the service, so even a compromised service cannot change them. [inferred]
- **Listening sockets.** The system-call filter is the layer I am sure about. The first `SystemCallFilter=` line sets an allow-list and the second, starting with `~`, takes calls out of it [vendor S8]. Without `listen` no TCP server can exist, and `SystemCallErrorNumber=EPERM` turns an attempt into a Python `PermissionError` instead of a kill [vendor S8]. `SocketBindDeny=any` applies "to any bind(2) system call" through cgroup BPF hooks [vendor S8] and would also stop UDP servers, if it is enforced here. Section 7 adds the firewall.
- **`IPAddressAllow=` and `IPAddressDeny=`** filter by address, in both directions, with no ports and no host names [vendor S8]. They cannot say "HTTPS to the backend only", because the backend's addresses change. An optional later step is to deny the private ranges and allow only the router's DNS address; the port rule is done in nftables by user. [inferred]

Two tests that settle the open point (run on the Pi; both should print a `PermissionError`):

```
sudo systemd-run --wait --pipe -p SocketBindDeny=any python3 -c "import socket; socket.socket().bind(('0.0.0.0', 8080)); print('BIND ALLOWED')"
sudo systemd-run --wait --pipe -p SystemCallFilter=~listen -p SystemCallErrorNumber=EPERM python3 -c "import socket; s = socket.socket(); s.bind(('0.0.0.0', 8080)); s.listen(); print('LISTEN ALLOWED')"
```

## 4. USB

```
# /etc/udev/rules.d/60-lmc-laser.rules
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="9588", GROUP="laser", MODE="0660", ATTR{power/control}="on"
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="9588", ATTR{idProduct}=="9899", SYMLINK+="lmc-laser"
```

Apply with `sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=usb`. The keys are standard: `GROUP` and `MODE` set the node's permissions, `SYMLINK` adds a link, and `ATTR{key}=` writes a sysfs attribute [vendor S8].

- **IDs.** galvoplotter and MeerK40t both look for 9588:9899, with bulk endpoints 0x02 out and 0x88 in [code L1:13-17, L8:13-17]. For boards that start without firmware, both loaders use product `0x9980` in code [code L5:16-17, L6:6-7], while the loader's README says 9880 [code L7:3]. The sources disagree, so the first rule matches the vendor only.
- **Group, not 0666, not uaccess.** MeerK40t's manual suggests `MODE="0666"` for vendor 9588 [code L4:255]. That lets every local process drive the laser. `TAG+="uaccess"` gives access to the user with the active session on the device's seat [code S20]; a system service and an SSH login have no seat, so it does not fit. A dedicated group does. For bench tests over SSH, run tools as `sudo -u engraver`. [inferred]
- **Autosuspend.** The kernel "disables autosuspend" by default "for all devices other than hubs", and a device "isn't considered idle so long as a program keeps its usbfs file open" [vendor S11]; `usbdev_open()` calls `usb_autoresume_device()` [code S4]. The `power/control` line is therefore a seatbelt. `usbcore.autosuspend=-1` on the kernel command line turns it off for everything [vendor S11].
- **Plug and unplug.** In galvoplotter, `is_connected` only says whether its own table holds a device object [code L1:199-206, L2:285-292]. `connect_if_needed()` tries 10 times about 0.6 s apart, then sets `_disable_connect`, and every later call raises until `disconnect()` is called [code L2:328-381]. A USB error in `write()` closes, resets and reopens the device up to 4 times [code L1:182-191, L1:254-277]. So the service should poll `os.path.exists("/dev/lmc-laser")` once a second, connect when it appears, and call `disconnect()` and show "laser off" when it goes. [inferred] pyudev can deliver events instead (`Monitor.from_netlink`, `filter_by`, `MonitorObserver`) [vendor S19]; polling is simpler and needs no extra package.
- **pyusb is needed even for mock runs**, because `controller.py` imports `USBConnection` unconditionally [code L2:16].
- **brltty and ModemManager.** ModemManager is kept out of the image and brltty is not in its package lists [code S1]; confirm with `dpkg -l brltty modemmanager`. The brltty advice comes from K40 lasers, whose CH341 chip (1a86:5512) appears as commented debug code in galvoplotter [code L1:19-23]. The LMC is a vendor-specific bulk device with no kernel driver, and galvoplotter detaches a driver only if one is active [code L1:85-102]. [inferred] Nothing on this OS should claim it.
- **Firmware at power-on.** If `lsusb` shows 9588:9980, a rule with `TAG+="systemd", ENV{SYSTEMD_WANTS}="lmc-firmware.service"` can run the loader each time the laser is switched on [vendor S8]. [inferred]

## 5. Reliability over months

- **Power.** Use a proper 5 V 3 A supply for the long run, not a phone charger; a sagging supply shows up as USB dropouts. [inferred] `vcgencmd get_throttled` should print `0x0`; bit 0 is "Undervoltage detected" and bit 16 "Undervoltage has occurred" [vendor S7].
- **Wi-Fi power saving.** `sudo raspi-config nonint do_wifi_power_save 1` (1 = off) writes `/etc/NetworkManager/conf.d/default-wifi-powersave-off.conf` with `wifi.powersave = 2` [code S3]; in NetworkManager 2 means disable and 3 enable [vendor S12]. The default on this image is unknown. Raspberry Pi calls the option advanced [vendor S7], and users report laggy SSH with power saving on, with mixed results from turning it off [forum S21]. Check with `iwconfig wlan0 | grep -i power`.
- **Router restart.** NetworkManager tries a profile 4 times by default, "Zero means forever", and "after a timeout, NetworkManager will try to autoconnect again" [vendor S12]. Older reports describe headless machines that never came back [forum S21]. Set the global default, because this image's Wi-Fi profile is generated from cloud-init's `network-config` and lives under `/run/NetworkManager/system-connections/` [vendor S15], where `nmcli connection modify` may not stick [inferred]. Then restart the router once as a test.

```ini
# /etc/NetworkManager/conf.d/10-engraver.conf
[main]
autoconnect-retries-default=0
```

- **Clock before TLS.** A Pi 4 has no clock battery. timesyncd moves the clock forward at start to the time of `/var/lib/systemd/timesync/clock` [vendor S8], saved every 5 minutes on this OS [code S2], and touches `/run/systemd/timesync/synchronized` on each successful sync [vendor S8]. `time-sync.target` waits for a real sync only if `systemd-time-wait-sync.service` is enabled [vendor S8]. Do not block the unit on it: the service should show "waiting for clock" until that file exists and treat a certificate date error before then as "try again". [inferred]
- **Unattended upgrades.** The package is not in the image lists [code S1]. Its default origins are Debian and Debian-Security only, and automatic reboot is off [code S16], so Raspberry Pi's kernel, firmware, lgpio and gpiozero are left alone. That is what we want: update those by hand and run a test job afterwards. [inferred] The upgrade timer fires at 06:00 plus up to 60 minutes [code S9].

```ini
# /etc/apt/apt.conf.d/20auto-upgrades
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
# /etc/systemd/system/apt-daily-upgrade.service.d/engraver.conf
[Service]
ExecCondition=/usr/bin/test ! -e /run/engraver/job-active
```

- **Keeping upgrades and reboots away from a job.** When an `ExecCondition=` command exits with 1 to 254, the unit is skipped and not marked as failed [vendor S8]. The `20auto-upgrades` lines are the usual apt settings, written from memory. [inferred] The service creates `/run/engraver/job-active` from the moment a job is armed until its result is stored; the drop-in then skips that night's upgrade. For reboots, a weekly timer runs `systemctl reboot` only when `/run/reboot-required` exists and the flag file does not (two `ConditionPathExists=` lines). [inferred] Inhibitor locks are the formal tool, but a `block` lock can be overridden by privileged callers [vendor S8] and a service user needs extra permission to take one, so the flag file is simpler.
- **Hardware watchdog.** systemd contacts it "at least once in half the specified timeout interval" and picks the closest timeout the hardware supports [vendor S8]. The BCM2835 timer's own limit is about 15 s (`PM_WDOG_TIME_SET 0x000fffff`, 65536 ticks per second) and the `watchdog` device tree setting defaults to on [code S4]. The OS already sets one minute [code S2]. Confirm with `systemctl show -p RuntimeWatchdogUSec`; nothing to add.
- **Logs and SD wear.** `sudo raspi-config nonint do_journald_storage 3` (3 = persistent) writes `/etc/systemd/journald.conf.d/80-raspi-config-journal-storage.conf` [code S3]. Add a cap as below. One trixie user could not trace an outage because the logs were gone after the reboot [forum S21]. A quiet Pi writes little, and the logs are worth more than the wear. [inferred]

```ini
# /etc/systemd/journald.conf.d/90-engraver.conf
[Journal]
SystemMaxUse=100M
```

- **Power loss.** Keep the job record in SQLite (in the standard library, with `synchronous=FULL`), or write a temporary file, `fsync`, `os.replace`, then `fsync` the folder. On start, a job found "in progress" is marked "interrupted, inspect the part" and is never resumed. Keep a second flashed card beside the Pi. [inferred]
- **Read-only root.** `sudo raspi-config nonint do_overlayfs 0` (0 = on) installs `overlayroot` and adds `overlayroot=tmpfs` to the kernel command line; the boot partition can be write-protected separately [code S3] [vendor S7]. Every write then goes to RAM, including our state folder and all updates, so it needs a separate writable partition and must be switched off for each update. Not for the first version. [inferred]

## 6. Python packaging and rebuilding a Pi

- **pip rules.** Outside a venv pip stops with `externally-managed-environment`; Raspberry Pi's documentation says to use `python -m venv`, with `--system-site-packages` "to preload all of the currently installed packages" [vendor S7].
- **Wheels on arm64.** piwheels "does not currently support the 64-bit version of the Raspberry Pi OS" [vendor S14], so pip gets only what PyPI has. lgpio 0.2.2.0 has aarch64 wheels for Python 3.9 to 3.12 and a source package, nothing for 3.13 [vendor S6]; pip would try to compile it.
- **galvoplotter 0.2.0** declares `Requires-Dist: pyusb` and nothing else; its metadata lists Python up to 3.11, but it is pure Python [code L3:14-23].
- **Recommendation** [inferred]: apt for everything compiled or tied to hardware, galvoplotter vendored, and pip only for pure-Python extras from a lock file with hashes. Debian keeps versions fixed inside a stable release, so the apt part is repeatable. `python3-svgelements` is 1.7.2 in trixie; if the SVG work needs a newer one, that is the first entry in the lock file.

```
sudo apt install -y python3-venv python3-usb python3-gpiozero python3-lgpio python3-pil python3-numpy python3-shapely libusb-1.0-0 gpiod nftables unattended-upgrades
sudo python3 -m venv --system-site-packages /opt/engraver/venv
sudo /opt/engraver/venv/bin/pip install --require-hashes --only-binary :all: --no-deps -r requirements.lock   # only if there are PyPI packages
sudo /opt/engraver/venv/bin/python -m compileall -q /opt/engraver/src
```

- **Hash checking.** A `--hash` on any requirement turns it on for all; every requirement must be pinned with `==`, and "Hashes are required for all dependencies" [vendor S14].
- **Rebuilding from scratch** [inferred]. Keep in this repo: `pi/user-data.template` and `pi/network-config.template` without secrets, `pi/bootstrap.sh`, and the files from this report. The script must be safe to run twice and does, in order: apt, sysusers, udev rule, NetworkManager and journald settings, nftables, venv, unit, enable. To rebuild: flash the image, copy the two cloud-init files to the boot partition and type in the Wi-Fi password, boot, copy `pi/` and `src/` over SSH, run `sudo ./bootstrap.sh`, then copy the backend token by hand.
- **cloud-init can do more** (`packages:`, `package_update:`, `runcmd:`, and `rpi: interfaces: spi: true` for an SPI display) [vendor S15], once per `instance_id` [code S1]. The project's setup guide records that cloud-init finished "degraded" on this image, so the script stays the main path. [inferred]

## 7. Inbound exposure and the firewall

- **Expected listeners** [inferred from code S1, not checked on the Pi]: sshd on TCP 22, avahi-daemon on UDP 5353 plus a random UDP port (this is why `laser-pi.local` resolves), and NetworkManager's DHCP client (UDP 68 and 546). No web server and no ModemManager. Check with `sudo ss -H -tulpn`.
- **Raspberry Pi Connect Lite** is "installed by default" and "turned off until you turn it on". When on, it gives a "remote shell" in a browser over WebRTC, relayed through Raspberry Pi's TURN servers when a direct path fails [vendor S7]. Remove it with `sudo apt remove --purge rpi-connect-lite` [vendor S7].
- **Bluetooth** is a second radio with its own services; `dtoverlay=disable-bt` turns it off [code S4]. Optional.
- **nftables** is Debian's default framework; the rules live in `/etc/nftables.conf` and `systemctl enable nftables.service` loads them at boot [vendor S13]. The policy below extends the nftables wiki's workstation example [vendor S13]. The kernel has the modules (`CONFIG_NF_TABLES=m`, `CONFIG_NFT_CT=m`, `CONFIG_NFT_REJECT=m`) [code S4]. `meta skuid` is the "UID associated with originating socket", and `meta l4proto {tcp, udp} th dport` is the documented way to match both protocols [vendor S13]. The user `engraver` must exist before the file loads. [inferred]

```
#!/usr/sbin/nft -f
flush ruleset
define LAN4 = { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 }
define LAN6 = { fe80::/10, fc00::/7 }

table inet filter {
    chain input {
        type filter hook input priority filter; policy drop;
        iif "lo" accept
        ct state established,related accept
        ct state invalid drop
        icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert, nd-router-advert, echo-request } accept
        ip saddr $LAN4 icmp type echo-request accept
        ip saddr $LAN4 tcp dport 22 accept
        ip6 saddr $LAN6 tcp dport 22 accept
        ip saddr $LAN4 udp dport 5353 accept          # mDNS, so laser-pi.local keeps working
        ip6 saddr $LAN6 udp dport 5353 accept
        udp sport 67 udp dport 68 accept              # DHCP answers
        ip6 saddr fe80::/10 udp dport 546 accept      # DHCPv6 answers
        tcp dport 22 reject with tcp reset            # anything else asking for SSH fails fast
    }
    chain forward { type filter hook forward priority filter; policy drop; }
    chain engraver_out {                              # the service may only do DNS and HTTPS
        oif "lo" accept
        meta l4proto { tcp, udp } th dport 53 accept
        tcp dport 443 accept
        counter reject
    }
    chain output {
        type filter hook output priority filter; policy accept;
        meta skuid "engraver" jump engraver_out
    }
}
```

Apply it without locking yourself out: check the file, load it with a timed rollback, open a second SSH session, and only then enable it.

```
sudo nft -c -f /etc/nftables.conf
sudo sh -c 'nft -f /etc/nftables.conf; sleep 120; nft flush ruleset' &
sudo systemctl enable --now nftables      # after a new SSH login worked
```

## Check on the Pi before relying on this

```
uname -r; python3 -V; id                                  # kernel branch, Python, the login user's groups
apt-cache policy python3-gpiozero python3-lgpio python3-usb
systemctl --version | head -2                             # look for +BPF_FRAMEWORK
systemctl show -p RuntimeWatchdogUSec -p RebootWatchdogUSec
systemd-analyze cat-config systemd/journald.conf | grep -i storage
iwconfig wlan0 | grep -i power
sudo ss -H -tulpn
vcgencmd get_throttled
pinctrl get 16,20,21
cat /proc/devices | grep -E 'usb_device|gpiochip|fb|input'
dpkg -l brltty modemmanager needrestart rpi-connect-lite 2>/dev/null | grep ^ii
lsusb -d 9588:                                            # with the laser switched on
systemd-analyze security engraver.service                 # after the unit is installed
```

## Open questions

1. Which kernel branch this Pi runs, and whether a later image changes any of the kernel facts above.
2. Whether `SocketBindDeny=any` and `IPAddressDeny=` are enforced on this kernel (the two tests in section 3 settle it).
3. Whether lgpio or numpy need a system call that `@system-service` minus `@privileged` refuses, and whether `MemoryDenyWriteExecute=yes` can be added. Only a run on the Pi will tell.
4. The default state of Wi-Fi power saving on this image, and whether the Pi returns by itself after a router restart.
5. The versions of gpiozero and lgpio in Raspberry Pi's archive, and that archive's origin name for the unattended-upgrades list (the archive refused my requests).
6. Which display will be bought. If it is a 3.5 inch SPI copy, whether `dtoverlay=piscreen,drm` shows correct colours.
7. The power-on pull state of GPIO16, 20 and 21, and the exact `gpioget` behaviour in `ExecStopPost`.
8. What the laser controller does if the Pi process is killed or the Pi reboots in the middle of a mark. That decides how hard the service must try to stop cleanly and how long the watchdog can be. It belongs to the controller research.
9. Whether the B4's board enumerates as 9588:9899 directly or needs firmware first (9980 or 9880).
10. Whether anything on this OS restarts services after an upgrade (`needrestart` is not in the image lists, unconfirmed on the Pi).

## Sources

- S1 pi-gen, branch `arm64`: https://github.com/RPi-Distro/pi-gen/tree/arm64/stage2 (`01-sys-tweaks/00-packages`, `01-sys-tweaks/01-run.sh`, `02-net-tweaks/00-packages`, `04-cloud-init/`)
- S2 raspberrypi-sys-mods, branch `pios/trixie`: https://github.com/RPi-Distro/raspberrypi-sys-mods/tree/pios/trixie/usr/lib (`systemd/journald.conf.d/40-rpi-volatile-storage.conf`, `systemd/system.conf.d/40-rpi-enable-watchdog.conf`, `systemd/timesyncd.conf.d/40-rpi-sync.conf`, `udev/rules.d/99-com.rules`)
- S3 raspi-config, branch `trixie`: https://github.com/RPi-Distro/raspi-config/blob/trixie/raspi-config (`do_wifi_power_save`, `do_journald_storage`, `do_overlayfs`, `enable_overlayfs`)
- S4 Raspberry Pi kernel: https://github.com/raspberrypi/linux (`arch/arm64/configs/bcm2711_defconfig`, `drivers/pinctrl/bcm/pinctrl-bcm2835.c`, `drivers/gpu/drm/vc4/vc4_drv.c`, `drivers/gpu/drm/drm_mipi_dbi.c`, `drivers/gpu/drm/tiny/ili9486.c`, `drivers/video/fbdev/core/fbsysfs.c`, `drivers/watchdog/bcm2835_wdt.c`, `drivers/usb/core/devio.c`, `drivers/gpio/gpiolib.c` and `gpiolib.h`, `arch/arm/boot/dts/overlays/README` and `piscreen-overlay.dts`)
- S5 gpiozero: https://gpiozero.readthedocs.io/en/stable/api_pins.html , https://gpiozero.readthedocs.io/en/stable/api_output.html , https://github.com/gpiozero/gpiozero/tree/master/gpiozero/pins (`lgpio.py`, `local.py`); rpi-lgpio: https://rpi-lgpio.readthedocs.io/en/latest/
- S6 lgpio: https://github.com/joan2937/lg (`PY_LGPIO/lgpio_extra.py`, `lgUtil.c`, `lgpio.h`), https://abyz.me.uk/lg/py_lgpio.html , https://pypi.org/pypi/lgpio/json
- S7 Raspberry Pi documentation: https://www.raspberrypi.com/documentation/computers/raspberry-pi.html , https://www.raspberrypi.com/documentation/computers/os.html , https://www.raspberrypi.com/documentation/computers/configuration.html , https://www.raspberrypi.com/documentation/accessories/touch-display-2.html , https://www.raspberrypi.com/documentation/services/connect.html
- S8 systemd and udev manuals for trixie: https://manpages.debian.org/trixie/systemd/ (`systemd.exec.5`, `systemd.resource-control.5`, `systemd.service.5`, `systemd-system.conf.5`, `systemd.special.7`, `systemd.device.5`, `sysusers.d.5`, `systemd-inhibit.1`), https://manpages.debian.org/trixie/libsystemd-dev/sd_notify.3.en.html , https://manpages.debian.org/trixie/systemd-timesyncd/systemd-timesyncd.service.8.en.html , https://manpages.debian.org/trixie/udev/udev.7.en.html , https://systemd.io/CREDENTIALS/
- S9 Debian: https://qa.debian.org/madison.php (suite trixie), https://salsa.debian.org/systemd-team/systemd/-/blob/debian/trixie/debian/rules , https://salsa.debian.org/apt-team/apt/-/blob/main/debian/apt-daily-upgrade.timer , https://packages.debian.org/trixie/arm64/libusb-1.0-0
- S10 libusb 1.0.28: https://github.com/libusb/libusb/blob/v1.0.28/libusb/os/linux_udev.c , https://github.com/libusb/libusb/blob/v1.0.28/libusb/os/linux_usbfs.c
- S11 Kernel documentation: https://www.kernel.org/doc/html/latest/driver-api/usb/power-management.html , https://www.kernel.org/doc/html/latest/fb/fbcon.html
- S12 NetworkManager: https://networkmanager.dev/docs/api/latest/settings-802-11-wireless.html , https://networkmanager.dev/docs/api/latest/settings-connection.html , https://networkmanager.dev/docs/api/latest/NetworkManager.conf.html
- S13 nftables: https://wiki.nftables.org/wiki-nftables/index.php/Simple_ruleset_for_a_workstation , https://wiki.debian.org/nftables , https://manpages.debian.org/trixie/nftables/nft.8.en.html
- S14 pip, piwheels, Pillow: https://pip.pypa.io/en/stable/topics/secure-installs/ , https://www.piwheels.org/faq.html , https://pillow.readthedocs.io/en/stable/deprecations.html
- S15 cloud-init: https://www.raspberrypi.com/news/cloud-init-on-raspberry-pi-os/ , https://docs.cloud-init.io/en/latest/reference/modules.html
- S16 unattended-upgrades: https://github.com/mvo5/unattended-upgrades/blob/master/data/50unattended-upgrades.Debian , https://wiki.debian.org/UnattendedUpgrades
- S17 Display vendors: http://www.lcdwiki.com/MHS-3.5inch_RPi_Display , https://www.waveshare.com/wiki/3.5inch_RPi_LCD_(A)_Manual_Configuration , https://luma-lcd.readthedocs.io/en/latest/
- S18 libgpiod 2.2.1 tools: https://manpages.debian.org/trixie/gpiod/gpioget.1.en.html , https://manpages.debian.org/trixie/gpiod/gpioset.1.en.html
- S19 pyudev: https://pyudev.readthedocs.io/en/latest/guide.html
- S20 systemd source: https://github.com/systemd/systemd/blob/main/src/udev/udev-builtin-uaccess.c
- S21 User reports: https://discourse.pi-hole.net/t/troubleshooting-tracing-rpi-trixie-outage/84480 (logs gone on trixie), https://community.home-assistant.io/t/wifi-does-not-reconnect-if-router-was-gone/247532 (Wi-Fi not returning), https://gist.github.com/jcberthon/ea8cfe278998968ba7c5a95344bc8b55 (Wi-Fi power saving)
- L1 `<scratch>\refs\pypi-galvoplotter-0.2.0\galvo\usb_connection.py`
- L2 `<scratch>\refs\pypi-galvoplotter-0.2.0\galvo\controller.py`
- L3 `<scratch>\refs\pypi-galvoplotter-0.2.0\galvoplotter-0.2.0.dist-info\METADATA`
- L4 `<scratch>\refs\meerk40t-git\docs\manual\chapters\ch04-connecting-your-laser.tex`
- L5 `<scratch>\refs\meerk40t-git\meerk40t\balormk\clone_loader.py`
- L6 `<scratch>\refs\lmcv2u-loader\load.py`
- L7 `<scratch>\refs\lmcv2u-loader\README.md`
- L8 `<scratch>\refs\meerk40t-git\meerk40t\balormk\usb_connection.py`

Web code sources were read through a fetch tool that returns no line numbers, so they are cited by file and symbol. Local files are cited by line.

## Independent verification

> Checked 2026-11-15 by a second agent that tried to refute the 20 main claims. Nothing was run on the Pi or the laser.
> Method: local files were opened and read with their callers. Web code was fetched again as raw files from the same repositories and is cited by file and symbol. systemd was read at tag `v257`, libusb at `v1.0.28`, lg at `master` and tag `v0.2.2`, the kernel on `rpi-6.12.y` and, where stated, `rpi-6.18.y`.
> Limits: the web-search allowance was already used up, so no claim has an independent search hit behind it; each web fact rests on one primary source. Raspberry Pi's package archive refused requests here too (HTTP 403). The BCM2711 datasheet PDF could not be read. The forum threads were not opened.

**Result: 16 confirmed, 4 partly, none refuted.** The design stands. The unit file needs one added line (C9), one piece of reasoning is wrong but harmless (C6), and one wording is too strong (C15).

| Claim | Verdict | Evidence seen | Correction or caveat |
|---|---|---|---|
| C1 image contents | confirmed | [code] pi-gen `arm64`: `build.sh` sets `RELEASE` to `trixie` and `ARCH=arm64`. `stage2/01-sys-tweaks/00-packages` holds every package named and `modemmanager-`. `brltty`, `nftables`, `unattended-upgrades` and `needrestart` are in neither list. | The lists are not the whole image. `scripts/common` runs debootstrap with no `--variant`, so Debian's "important" packages come too, and dependencies add more (`python3-lgpio` through `python3-rpi-lgpio`). nftables may already be installed [inferred]. The list also has `rpi-usb-gadget`, see below. |
| C2 gpiozero on lgpio | confirmed | [code] gpiozero `devices.py` `_default_pin_factory`: order `lgpio`, `rpigpio`, `pigpio`, `native`; reads `GPIOZERO_PIN_FACTORY`. [vendor] api_pins page says the same. [code] sys-mods `99-com.rules`: `SUBSYSTEM=="gpio", GROUP="gpio", MODE="0660"`. [vendor] Raspberry Pi docs: "a user must be a member of the appropriate gpio group". | This is gpiozero 2.x. Debian's own package is 1.6.2, and the version in Raspberry Pi's archive is still unread. Setting the variable makes the order irrelevant. |
| C3 lgpio from apt | confirmed | [vendor] PyPI JSON: lgpio 0.2.2.0 (2024-03-29), aarch64 wheels for cp39 to cp312, one sdist, nothing for cp313. [vendor] piwheels FAQ: "does not currently support the 64-bit version of the Raspberry Pi OS". [vendor] Debian madison: no `python3-lgpio` or `python3-rpi-lgpio` in trixie. | "Must" means "in practice": pip would otherwise compile the sdist. The apt package's version is unverified; `python3-rpi-lgpio` in the image list implies it is installed [inferred]. |
| C4 lgpio pipe file | confirmed | [code] lg `PY_LGPIO/lgpio_extra.py`: `self._notify = _lgpio._notify_open()`, then `open('.lgd-nfy{}'.format(self._notify), 'rb')`, and `_notify_thread = _callback_thread()` at module level. `lgNotify.c`: the name is `"%s/.lgd-nfy%d"` under `lguGetWorkDir()`, made by `mkfifo` with the result unchecked. `lgUtil.c` `lguGetWorkDir`: `getenv(LG_WD)`, else `getcwd`, else `/tmp`, then `chdir`. Tag `v0.2.2` has the same function. | It bites without any hardening too: a system service starts in `/`, which the service user cannot write [inferred]. The pipe file is never deleted. Add `WorkingDirectory=%t/engraver` as a second line of defence [inferred]. Bench runs with `sudo -u engraver` need `LG_WD` or a writable current folder as well. |
| C5 output stays driven | confirmed | [code] `pinctrl-bcm2835.c` on both branches: `static bool persist_gpio_outputs = true;`, `module_param(persist_gpio_outputs, bool, 0444)`, and `bcm2835_pmx_free` returns before the switch to input when the pin is an output. [code] gpiozero `pins/lgpio.py` `LGPIOPin.close`: `gpio_claim_input(..., SET_PULL_NONE)`. [vendor] gpioget(1), libgpiod 2.2.1: `--as-is` "leave the line direction unchanged, not forced to input". | gpiozero does close its pins on a normal interpreter exit, an unhandled exception included ([code] `devices.py`: `atexit.register(_shutdown)`). So the frozen LED follows a signal: SIGTERM without a handler, SIGKILL, or the watchdog's SIGABRT. Option to test: `pinctrl_bcm2835.persist_gpio_outputs=0` on the kernel command line makes the kernel release the pins itself [inferred from the module parameter, untested]. |
| C6 device list | partly | [vendor] systemd.exec(5): PrivateDevices "only adds API pseudo devices" and sets `DevicePolicy=closed`; ProtectClock implies "DeviceAllow=char-rtc r". [vendor] resource-control(5): auto "allows access to all devices if no explicit DeviceAllow= is present". [code] kernel `devio.c`: `register_chrdev_region(USB_DEVICE_DEV, USB_DEVICE_MAX, "usb_device")`; `gpiolib.h`: `#define GPIOCHIP_NAME "gpiochip"`. [code] systemd `src/core/unit.c` `unit_patch_contexts`: the `char-rtc` entry is added only when a device policy or an allow list is already set, under the comment "Only add these if needed, as they imply that everything else is blocked." | The inference is wrong for systemd 257: `ProtectClock=yes` alone does not close the device list. The unit is still right, because it sets `DevicePolicy=closed` itself, and then both `DeviceAllow=` lines are required. Both names are correct. Trap for tomorrow: a device refused by this list fails with EPERM, which libusb turns into "Input/Output Error", not "Access denied" ([code] `linux_usbfs.c` `get_usbfs_fd`). A pattern that matches nothing is logged only at debug level ([code] `bpf-devices.c`). |
| C7 libusb needs netlink and write access | confirmed | [code] libusb `linux_udev.c`: `udev_monitor_new_from_netlink(udev_ctx, "udev")`; on failure "could not initialize udev monitor" and `LIBUSB_ERROR_OTHER`. `linux_usbfs.c`: `op_init` returns that error; `op_open` calls `get_usbfs_fd(handle->dev, O_RDWR, 0)`; EACCES gives `LIBUSB_ERROR_ACCESS` and "libusb requires write access to USB device nodes". [vendor] Debian `libusb-1.0-0` 2:1.0.28-1 depends on `libudev1`. | None. Without `AF_NETLINK`, galvoplotter's log would read "PyUsb detected no backend LibUSB driver" [inferred from pyusb's backend loading and L1:229-232]. |
| C8 ProcSubset | confirmed | [vendor] systemd.exec(5): with `pid`, "all files and directories not directly associated with process management and introspection are made invisible". [code] gpiozero `pins/local.py`: opens `/proc/device-tree/system/linux,revision`, and on ENOENT opens `/proc/cpuinfo`. | The error would be an uncaught `FileNotFoundError` from the second open, not `PinUnknownPi`. Same outcome. |
| C9 no listening sockets | partly | [code] Debian `debian/rules`, trixie: `-Dbpf-framework=enabled` for arm64. [code] `bcm2711_defconfig`: `CONFIG_CGROUP_BPF=y`, `CONFIG_BPF_SYSCALL=y`, no `DEBUG_INFO_BTF`. [code] systemd `socket-bind.bpf.c`: no `vmlinux.h`, no CO-RE; `bpf-socket-bind.c`: support needs `cgroup_bpf_supported()`, which loads libbpf at run time. [vendor] Debian: `libbpf1` is only a "Suggests" of `libsystemd-shared`. [code] systemd `seccomp-util.c`: `@system-service` includes `@aio`, which holds `io_uring_setup`, `io_uring_enter` and `io_uring_register`. [code] kernel `include/uapi/linux/io_uring.h`: `IORING_OP_ACCEPT`, `IORING_OP_BIND`, `IORING_OP_LISTEN`. | Three corrections. (1) Missing BTF is probably not the obstacle, because the bind program needs no kernel type information. The real condition is that `libbpf.so.1` is installed, which iproute2 normally brings [inferred]. The report's first test still decides. (2) The system-call filter is not airtight: io_uring can listen and accept without those calls. Add the three io_uring calls to the `~` line; nothing in our stack uses them [inferred]. (3) `SocketBindDeny=any` does not cover a TCP socket that calls `listen()` without `bind()` and gets a random port [inferred from kernel behaviour, untested]. Neither layer stops UDP reception. The firewall is what keeps packets out. The "will have no effect" sentence in the man page is about `IPAddressAllow=`; for the bind filter the code skips silently. |
| C10 OS defaults | confirmed | [code] sys-mods `pios/trixie`: `40-rpi-volatile-storage.conf` is `Storage=volatile`; `40-rpi-enable-watchdog.conf` is `RuntimeWatchdogSec=1m` and `RebootWatchdogSec=2m`; `40-rpi-sync.conf` is `SaveIntervalSec=5m`. Its changelog dates them: volatile journal 2025-06-27, watchdog 2025-06-30, values raised 2025-09-22, save interval 2025-10-28. [code] raspi-config `do_journald_storage`: 3 maps to `persistent`, written to `/etc/systemd/journald.conf.d/80-raspi-config-journal-storage.conf`. | Not seen on the Pi. All four changes are older than the card's image, so they should be present [inferred]. |
| C11 watchdog limit | confirmed | [code] `bcm2835_wdt.c`: `PM_WDOG_TIME_SET 0x000fffff`, `WDOG_TICKS_TO_SECS(x) ((x) >> 16)`. Overlays README: `watchdog` is `(default "on")`. Defconfig: `CONFIG_BCM2835_WDT=y`. | The driver sets `max_hw_heartbeat_ms`, not `max_timeout`, so the kernel accepts systemd's 60 s and feeds the 15 s hardware timer itself. A hung systemd is caught after about a minute, a hung kernel within about 15 s [inferred]. |
| C12 group and 0660 | confirmed | [code] systemd `udev-builtin-uaccess.c`: seat from `ID_SEAT` or `seat0`, then `sd_seat_get_active(seat, NULL, &uid)` and an ACL for that uid; "No active session on this seat" is not an error. [code] L4:255: vendor 9588 with `MODE="0666"`. | The project's own setup guide (`knowledge/guides/laser-pi-setup.md`, step 3) still gives a `99-lmc.rules` with `MODE="0666"`. Installed beside the new `60-` file it would win, because a later plain `=` overrides an earlier one [vendor, udev(7), from memory]. Keep one rule file, write `GROUP:="laser"` and `MODE:="0660"` so nothing later can change them, and update the guide. |
| C13 root can always fire | confirmed | [inferred] Root is not bound by file modes. The setup guide records key-only SSH and sudo without a password. [code] galvoplotter reads the pedal as an input bit (L2:50, L2:95, L2:1528-1529), so in this library's model the pedal does not gate the laser electrically. | The sandbox confines the service only. Anything that can use the SSH key, which includes any tool running on the PC, can drive the laser whenever it is powered. How the B4's pedal is wired is for tomorrow. |
| C14 autosuspend | confirmed | [vendor] kernel power-management doc: "by default the kernel disables autosuspend" for "all devices other than hubs"; "a device isn't considered idle so long as a program keeps its usbfs file open". [code] `devio.c` `usbdev_open` calls `usb_autoresume_device(dev)`. | None. |
| C15 galvoplotter and unplugging | partly | [code] L2:16, L2:285-292, L2:328-335, L2:337-381, L2:383-396; L1:9-11, L1:199-206, L1:237-252, L1:254-277; L3:23. | "Cannot detect" is too strong. It cannot notice while idle. On the next command `write()` closes, resets and reopens, up to 4 times; if the laser is gone the device entry is deleted (L1:250), `send()` returns `(-1, -1, -1, -1)` and `is_connected` turns false, and after about 6 s of retries `connect_if_needed()` raises. If the board is still there, the same packet is sent again after a USB reset with no re-initialisation. `01-galvoplotter.md` covers this and replaces the USB layer. Polling the udev symlink remains right for the idle case. |
| C16 product ID before firmware | confirmed | [code] L6:6-7 and L5:16-17: `0x9588`, `0x9980`. L7:3: "9588:9880". | The README is the odd one out; L6:39 repeats 9980 in a comment. The firmware image carries the loaded board's descriptor (L5:96-100): 9588:9899, one vendor-specific interface (class 0xff) with endpoints 0x01, 0x81, 0x02 and 0x88. That is why no kernel driver claims it [code, my decoding]. |
| C17 RGB565 framebuffer | confirmed | [code] `vc4_drv.c`: `drm_fbdev_dma_setup(drm, 16)` on rpi-6.12.y and `drm_client_setup_with_fourcc(drm, DRM_FORMAT_RGB565)` on rpi-6.18.y, both unconditional. `drm_mipi_dbi.c`: `preferred_depth = 16`, "Native RGB565 and emulated XRGB8888". `fbsysfs.c`: attributes `bits_per_pixel`, `virtual_size` (`"%d,%d"`), `stride`, `name`. | With no display attached there may be no `/dev/fb0` at all, because the kernel sets the framebuffer up when a connector reports a display [inferred, from memory]. The backend should treat a missing framebuffer as "no screen", not as a failure. |
| C18 ILI9486 path | confirmed | [code] `piscreen-overlay.dts`: `ilitek,ili9486` on CE0, reset GPIO25, DC GPIO24, backlight GPIO22; `ti,ads7846` on CE1 with interrupt GPIO17; the `drm` override sets `waveshare,rpi-lcd-35`. Overlays README: no overlay named for waveshare35, mhs or tft35a. Defconfig: the three driver symbols are `=m`. | The display vendor's pin table was not opened. |
| C19 Raspberry Pi Connect | confirmed | [vendor] Connect docs: "installed by default on Raspberry Pi OS", Lite gets `rpi-connect-lite`; "it's turned off until you turn it on"; remote shell on both variants; "All connections ... use WebRTC", relayed through "our TURN servers"; removal is `sudo apt remove --purge rpi-connect`, with `rpi-connect-lite` for Lite. [code] the pi-gen list has `rpi-connect-lite`. | It is two deliberate steps from active (`rpi-connect on`, then `rpi-connect signin`), and it runs only while its user is logged in unless lingering is enabled [vendor]. Purging is still right. |
| C20 LED pins and limits | partly | [vendor] Raspberry Pi docs: "An individual GPIO pin can supply up to 16 mA", "all GPIO pins combined can supply a maximum total current of 50 mA", "aren't 5 V tolerant". The arithmetic holds: (3.3 − 2.0) V / 330 Ω is about 4 mA. | Not checked today: the display boards' pin use, and the pull-down default (from memory, GPIO9 to GPIO27 pull down at reset). A 3.5 inch board covers the whole Pi, so a plug on pins 34 to 40 may not fit under it [inferred]. Plan for soldered or right-angle leads if that display is chosen. |

### Changes to the unit in section 3

```ini
WorkingDirectory=%t/engraver
SystemCallFilter=~@privileged listen accept accept4 io_uring_setup io_uring_enter io_uring_register
```

The second line replaces the report's `~` line. Optional: `Requires=nftables.service` and `After=nftables.service` in `[Unit]`, so the service does not run if the firewall failed to load [inferred].

### What the report missed

1. **Names.** The unit runs `python -m engraver` from `/opt/engraver/src`. The code in `station/` is the package `laserstation`, with the entry point `laserstationd` ([code] `station/pyproject.toml`). The deploy files must use the real names.
2. **Version floors.** `station/pyproject.toml` asks for `gpiozero>=2.0` and `svgelements>=1.9.6`. Debian trixie has 1.6.2 and 1.7.2 [vendor, madison and the report]. svgelements must come from PyPI through the lock file. gpiozero comes from Raspberry Pi's archive if that one is 2.0 or later, which is unverified; if not, it is pure Python and can go in the lock file too. Only lgpio has to come from apt.
3. **The old udev rule** in the setup guide, see C12.
4. **`rpi-usb-gadget` is in the image list** [code, pi-gen]. When enabled it offers SSH over the Pi's USB-C port; it has to be switched on with `rpi-usb-gadget on`, the Imager option, or `enable_usb_gadget: true` in `user-data` [vendor, raspberrypi.com news post on USB gadget mode]. It needs a cable, so it is not remote, but it belongs in the list of ways in.
5. **Wi-Fi power saving.** raspi-config reports power saving as on unless its own file `default-wifi-powersave-off.conf` exists ([code] `get_wifi_power_save`). Treat the default as on until `iwconfig` says otherwise.

### Extra checks for the Pi

```
apt-cache policy python3-gpiozero python3-lgpio          # gpiozero must be 2.0 or later
dpkg -l libbpf1 nftables rpi-usb-gadget | grep ^ii
ls /etc/udev/rules.d/                                    # no 99-lmc.rules
sudo systemd-run --wait --pipe -p SocketBindDeny=any python3 -c "import socket; s = socket.socket(); s.listen(); print('LISTENING ON', s.getsockname())"
```

The last line tests correction (3) under C9. If it prints a port, the bind filter alone does not prevent a listening socket, and the system-call filter and the firewall carry that job.
