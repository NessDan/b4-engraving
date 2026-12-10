"""Read-only status reader for ``/run/laser-netsetup/status.json``.

``laser-station`` has no network access (``IPAddressDeny=any``); it only reads the small JSON
status file written by ``laser-netsetup`` so the Mini PiTFT can show a scannable Wi-Fi setup
QR code in hotspot mode or the station's LAN IP and URL QR code once connected.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

DEFAULT_NETSETUP_STATUS = Path("/run/laser-netsetup/status.json")
MAX_STATUS_BYTES = 16_384

NetworkMode = Literal["hotspot", "connected", "unknown"]


@dataclass(frozen=True)
class NetworkInfo:
    """Snapshot of the station's local Wi-Fi / LAN state from ``laser-netsetup``."""

    mode: NetworkMode = "unknown"
    ssid: str = ""
    hotspot_password: str = ""
    portal_ip: str = "10.42.0.1"
    wifi_qr: str = ""
    hostname: str = "laser-pi"
    lan_url: str = "http://laser-pi.local"
    ip4: str = ""
    connection: str = ""


def _parse_network_info(data: Mapping[str, Any]) -> NetworkInfo:
    raw_mode = data.get("mode")
    mode: NetworkMode = raw_mode if raw_mode in ("hotspot", "connected") else "unknown"

    def exact_str(key: str) -> str:
        val = data.get(key)
        return val if isinstance(val, str) else ""

    def trimmed_str(key: str, default: str = "") -> str:
        val = data.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            return stripped if stripped else default
        return default

    hostname = trimmed_str("hostname", "laser-pi")
    return NetworkInfo(
        mode=mode,
        ssid=exact_str("ssid"),
        hotspot_password=exact_str("hotspot_password"),
        portal_ip=trimmed_str("portal_ip", "10.42.0.1"),
        wifi_qr=exact_str("wifi_qr"),
        hostname=hostname,
        lan_url=trimmed_str("lan_url", f"http://{hostname}.local"),
        ip4=trimmed_str("ip4", ""),
        connection=trimmed_str("connection", ""),
    )


def read_network_info(path: str | Path = DEFAULT_NETSETUP_STATUS) -> NetworkInfo | None:
    """Read and parse ``path`` (at most 16 KiB). Returns ``None`` if missing or malformed."""
    file_path = Path(path)
    try:
        with file_path.open("rb") as handle:
            raw = handle.read(MAX_STATUS_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_STATUS_BYTES:
        return None
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(decoded, Mapping):
        return None
    return _parse_network_info(decoded)


class NetworkStatusReader:
    """Caches ``NetworkInfo`` by ``(mtime_ns, size)`` so polling stays cheap and silent."""

    def __init__(self, path: str | Path = DEFAULT_NETSETUP_STATUS) -> None:
        self._path = Path(path)
        self._stamp: tuple[int, int] | None = None
        self._cached: NetworkInfo | None = None

    def read(self) -> NetworkInfo | None:
        """Return the latest ``NetworkInfo``, or ``None`` when unavailable/malformed."""
        try:
            stat = self._path.stat()
        except OSError:
            self._stamp = None
            self._cached = None
            return None
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp == self._stamp:
            return self._cached
        if stat.st_size > MAX_STATUS_BYTES:
            self._stamp = stamp
            self._cached = None
            return None
        info = read_network_info(self._path)
        self._stamp = stamp
        self._cached = info
        return info

    def __call__(self) -> NetworkInfo | None:
        return self.read()
