#!/usr/bin/env bash
# Build a flash-ready Raspberry Pi OS Lite (Debian 13 Trixie, arm64) image with
# b4-engraving, Mini PiTFT support, and the B4-Laser-Setup Wi-Fi captive portal
# pre-installed. Runs natively on ARM64 Linux (e.g. GitHub Actions ubuntu-24.04-arm).
#
# Usage:
#   sudo VERSION=v0.1.0 OUT_DIR=dist bash deploy/build-image.sh
set -euo pipefail

if [ "$(id -u)" != "0" ]; then
    echo "Run deploy/build-image.sh as root (sudo)." >&2
    exit 1
fi

ARCH=$(uname -m)
if [ "$ARCH" != "aarch64" ]; then
    echo "Expected aarch64 host (got $ARCH). Run on an ARM64 Linux host or ubuntu-24.04-arm." >&2
    exit 1
fi

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd)
VERSION=${VERSION:-${1:-$(git -C "$REPO_ROOT" describe --tags --exact-match 2>/dev/null || git -C "$REPO_ROOT" show -s --format=%cd-%h --date=format:%Y%m%d-%H%M%S HEAD)}}
OUT_DIR=${OUT_DIR:-"$REPO_ROOT/dist"}
REPO_URL=${REPO_URL:-"https://github.com/NessDan/b4-engraving"}
OS_LIST_URL=${OS_LIST_URL:-"https://downloads.raspberrypi.com/os_list_imagingutility_v4.json"}
FALLBACK_IMG_URL="https://downloads.raspberrypi.com/raspios_lite_arm64_latest"
FALLBACK_SHA_URL="https://downloads.raspberrypi.com/raspios_lite_arm64_latest.sha256"

mkdir -p "$OUT_DIR"
WORK=$(mktemp -d "${TMPDIR:-/tmp}/b4-image.XXXXXX")
MNT="$WORK/mnt"
mkdir -p "$MNT"
LOOP=""

unmount_chroot() {
    if [ -L "$MNT/etc/resolv.conf.orig" ] || [ -e "$MNT/etc/resolv.conf.orig" ]; then
        mv -f "$MNT/etc/resolv.conf.orig" "$MNT/etc/resolv.conf" || true
    fi
    rm -f "$MNT/usr/sbin/policy-rc.d" || true
    for target in "$MNT/dev/pts" "$MNT/dev" "$MNT/proc" "$MNT/sys" "$MNT/boot/firmware" "$MNT"; do
        if mountpoint -q "$target" 2>/dev/null; then
            umount "$target" || umount -l "$target" || true
        fi
    done
}

cleanup() {
    unmount_chroot
    if [ -n "$LOOP" ]; then
        losetup -d "$LOOP" 2>/dev/null || true
    fi
    rm -rf "$WORK" || true
}
trap cleanup EXIT

echo "==> 1/7 Resolving latest Raspberry Pi OS Lite (64-bit, Debian 13 Trixie)"
read -r BASE_URL BASE_SHA BASE_DATE < <(
    python3 - "$OS_LIST_URL" "$FALLBACK_IMG_URL" "$FALLBACK_SHA_URL" <<'PY'
import json, re, sys, urllib.request

list_url, fallback_img, fallback_sha = sys.argv[1], sys.argv[2], sys.argv[3]
candidates = []

def walk(node):
    if isinstance(node, list):
        for item in node:
            walk(item)
    elif isinstance(node, dict):
        url = node.get("url")
        if isinstance(url, str) and "/raspios_lite_arm64/" in url and "trixie" in url and url.endswith(".img.xz"):
            sha = node.get("image_download_sha256", "")
            date = node.get("release_date", "")
            if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha.lower()):
                candidates.append((str(date), url, sha.lower()))
        for key in ("os_list", "subitems"):
            if key in node:
                walk(node[key])

try:
    with urllib.request.urlopen(list_url, timeout=30) as resp:
        walk(json.loads(resp.read().decode("utf-8")))
except Exception as exc:
    print(f"Warning: could not parse {list_url}: {exc}", file=sys.stderr)

if candidates:
    candidates.sort()
    date, url, sha = candidates[-1]
    print(f"{url} {sha} {date or 'unknown'}")
else:
    with urllib.request.urlopen(fallback_sha, timeout=30) as resp:
        sha_line = resp.read().decode("utf-8").strip().split()[0].lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha_line):
        raise SystemExit(f"Invalid fallback SHA-256 from {fallback_sha}: {sha_line!r}")
    print(f"{fallback_img} {sha_line} latest")
