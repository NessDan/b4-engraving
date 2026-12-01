"""The web page's own configuration: ``web.toml``.

Installed as ``/etc/laser-station/web.toml``; the example is ``station/config/web.example.toml``.
A key that is missing takes its default. A key the page does not know, a value of the wrong
type and a value out of range are each a ``ConfigError`` that names the key and the file.

The page listens on ``127.0.0.1`` unless the owner opens it to the home network. Without a
password it may listen only on this machine: ``require_password = false`` is refused for any
address that is not loopback.
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from laserstation.errors import ConfigError

DEFAULT_WEB_CONFIG = "/etc/laser-station/web.toml"
CREDENTIAL_NAME = "station.toml"
"""The name systemd's ``LoadCredential=`` gives the private copy of the station's file."""
MAX_CONFIG_BYTES = 100_000

_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})*")
_PATH_KEYS = ("spool_dir", "run_status", "station_config", "state_dir")


@dataclass(frozen=True)
class WebConfig:
    listen: str = "127.0.0.1"
    """The address the page listens on: 127.0.0.1 (this machine), 0.0.0.0, :: (both kinds)."""
    port: int = 8080
    allowed_hosts: tuple[str, ...] = ()
    """Host names the page answers to besides IP addresses, localhost and names in .local."""
    require_password: bool = True
    spool_dir: Path = Path("/var/spool/laser-station")
    run_status: Path = Path("/run/laser-station/status.json")
    station_config: Path = Path("/etc/laser-station/station.toml")
    state_dir: Path = Path("/var/lib/laser-web")


def load_web_config(path: str | Path) -> WebConfig:
    """Read and check ``web.toml``. Raises ``ConfigError`` with one plain sentence."""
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
    return web_config_from_dict(document, source=source)


def web_config_from_dict(document: Mapping[str, object], *, source: str) -> WebConfig:
    """Check a parsed ``web.toml``. ``source`` names the file in messages."""
    known = {"listen", "port", "allowed_hosts", "require_password", *_PATH_KEYS}
    for key in document:
        if key not in known:
            raise ConfigError(f"{key} in {source} is not a setting the web page knows.")
    defaults = WebConfig()
    listen = document.get("listen", defaults.listen)
    address = _address(listen, source)
    port = document.get("port", defaults.port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError(f"port in {source} must be a whole number from 1 to 65535.")
    require_password = document.get("require_password", defaults.require_password)
    if type(require_password) is not bool:
        raise ConfigError(f"require_password in {source} must be true or false.")
    if not require_password and not address.is_loopback:
        raise ConfigError(
            f"require_password in {source} may be false only when listen is 127.0.0.1 or ::1: "
            "on the network the page needs a password."
        )
    paths = {key: _path(document, key, getattr(defaults, key), source) for key in _PATH_KEYS}
    return WebConfig(
        listen=str(listen),
        port=port,
        allowed_hosts=_hosts(document.get("allowed_hosts", []), source),
        require_password=require_password,
        **paths,
    )


def station_config_path(config: WebConfig, environ: Mapping[str, str]) -> Path:
    """Where to read the station's file: systemd's private copy when the service was given one
    (``LoadCredential=station.toml:...``), else the path in ``web.toml``."""
    folder = environ.get("CREDENTIALS_DIRECTORY")
    if folder:
        copy = Path(folder) / CREDENTIAL_NAME
        if copy.is_file():
            return copy
    return config.station_config


def _address(value: object, source: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    bad = ConfigError(f"listen in {source} must be an IP address such as 127.0.0.1, 0.0.0.0 or ::.")
    if type(value) is not str:
        raise bad
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        raise bad from None


def _hosts(value: object, source: str) -> tuple[str, ...]:
    bad = ConfigError(f"allowed_hosts in {source} must be a list of host names, such as laser.lan.")
    if type(value) is not list:
        raise bad
    hosts = []
    for item in value:
        if type(item) is not str:
            raise bad
        name = item.lower().rstrip(".")
        if len(name) > 253 or not _HOST.fullmatch(name):
            raise bad
        hosts.append(name)
    return tuple(hosts)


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
