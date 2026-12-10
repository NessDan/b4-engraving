"""Configuration for the Wi-Fi auto-hotspot captive portal (``netsetup.toml``).

Installed as ``/etc/laser-station/netsetup.toml``; the example is
``station/config/netsetup.example.toml``. Missing keys take their defaults and
unknown keys are ignored. A value of the wrong type or out of range raises
``ConfigError`` with one plain sentence naming the key and the file.
"""

from __future__ import annotations

import ipaddress
import math
import re
import socket
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from laserstation.errors import ConfigError

DEFAULT_NETSETUP_CONFIG = "/etc/laser-station/netsetup.toml"
MAX_CONFIG_BYTES = 100_000

_COUNTRY = re.compile(r"[A-Z]{2}")
_INTERFACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}")
_HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._-]{0,127}")
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_PATH_KEYS = ("status_path", "dnsmasq_conf_path", "web_config")


def default_hostname() -> str:
    """Short local hostname for ``.local`` mDNS URLs, falling back to ``laser-pi``."""
    raw = socket.gethostname().split(".")[0].strip()
    if raw and _HOSTNAME.fullmatch(raw):
        return raw
    return "laser-pi"


def wifi_qr_payload(ssid: str, password: str = "") -> str:
    """Build a standard ``WIFI:`` QR code payload with required field escaping."""
    escaped_ssid = _escape_qr(ssid)
    if password == "":
        return f"WIFI:S:{escaped_ssid};T:nopass;;"
    return f"WIFI:S:{escaped_ssid};T:WPA;P:{_escape_qr(password)};;"


def _escape_qr(value: str) -> str:
    out = value
    for ch in ("\\", ";", ",", ":", '"'):
        out = out.replace(ch, f"\\{ch}")
    return out


@dataclass(frozen=True)
class NetsetupConfig:
    hotspot_ssid: str = "B4-Laser-Setup"
    hotspot_password: str = ""
    portal_ip: str = "10.42.0.1"
    listen_port: int = 80
    wifi_interface: str = "wlan0"
    boot_grace_s: float = 20.0
    disconnect_grace_s: float = 45.0
    poll_s: float = 5.0
    country: str = "US"
    hostname: str = ""
    status_path: Path = Path("/run/laser-netsetup/status.json")
    dnsmasq_conf_path: Path = Path("/etc/NetworkManager/dnsmasq-shared.d/laser-captive.conf")
    web_service: str = "laser-web.service"
    web_config: Path = Path("/etc/laser-station/web.toml")
    web_user: str = "laserweb"

    @property
    def effective_hostname(self) -> str:
        return self.hostname or default_hostname()

    @property
    def portal_url(self) -> str:
        if self.listen_port == 80:
            return f"http://{self.portal_ip}"
        return f"http://{self.portal_ip}:{self.listen_port}"

    @property
    def lan_url(self) -> str:
        return f"http://{self.effective_hostname}.local"


def load_netsetup_config(path: str | Path) -> NetsetupConfig:
    """Read and validate ``netsetup.toml``. Raises ``ConfigError`` with one plain sentence."""
    source = str(path)
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        raise ConfigError(f"The configuration file {source} does not exist.") from None
    except OSError:
        raise ConfigError(f"The configuration file {source} cannot be read.") from None
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError(f"The configuration file {source} is too large to be a configuration.")
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise ConfigError(f"The configuration file {source} is not UTF-8 text.") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"The configuration file {source} is not valid TOML: {exc}.") from None
    return netsetup_config_from_dict(document, source=source)