PY
)

echo "    Base image: $BASE_URL (release: $BASE_DATE)"
echo "    Expected SHA-256: $BASE_SHA"

curl -fsSL --retry 3 --retry-delay 5 -o "$WORK/base.img.xz" "$BASE_URL"
echo "$BASE_SHA  $WORK/base.img.xz" | sha256sum -c -

echo "==> 2/7 Decompressing and expanding root partition"
xz -T0 -d "$WORK/base.img.xz"
IMG="$WORK/base.img"
truncate -s +1280M "$IMG"

LOOP=$(losetup -fP --show "$IMG")
partprobe "$LOOP" || true
udevadm settle || true
for _ in $(seq 1 25); do
    if [ -b "${LOOP}p1" ] && [ -b "${LOOP}p2" ]; then
        break
    fi
    sleep 0.2
done
[ -b "${LOOP}p1" ] && [ -b "${LOOP}p2" ] || { echo "Loop partitions missing on $LOOP" >&2; exit 1; }

growpart "$LOOP" 2
partprobe "$LOOP" || true
udevadm settle || true

rc=0
e2fsck -pf "${LOOP}p2" || rc=$?
if [ "$rc" -gt 2 ]; then
    echo "e2fsck failed with exit code $rc" >&2
    exit "$rc"
fi
resize2fs "${LOOP}p2"

mount "${LOOP}p2" "$MNT"
mkdir -p "$MNT/boot/firmware"
mount "${LOOP}p1" "$MNT/boot/firmware"
mount --bind /dev "$MNT/dev"
mount --bind /dev/pts "$MNT/dev/pts"
mount -t proc proc "$MNT/proc"
mount -t sysfs sysfs "$MNT/sys"

if [ -L "$MNT/etc/resolv.conf" ] || [ -e "$MNT/etc/resolv.conf" ]; then
    mv "$MNT/etc/resolv.conf" "$MNT/etc/resolv.conf.orig"
fi
cp -L /etc/resolv.conf "$MNT/etc/resolv.conf"

cat > "$MNT/usr/sbin/policy-rc.d" <<'EOF'
#!/bin/sh
exit 101
EOF
chmod 0755 "$MNT/usr/sbin/policy-rc.d"

echo "==> 3/7 Staging release $VERSION and running bootstrap.sh + install.sh"
STAGE="$MNT/tmp/release"
mkdir -p "$STAGE/station"
cp -R "$REPO_ROOT/station/src" "$STAGE/station/src"
cp -R "$REPO_ROOT/station/config" "$STAGE/station/config"
cp -R "$REPO_ROOT/deploy" "$STAGE/deploy"
printf '%s\n' "$VERSION" > "$STAGE/VERSION"

chroot "$MNT" /usr/bin/env DEBIAN_FRONTEND=noninteractive sh /tmp/release/deploy/bootstrap.sh
chroot "$MNT" /usr/bin/env DEBIAN_FRONTEND=noninteractive sh /tmp/release/deploy/install.sh

# Belt-and-suspenders: ensure spool & state folders exist on rootfs even if tmpfiles skipped /run.
chroot "$MNT" sh -eu <<'EOF'
install -d -m 0750 -o laser -g laser /var/lib/laser-station
install -d -m 0750 -o root -g laserspool /var/spool/laser-station
for sub in inbox cancel rejects acks outbox state; do
    install -d -m 2770 -o root -g laserspool "/var/spool/laser-station/$sub"
done
EOF

echo "==> 4/7 Configuring turnkey appliance defaults (hostname, Mini PiTFT, Wi-Fi reliability)"
# Enable Mini PiTFT 1.14" display & buttons out-of-the-box (safe on Pi 4 both with and without
# the hat attached: SPI0 is write-only and GPIO23/24 buttons use internal pull-ups).
sed -i \
    -e '/^\[display\]/,/^\[/ s/^kind = "png"/kind = "st7789"/' \
    -e '/^\[buttons\]/,/^\[/ s/^kind = "none"/kind = "two"/' \
    "$MNT/etc/laser-station/station.toml"

# Ensure SPI is enabled in /boot/firmware/config.txt.
if [ -f "$MNT/boot/firmware/config.txt" ]; then
    sed -i 's/^#*dtparam=spi=.*/dtparam=spi=on/' "$MNT/boot/firmware/config.txt"
    grep -qx 'dtparam=spi=on' "$MNT/boot/firmware/config.txt" || echo 'dtparam=spi=on' >> "$MNT/boot/firmware/config.txt"
