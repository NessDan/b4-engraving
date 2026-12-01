#!/bin/sh
# Prove, on this Pi, that each service's sandbox allows what it needs and
# refuses what it must not have. Changes nothing. Run after bootstrap.sh:
#     sudo sh deploy/check-sandbox.sh
# Lines that start "ok" are as intended. Any line that starts "WRONG" is a
# problem with the units in this folder, which repeat these settings.
set -eu

if [ "$(id -u)" != 0 ]; then
    echo "Run this with sudo." >&2
    exit 1
fi

echo "== As the station service runs (laser, pedal, lamps, screen; no network) =="
# The unit's working directory and LG_WD too: lgpio makes its notification pipe (.lgd-nfy*)
# in LG_WD (else the current directory) when it loads, and "/" is read-only under
# ProtectSystem=strict. Without them, this check said lgpio could not load although the
# service itself could (2026-11-16).
systemd-run --quiet --wait --collect --pipe \
    -p User=laser -p Group=laser -p "SupplementaryGroups=laserspool gpio spi" -p UMask=0007 \
    -p WorkingDirectory=/var/lib/laser-station -p Environment=LG_WD=/run/laser-station \
    -p "RestrictAddressFamilies=AF_UNIX AF_NETLINK" -p IPAddressDeny=any \
    -p NoNewPrivileges=yes -p ProtectSystem=strict -p ProtectHome=yes -p PrivateTmp=yes \
    -p ProtectControlGroups=yes -p ProtectKernelModules=yes -p RestrictRealtime=yes \
    -p LockPersonality=yes -p SystemCallArchitectures=native \
    -p "ReadWritePaths=/var/lib/laser-station /var/spool/laser-station /run/laser-station" \
    python3 - <<'EOF'
import os, socket, sqlite3, subprocess
bad = 0

def must_work(name, fn):
    global bad
    try:
        print("  ok     can", name, "->", fn())
    except Exception as e:
        bad += 1
        print("  WRONG  cannot", name, "->", type(e).__name__, e)

def must_fail(name, fn):
    global bad
    try:
        fn()
        bad += 1
        print("  WRONG  can", name)
    except Exception as e:
        print("  ok     cannot", name, "->", type(e).__name__)

def probe(path):
    open(path, "w").close()
    mode, gid = oct(os.stat(path).st_mode & 0o7777), os.stat(path).st_gid
    os.remove(path)
    return mode, gid

def journal():
    db = sqlite3.connect("/var/lib/laser-station/_probe.db")
    db.execute("create table t(x)")
    db.close()
    os.remove("/var/lib/laser-station/_probe.db")
    return "made and removed"

must_work("write its database folder", journal)
must_work("write the spool", lambda: probe("/var/spool/laser-station/inbox/_probe"))
must_work("write its status folder", lambda: probe("/run/laser-station/_probe"))
must_work("open the GPIO chip", lambda: os.close(os.open("/dev/gpiochip0", os.O_RDWR)) or "read-write")
must_work("see USB device nodes", lambda: sorted(os.listdir("/dev/bus/usb")))
must_work("list USB devices through libusb", lambda: sorted("%04x:%04x" % (d.idVendor, d.idProduct) for d in __import__("usb.core").core.find(find_all=True)))
must_work("drive the Pi's green lamp", lambda: open("/sys/class/leds/ACT/brightness", "w").write(open("/sys/class/leds/ACT/brightness").read()) and "written")
must_work("load gpiozero and lgpio", lambda: (__import__("gpiozero").__name__, __import__("lgpio").__name__))
must_work("open the screen's SPI device /dev/spidev0.0", lambda: os.close(os.open("/dev/spidev0.0", os.O_RDWR)) or "read-write")
must_work("load spidev", lambda: __import__("spidev").__name__)
# What laserstation.screenoff needs after every stop (it sets the pin; reading it is enough
# to show that pinctrl may reach the GPIO registers from this sandbox).
must_work("read the screen's backlight pin with pinctrl", lambda: subprocess.run(["pinctrl", "get", "22"], capture_output=True, text=True, timeout=5, check=True).stdout.strip())
must_fail("write the configuration", lambda: open("/etc/laser-station/_probe", "w"))
must_fail("write the code", lambda: open("/opt/laser-station/_probe", "w"))
must_fail("create an internet socket", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM))
if bad:
    raise SystemExit(1)
EOF

