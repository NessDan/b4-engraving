#!/bin/sh
# Turn a fresh Raspberry Pi OS Lite into the engraving station.
# Safe to run again: it never overwrites configuration or data.
#
# Run on the Pi, as root, from an unpacked release:
#     sudo sh deploy/bootstrap.sh
# deploy.ps1 -Bootstrap on the PC does this for you.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
if [ "$(id -u)" != 0 ]; then
    echo "Run this with sudo." >&2
    exit 1
fi

echo "1/7  Debian packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
# --no-upgrade: a package already here keeps its version, so running this again never changes
# the libraries a commissioned station was proven on.
apt-get install -y -q --no-install-recommends --no-upgrade \
    python3 python3-usb python3-numpy python3-pil python3-shapely \
    python3-gpiozero python3-lgpio python3-spidev python3-pytest python3-hypothesis \
    python3-pip raspi-utils-core dnsmasq-base
# raspi-utils-core is pinctrl: after every stop of the station, laserstation.screenoff
# drives the screen's backlight pin low with it, so a last picture never stays lit.
# Pure-Python packages Debian 13 has only at older versions (svgelements, for the web page's
# converter): exactly the files named by hash in requirements-pi.txt, from PyPI, wheels only,
# into /usr/local. A failure is reported, not fatal: only the web page's uploads need them.
if ! python3 -m pip install --quiet --root-user-action=ignore --no-cache-dir --break-system-packages \
    --require-hashes --no-deps --only-binary=:all: -r "$here/requirements-pi.txt"; then
    echo "     WARNING: the packages in requirements-pi.txt were not installed, so the web page cannot convert uploads. Run this again when PyPI can be reached." >&2
fi

echo "2/7  Users and groups"
getent group laserspool >/dev/null || groupadd --system laserspool
id laser >/dev/null 2>&1 || useradd --system --home-dir /var/lib/laser-station --no-create-home \
    --shell /usr/sbin/nologin --comment "Engraving station laser service" laser
id laserweb >/dev/null 2>&1 || useradd --system --home-dir /nonexistent --no-create-home \
    --shell /usr/sbin/nologin --comment "Engraving station web page service" laserweb
usermod -a -G laserspool,gpio laser
# The web page's list is set whole (no -a): a group added by hand, a device group or laser
# (the station's settings and database), goes again at every run. It reaches the station
# only through the spool.
usermod -G laserspool laserweb
# The screen (Adafruit Mini PiTFT) is on SPI. Raspberry Pi OS gives /dev/spidev* to the
# group spi. laser-station.service names that group, and systemd refuses to start a unit
# whose group does not exist, so it is made here if this system has none (the screen then
# needs a rule giving /dev/spidev* to it; the station itself runs either way).
getent group spi >/dev/null || groupadd --system spi
usermod -a -G spi laser

echo "3/7  The screen's SPI bus"
# Only SPI is switched on: no display driver, no other overlay. The station drives the
# panel itself from user space through /dev/spidev0.0.
if [ -e /dev/spidev0.0 ]; then
    echo "     SPI is already on: /dev/spidev0.0 is there."
elif [ ! -d /run/systemd/system ] && [ -f /boot/firmware/config.txt ]; then
    sed -i 's/^#*dtparam=spi=.*/dtparam=spi=on/' /boot/firmware/config.txt
    grep -qx 'dtparam=spi=on' /boot/firmware/config.txt || echo 'dtparam=spi=on' >> /boot/firmware/config.txt
    echo "     Switched SPI on in /boot/firmware/config.txt for first boot."
elif command -v raspi-config >/dev/null 2>&1; then
    raspi-config nonint do_spi 0
    echo "     Switched SPI on with raspi-config: dtparam=spi=on in the boot configuration."
    udevadm settle || true
    if [ -e /dev/spidev0.0 ]; then
        echo "     /dev/spidev0.0 is there now; no reboot is needed."
    else
        echo "     /dev/spidev0.0 appears after a reboot: sudo reboot"
    fi
else
    echo "     No raspi-config here. To use the screen, add dtparam=spi=on to the boot configuration and reboot." >&2
fi

echo "4/7  Folders"
install -d -m 0755 -o root -g root /opt/laser-station /opt/laser-station/releases /etc/laser-station
install -m 0644 "$here/laser-station.tmpfiles.conf" /etc/tmpfiles.d/laser-station.conf
systemd-tmpfiles --create /etc/tmpfiles.d/laser-station.conf || [ ! -d /run/systemd/system ]