fi

# Hostname: laser-pi (reachable as http://laser-pi.local).
printf 'laser-pi\n' > "$MNT/etc/hostname"
if grep -q '^127\.0\.1\.1[[:space:]]' "$MNT/etc/hosts"; then
    sed -i 's/^127\.0\.1\.1[[:space:]].*/127.0.1.1\tlaser-pi/' "$MNT/etc/hosts"
else
    printf '127.0.1.1\tlaser-pi\n' >> "$MNT/etc/hosts"
fi

# Clean default cloud-init files for zero-customisation headless first boot.
# Users who click "Edit Settings" in Raspberry Pi Imager (e.g. to add SSH keys) simply
# overwrite these files; users who click "No" boot straight to hostname laser-pi + hotspot.
cat > "$MNT/boot/firmware/user-data" <<'EOF'
#cloud-config
hostname: laser-pi
manage_etc_hosts: true
runcmd:
  - [ systemctl, mask, --now, userconfig.service ]
EOF

cat > "$MNT/boot/firmware/meta-data" <<'EOF'
instance-id: b4-engraving-default
local-hostname: laser-pi
EOF

cat > "$MNT/boot/firmware/network-config" <<'EOF'
version: 2
ethernets:
  eth0:
    dhcp4: true
    optional: true
EOF