echo "== As the web page service runs (the home network; no laser) =="
# The settings of deploy/laser-web.service, all but StateDirectory, which would make
# /var/lib/laser-web (this check changes nothing). test_web_deploy.py keeps the two alike.
systemd-run --quiet --wait --collect --pipe \
    -p User=laserweb -p Group=laserweb -p SupplementaryGroups=laserspool -p UMask=0007 \
    -p WorkingDirectory=/ -p LoadCredential=station.toml:/etc/laser-station/station.toml \
    -p AmbientCapabilities=CAP_NET_BIND_SERVICE -p CapabilityBoundingSet=CAP_NET_BIND_SERVICE \
    -p PrivateDevices=yes -p DevicePolicy=closed -p "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX" \
    -p IPAddressDeny=any \
    -p "IPAddressAllow=127.0.0.0/8 ::1/128 169.254.0.0/16 fe80::/64 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 fc00::/7 100.64.0.0/10" \
    -p NoNewPrivileges=yes -p ProtectSystem=strict -p ProtectHome=yes -p PrivateTmp=yes \
    -p ProtectControlGroups=yes -p ProtectKernelModules=yes -p ProtectKernelTunables=yes \
    -p ProtectKernelLogs=yes -p ProtectClock=yes -p RestrictRealtime=yes \
    -p LockPersonality=yes -p SystemCallArchitectures=native \
    -p ReadWritePaths=/var/spool/laser-station -p InaccessiblePaths=-/var/lib/laser-station \
    -p MemoryMax=300M -p OOMScoreAdjust=500 -p Nice=10 -p CPUWeight=20 \
    python3 - <<'EOF'
import errno, json, os, socket
bad = 0

def must_work(name, fn):
    global bad
    try:
        print("  ok     can", name, "->", fn())
    except Exception as e:
        bad += 1
        print("  WRONG  cannot", name, "->", type(e).__name__, e)

def must_fail(name, fn):
    global bad
    try:
        fn()
        bad += 1
        print("  WRONG  can", name)
    except Exception as e:
        print("  ok     cannot", name, "->", type(e).__name__)

def must_be_refused(name, fn):
    global bad
    # Only the address filter's own refusal counts: a missing route would fail as well.
    try:
        fn()
        bad += 1
        print("  WRONG  can", name)
    except PermissionError as e:
        print("  ok     cannot", name, "->", type(e).__name__)
    except Exception as e:
        bad += 1
        print("  WRONG  cannot tell whether it can", name, "->", type(e).__name__, e)

def probe(path):
    open(path, "w").close()
    os.remove(path)
    return "made and removed"

def status():
    path = "/run/laser-station/status.json"
    if not os.path.exists(path):
        os.listdir("/run/laser-station")
        return "its folder is readable; the station has not written one since the Pi started"
    with open(path) as handle:
        return "it says " + str(json.load(handle).get("mode"))

def privileged_port():
    # Port 80 is the page's own once it runs, so the first free port under 1024 shows the
    # same thing: a bind that only the service's one capability allows.
    for port in range(1023, 999, -1):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", port))
            return "port %d" % port
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
        finally:
            sock.close()
    raise OSError("every port from 1000 to 1023 is in use")

def credential():
    with open(os.path.join(os.environ["CREDENTIALS_DIRECTORY"], "station.toml"), "rb") as handle:
        return "%d bytes" % len(handle.read())

def send(address):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.sendto(b"x", (address, 9))
    finally:
        sock.close()
    return "sent"

def converter_library():
    # By version, as the tests check it: Debian's own svgelements (1.7.2) imports but is too old.
    import re, svgelements
    version = svgelements.SVGELEMENTS_VERSION
    if tuple(int(n) for n in re.findall(r"\d+", version)[:3]) < (1, 9, 6):
        raise ImportError("svgelements %s is older than 1.9.6" % version)
    return "svgelements " + version

must_work("write the spool", lambda: probe("/var/spool/laser-station/inbox/_probe3"))
must_work("read the station's status", status)
must_work("bind a privileged port, as port 80 needs", privileged_port)
must_work("read its own copy of station.toml", credential)
must_work("load the converter's library, svgelements 1.9.6 or later", converter_library)
must_work("send to this Pi itself", lambda: send("127.0.0.1"))
must_be_refused("send outside the home network", lambda: send("192.0.2.1"))
must_fail("see the station's database folder", lambda: os.listdir("/var/lib/laser-station"))
must_fail("see USB devices", lambda: os.listdir("/dev/bus/usb"))
must_fail("open the GPIO chip", lambda: os.open("/dev/gpiochip0", os.O_RDWR))
must_fail("open the screen's SPI device /dev/spidev0.0", lambda: os.open("/dev/spidev0.0", os.O_RDWR))
must_fail("drive the Pi's green lamp", lambda: open("/sys/class/leds/ACT/brightness", "w"))
must_fail("read station.toml directly", lambda: open("/etc/laser-station/station.toml").read())
must_fail("write the configuration", lambda: open("/etc/laser-station/_probe", "w"))
must_fail("write the code", lambda: open("/opt/laser-station/_probe", "w"))
if bad:
    raise SystemExit(1)
EOF