echo "5/7  USB and lamp rules"
install -m 0644 "$here/70-laser-station.rules" /etc/udev/rules.d/70-laser-station.rules
udevadm control --reload || [ ! -S /run/udev/control ]
udevadm trigger --action=add --subsystem-match=usb --subsystem-match=leds || [ ! -S /run/udev/control ]
udevadm settle || true

echo "6/7  Services and laserctl"
# The web page: a new unit is enabled; one switched off since (disabled, or masked) stays off.
web_unit=/etc/systemd/system/laser-web.service
if [ "$(readlink "$web_unit" 2>/dev/null || true)" = /dev/null ]; then
    web_unit_state=masked
elif [ -e "$web_unit" ]; then
    web_unit_state=known
else
    web_unit_state=new
fi
# The Wi-Fi setup hotspot: same rule — a new unit is enabled; disabled or masked stays off.
netsetup_unit=/etc/systemd/system/laser-netsetup.service
if [ "$(readlink "$netsetup_unit" 2>/dev/null || true)" = /dev/null ]; then
    netsetup_unit_state=masked
elif [ -e "$netsetup_unit" ]; then
    netsetup_unit_state=known
else
    netsetup_unit_state=new
fi
install -m 0644 "$here/laser-station.service" /etc/systemd/system/laser-station.service
if [ "$web_unit_state" != masked ]; then
    install -m 0644 "$here/laser-web.service" "$web_unit"
fi
if [ "$netsetup_unit_state" != masked ]; then
    install -m 0644 "$here/laser-netsetup.service" "$netsetup_unit"
fi
install -m 0755 "$here/laserctl" /usr/local/bin/laserctl
systemctl daemon-reload || [ ! -d /run/systemd/system ]
systemctl enable laser-station.service >/dev/null
if [ "$web_unit_state" = new ]; then
    systemctl enable laser-web.service >/dev/null
fi
if [ "$netsetup_unit_state" = new ]; then
    systemctl enable laser-netsetup.service >/dev/null
fi
echo "     The web page (laser-web): $(systemctl is-enabled laser-web.service 2>/dev/null || true)."
echo "     The Wi-Fi setup hotspot (laser-netsetup): $(systemctl is-enabled laser-netsetup.service 2>/dev/null || true)."

echo "7/7  Configuration"
example="$here/../station/config/station.example.toml"
if [ -e /etc/laser-station/station.toml ]; then
    echo "     Kept the existing /etc/laser-station/station.toml."
elif [ -e "$example" ]; then
    install -m 0640 -o root -g laser "$example" /etc/laser-station/station.toml
    echo "     Installed the example configuration: simulated mode, no real laser."
else
    echo "     No example configuration found at $example. The station will not start until /etc/laser-station/station.toml exists." >&2
fi
web_example="$here/../station/config/web.example.toml"
if [ -e /etc/laser-station/web.toml ]; then
    echo "     Kept the existing /etc/laser-station/web.toml."
elif [ -e "$web_example" ]; then
    # The example listens on this machine only. On the Pi the page is for the home network,
    # on port 80 so phones can open http://laser-pi.local, and it requires a password.
    web_toml=$(mktemp)
    sed -e 's/^listen = .*/listen = "::"/' -e 's/^port = .*/port = 80/' "$web_example" > "$web_toml"
    install -m 0640 -o root -g laserweb "$web_toml" /etc/laser-station/web.toml
    rm -f "$web_toml"
    echo "     Installed the web page's configuration: the home network, port 80, a password required."
else
    echo "     No example web configuration found at $web_example. The web page will not start until /etc/laser-station/web.toml exists." >&2
fi
netsetup_example="$here/../station/config/netsetup.example.toml"
if [ -e /etc/laser-station/netsetup.toml ]; then
    echo "     Kept the existing /etc/laser-station/netsetup.toml."
elif [ -e "$netsetup_example" ]; then
    install -m 0644 -o root -g root "$netsetup_example" /etc/laser-station/netsetup.toml
    echo "     Installed the Wi-Fi setup configuration: /etc/laser-station/netsetup.toml."
else
    echo "     No example Wi-Fi setup configuration found at $netsetup_example." >&2
fi

echo
echo "Done. Next: sudo sh deploy/install.sh   (puts the code in place and starts the services)"
echo "Set Studio Access from the browser on first visit, via the setup hotspot, or over SSH: see deploy/README.md."