def netsetup_config_from_dict(document: Mapping[str, object], *, source: str) -> NetsetupConfig:
    """Validate a parsed ``netsetup.toml``. ``source`` names the file in error messages."""
    defaults = NetsetupConfig()

    hotspot_ssid = _ssid(document.get("hotspot_ssid", defaults.hotspot_ssid), source)
    hotspot_password = _hotspot_password(
        document.get("hotspot_password", defaults.hotspot_password), source
    )
    portal_ip = _ipv4(document.get("portal_ip", defaults.portal_ip), source)
    listen_port = _port(document.get("listen_port", defaults.listen_port), source)
    wifi_interface = _interface(document.get("wifi_interface", defaults.wifi_interface), source)
    boot_grace_s = _bounded_float(
        document.get("boot_grace_s", defaults.boot_grace_s), "boot_grace_s", 0.0, 300.0, source
    )
    disconnect_grace_s = _bounded_float(
        document.get("disconnect_grace_s", defaults.disconnect_grace_s),
        "disconnect_grace_s",
        0.0,
        600.0,
        source,
    )
    poll_s = _bounded_float(document.get("poll_s", defaults.poll_s), "poll_s", 0.5, 60.0, source)
    country = _country(document.get("country", defaults.country), source)
    hostname = _hostname(document.get("hostname", defaults.hostname), source)
    web_service = _service(document.get("web_service", defaults.web_service), source)
    web_user = _user(document.get("web_user", defaults.web_user), source)
    paths = {key: _path(document, key, getattr(defaults, key), source) for key in _PATH_KEYS}

    return NetsetupConfig(
        hotspot_ssid=hotspot_ssid,
        hotspot_password=hotspot_password,
        portal_ip=portal_ip,
        listen_port=listen_port,
        wifi_interface=wifi_interface,
        boot_grace_s=boot_grace_s,
        disconnect_grace_s=disconnect_grace_s,
        poll_s=poll_s,
        country=country,
        hostname=hostname,
        web_service=web_service,
        web_user=web_user,
        **paths,
    )


def _ssid(value: object, source: str) -> str:
    if type(value) is not str:
        raise ConfigError(f"hotspot_ssid in {source} must be a 1 to 32 byte UTF-8 name.")
    encoded = value.encode("utf-8")
    if not (1 <= len(encoded) <= 32) or any(ch in value for ch in ("\x00", "\r", "\n")):
        raise ConfigError(f"hotspot_ssid in {source} must be a 1 to 32 byte UTF-8 name.")
    return value


def _hotspot_password(value: object, source: str) -> str:
    if type(value) is not str:
        raise ConfigError(
            f"hotspot_password in {source} must be empty or 8 to 63 printable ASCII characters."
        )
    if value == "":
        return ""
    if not (8 <= len(value) <= 63) or any(not (0x20 <= ord(ch) <= 0x7E) for ch in value):
        raise ConfigError(
            f"hotspot_password in {source} must be empty or 8 to 63 printable ASCII characters."
        )
    return value


def _ipv4(value: object, source: str) -> str:
    bad = ConfigError(f"portal_ip in {source} must be an IPv4 address such as 10.42.0.1.")
    if type(value) is not str:
        raise bad
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError:
        raise bad from None
    if addr.is_unspecified or addr.is_multicast:
        raise bad
    return str(addr)


def _port(value: object, source: str) -> int:
    if type(value) is not int or not (1 <= value <= 65535):
        raise ConfigError(f"listen_port in {source} must be a whole number from 1 to 65535.")
    return value


def _interface(value: object, source: str) -> str:
    if type(value) is not str or not _INTERFACE.fullmatch(value):
        raise ConfigError(
            f"wifi_interface in {source} must be a valid network interface name such as wlan0."
        )
    return value


def _bounded_float(value: object, key: str, low: float, high: float, source: str) -> float:
    if type(value) not in (int, float):
        raise ConfigError(f"{key} in {source} must be a number from {low:g} to {high:g}.")
    number = float(value)
    if not math.isfinite(number) or not (low <= number <= high):
        raise ConfigError(f"{key} in {source} must be a number from {low:g} to {high:g}.")
    return number


def _country(value: object, source: str) -> str:
    if type(value) is not str or not _COUNTRY.fullmatch(value):
        raise ConfigError(
            f"country in {source} must be a two-letter uppercase ISO country code such as US."
        )
    return value


def _hostname(value: object, source: str) -> str:
    if type(value) is not str:
        raise ConfigError(f"hostname in {source} must be empty or a valid host name.")
    if value == "":
        return default_hostname()
    if not _HOSTNAME.fullmatch(value):
        raise ConfigError(f"hostname in {source} must be empty or a valid host name.")
    return value


def _service(value: object, source: str) -> str:
    if type(value) is not str or not _SERVICE.fullmatch(value):
        raise ConfigError(f"web_service in {source} must be a valid systemd unit name.")
    return value


def _user(value: object, source: str) -> str:
    if type(value) is not str or not _USER.fullmatch(value):
        raise ConfigError(f"web_user in {source} must be a valid Linux user name.")
    return value


def _path(document: Mapping[str, object], key: str, default: Path, source: str) -> Path:
    value = document.get(key)
    if value is None:
        return default
    absolute = type(value) is str and (
        PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()
    )
    if not absolute or "\x00" in value:  # type: ignore[operator]
        raise ConfigError(f"{key} in {source} must be an absolute path.")
    return Path(value)  # type: ignore[arg-type]
