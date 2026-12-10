#!/bin/sh
# Install one release of the station's code and restart the services.
# It refuses while a job is armed or running, unless given --force.
#
# Run on the Pi, as root, from an unpacked release:
#     sudo sh deploy/install.sh [--force]
# deploy.ps1 on the PC does this for you.
set -eu

if [ "$(id -u)" != 0 ]; then
    echo "Run this with sudo." >&2
    exit 1
fi
stage=$(cd "$(dirname "$0")/.." && pwd)
force=${1:-}
if [ ! -r "$stage/VERSION" ]; then
    echo "No VERSION file in $stage. Use deploy.ps1 on the PC to make a release." >&2
    exit 1
fi
version=$(cat "$stage/VERSION")
dest=/opt/laser-station/releases/$version

# Never pull the code out from under a job.
status=/run/laser-station/status.json
if [ -r "$status" ] && [ "$force" != "--force" ]; then
    mode=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("mode", ""))' "$status" 2>/dev/null || echo "")
    case "$mode" in
        armed|preview|holding|releasing|marking)
            echo "The station is in the middle of a job (it says: $mode). Nothing was installed." >&2
            echo "Finish the job or switch the laser off, then run this again." >&2
            exit 2
            ;;
    esac
fi

echo "Installing release $version"
rm -rf "$dest.tmp"
install -d -m 0755 "$dest.tmp"
cp -R "$stage/station/src" "$dest.tmp/src"
cp -R "$stage/station/config" "$dest.tmp/config"
cp -R "$stage/deploy" "$dest.tmp/deploy"
cp "$stage/VERSION" "$dest.tmp/VERSION"
find "$dest.tmp" -name __pycache__ -type d -prune -exec rm -rf {} +
chown -R root:root "$dest.tmp"
chmod -R u=rwX,go=rX "$dest.tmp"

# The code must at least import before it replaces what is running.
PYTHONPATH="$dest.tmp/src" PYTHONDONTWRITEBYTECODE=1 python3 -c \
    "import laserstation.stationd, laserstation.safeoff, laserstation.cli, laserstation.screenoff, laserstation.ui.lampback, laserstation.webd, laserstation.web.child, laserstation.netsetup"

# Verify the release accepts the installed station.toml before replacing the live symlink.
config=/etc/laser-station/station.toml
if [ -r "$config" ]; then
    if ! PYTHONPATH="$dest.tmp/src" PYTHONDONTWRITEBYTECODE=1 python3 -c '
import sys
from laserstation.config import load_station_config
from laserstation.errors import ConfigError
try:
    load_station_config(sys.argv[1])
except ConfigError as error:
    print(error, file=sys.stderr)
    sys.exit(1)
' "$config"; then
        echo "Release $version cannot read $config (above: why). Nothing was installed." >&2
        rm -rf "$dest.tmp"
        exit 4
    fi
fi

rm -rf "$dest"
mv "$dest.tmp" "$dest"
ln -sfn "$dest" /opt/laser-station/current.new
mv -T /opt/laser-station/current.new /opt/laser-station/current

if [ ! -d /run/systemd/system ]; then
    PYTHONDONTWRITEBYTECODE=1 python3 -c 'import re, sys, svgelements; sys.exit(tuple(int(n) for n in re.findall(r"\d+", svgelements.SVGELEMENTS_VERSION)[:3]) < (1, 9, 6))'
    echo "Offline image build (no live systemd): release $version installed for first boot."
    exit 0
fi

systemctl restart laser-station.service
# The web page reads its private copy of station.toml when it starts, so this restart is also
# how a new station.toml reaches it. A Pi without the page (before bootstrap.sh) skips it.
if systemctl is-enabled --quiet laser-web.service 2>/dev/null; then
    systemctl restart laser-web.service || echo "The web page service could not be restarted; the release is installed all the same." >&2
fi
if systemctl is-enabled --quiet laser-netsetup.service 2>/dev/null; then
    systemctl restart laser-netsetup.service || echo "The Wi-Fi setup service could not be restarted; the release is installed all the same." >&2
fi

# Keep the three newest releases, so there is something to go back to.
ls -1dt /opt/laser-station/releases/*/ 2>/dev/null | tail -n +4 | xargs -r rm -rf

sleep 4
echo
if systemctl is-active --quiet laser-station.service; then
    echo "The station service is running."
else
    echo "The station service is NOT running. Its last lines:" >&2
    journalctl -u laser-station.service -n 25 --no-pager >&2 || true
    exit 3
fi
# The page is told about but never fails the release: the station is what matters here.
if systemctl is-enabled --quiet laser-web.service 2>/dev/null && systemctl is-active --quiet laser-web.service; then
    echo "The web page service is running."
elif systemctl is-enabled --quiet laser-web.service 2>/dev/null; then
    echo "The web page service is NOT running; the release is installed all the same. Its last lines:" >&2
    journalctl -u laser-web.service -n 15 --no-pager >&2 || true
fi
# Its converter needs svgelements 1.9.6 or later, checked by version as the tests do: Debian's
# own, 1.7.2, imports but is too old. bootstrap.sh installs it (requirements-pi.txt).
if systemctl is-enabled --quiet laser-web.service 2>/dev/null && ! PYTHONDONTWRITEBYTECODE=1 python3 -c 'import re, sys, svgelements; sys.exit(tuple(int(n) for n in re.findall(r"\d+", svgelements.SVGELEMENTS_VERSION)[:3]) < (1, 9, 6))' 2>/dev/null; then
    echo "WARNING: svgelements 1.9.6 or later is not installed, so the web page cannot convert uploads. deploy.ps1 -Bootstrap installs it (deploy/README.md)." >&2
fi
if systemctl is-enabled --quiet laser-netsetup.service 2>/dev/null && systemctl is-active --quiet laser-netsetup.service; then
    echo "The Wi-Fi setup service is running."
elif systemctl is-enabled --quiet laser-netsetup.service 2>/dev/null; then
    echo "The Wi-Fi setup service is NOT running; the release is installed all the same. Its last lines:" >&2
    journalctl -u laser-netsetup.service -n 15 --no-pager >&2 || true
fi
laserctl status || true