# Prevent interactive tty1 user creation prompt from blocking headless boots.
ln -sfn /dev/null "$MNT/etc/systemd/system/userconfig.service"
rm -rf "$MNT/var/lib/cloud"/*

# NetworkManager reliability: never give up reconnecting to home Wi-Fi; disable Wi-Fi power save.
mkdir -p "$MNT/etc/NetworkManager/conf.d"
cat > "$MNT/etc/NetworkManager/conf.d/10-laser-station.conf" <<'EOF'
[main]
autoconnect-retries-default=0

[connection]
wifi.powersave=2
EOF

# Pre-configure default Wi-Fi regulatory domain (US) and clear any persisted rfkill state so
# wlan0 never boots soft-blocked on headless Raspberry Pi OS Trixie images.
if [ -f "$MNT/boot/firmware/cmdline.txt" ]; then
    if ! grep -q 'cfg80211\.ieee80211_regdom=' "$MNT/boot/firmware/cmdline.txt"; then
        sed -i '1 s/[[:space:]]*$//; 1 s/$/ cfg80211.ieee80211_regdom=US/' "$MNT/boot/firmware/cmdline.txt"
    fi
fi
mkdir -p "$MNT/etc/modprobe.d"
cat > "$MNT/etc/modprobe.d/cfg80211.conf" <<'EOF'
options cfg80211 ieee80211_regdom=US
EOF
rm -f "$MNT/var/lib/systemd/rfkill/"*

# Journald cap.
mkdir -p "$MNT/etc/systemd/journald.conf.d"
cat > "$MNT/etc/systemd/journald.conf.d/90-laser-station.conf" <<'EOF'
[Journal]
SystemMaxUse=100M
EOF

# Remove optional remote-shell agent if present and clean package caches.
chroot "$MNT" /usr/bin/env DEBIAN_FRONTEND=noninteractive sh -c 'apt-get purge -y -q rpi-connect-lite 2>/dev/null || true; apt-get autoremove -y -q; apt-get clean'

echo "==> 5/7 Running in-image verification checks"
chroot "$MNT" /usr/bin/env PYTHONPATH=/opt/laser-station/current/src PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY'
import re
from pathlib import Path

import svgelements
import laserstation.cli
import laserstation.netsetup
import laserstation.safeoff
import laserstation.screenoff
import laserstation.stationd
import laserstation.ui.qr
import laserstation.web.child
import laserstation.webd
from laserstation.config import load_station_config
from laserstation.netsetup.config import load_netsetup_config
from laserstation.web.settings import load_web_config

ver = tuple(int(n) for n in re.findall(r"\d+", svgelements.SVGELEMENTS_VERSION)[:3])
assert ver >= (1, 9, 6), f"svgelements too old: {svgelements.SVGELEMENTS_VERSION}"

station_cfg = load_station_config("/etc/laser-station/station.toml")
assert station_cfg.mode == "simulated"
assert station_cfg.display.kind == "st7789"
assert station_cfg.buttons.kind == "two"

web_cfg = load_web_config("/etc/laser-station/web.toml")
assert web_cfg.listen == "::" and web_cfg.port == 80

net_cfg = load_netsetup_config("/etc/laser-station/netsetup.toml")
assert net_cfg.hotspot_ssid == "B4-Laser-Setup"

assert Path("/etc/hostname").read_text(encoding="utf-8").strip() == "laser-pi"
config_txt = Path("/boot/firmware/config.txt").read_text(encoding="utf-8").splitlines()
assert "dtparam=spi=on" in config_txt, "dtparam=spi=on missing from config.txt"
assert "ieee80211_regdom=US" in Path("/etc/modprobe.d/cfg80211.conf").read_text(encoding="utf-8")
if Path("/boot/firmware/cmdline.txt").is_file():
    assert "cfg80211.ieee80211_regdom=" in Path("/boot/firmware/cmdline.txt").read_text(
        encoding="utf-8"
    )
print("All Python & config verifications passed.")
PY

for svc in laser-station.service laser-web.service laser-netsetup.service; do
    state=$(chroot "$MNT" systemctl is-enabled "$svc")
    echo "    $svc: $state"
    [ "$state" = "enabled" ]
done

echo "==> 6/7 Sanitizing unique host identity and zeroing free blocks"
: > "$MNT/etc/machine-id"
if [ -f "$MNT/var/lib/dbus/machine-id" ] && [ ! -L "$MNT/var/lib/dbus/machine-id" ]; then
    rm -f "$MNT/var/lib/dbus/machine-id"
fi
rm -f "$MNT/etc/ssh/ssh_host_"*
rm -f "$MNT/var/lib/laser-web/web.db"*
rm -rf "$MNT/tmp/release" "$MNT/root/.cache" "$MNT/var/lib/apt/lists/"*
if [ -d "$MNT/run" ]; then
    find "$MNT/run" -mindepth 1 -delete
fi

sync
unmount_chroot

rc=0
e2fsck -pf "${LOOP}p2" || rc=$?
if [ "$rc" -gt 2 ]; then
    echo "Post-build e2fsck failed with exit code $rc" >&2
    exit "$rc"
fi
zerofree "${LOOP}p2"
losetup -d "$LOOP"
LOOP=""

echo "==> 7/7 Compressing image and writing checksum + Raspberry Pi Imager manifest"
IMG_NAME="b4-engraving-os-${VERSION}-arm64.img"
OUT_IMG="$OUT_DIR/$IMG_NAME"
mv "$IMG" "$OUT_IMG"

EXTRACT_SIZE=$(stat -c%s "$OUT_IMG")
EXTRACT_SHA256=$(sha256sum "$OUT_IMG" | awk '{print $1}')

xz -T0 -6 "$OUT_IMG"
OUT_XZ="${OUT_IMG}.xz"
XZ_NAME="${IMG_NAME}.xz"

DOWNLOAD_SIZE=$(stat -c%s "$OUT_XZ")
DOWNLOAD_SHA256=$(sha256sum "$OUT_XZ" | awk '{print $1}')
printf '%s  %s\n' "$DOWNLOAD_SHA256" "$XZ_NAME" > "${OUT_XZ}.sha256"

RELEASE_DATE=$(date -u +%Y-%m-%d)
python3 - "$OUT_DIR/b4-engraving-imager.json" "$VERSION" "$RELEASE_DATE" \
    "${REPO_URL}/releases/download/${VERSION}/${XZ_NAME}" \
    "$EXTRACT_SIZE" "$EXTRACT_SHA256" "$DOWNLOAD_SIZE" "$DOWNLOAD_SHA256" <<'PY'
import json, sys
from pathlib import Path

out_path, version, rel_date, url, ex_size, ex_sha, dl_size, dl_sha = sys.argv[1:]
manifest = {
    "os_list": [
        {
            "name": f"B4 Engraving OS ({version})",
            "description": (
                "Turnkey Raspberry Pi OS Lite (64-bit) with B4 Engraving Studio, "
                "Mini PiTFT QR screen, and zero-SSH B4-Laser-Setup Wi-Fi hotspot."
            ),
            "url": url,
            "release_date": rel_date,
            "extract_size": int(ex_size),
            "extract_sha256": ex_sha,
            "image_download_size": int(dl_size),
            "image_download_sha256": dl_sha,
            "init_format": "cloudinit-rpi",
            "devices": ["pi4-64bit"],
        }
    ]
}
Path(out_path).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY

echo "Done: $OUT_XZ ($(numfmt --to=iec-i --suffix=B "$DOWNLOAD_SIZE"))"
