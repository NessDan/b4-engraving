"""NetworkManager and first-boot Studio Access backends for ``laserstation.netsetup``.

``NmcliBackend`` drives Raspberry Pi OS Trixie's NetworkManager (``nmcli``), ``rfkill``,
``iw`` and ``systemctl`` without any third-party Python dependencies.

``WebdAuthBackend`` checks ``web.db`` read-only and invokes ``laserstation.webd`` as the
unprivileged ``laserweb`` user ONLY when Studio Access has not yet been configured.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from laserstation._files import write_atomic
from laserstation.netsetup.config import NetsetupConfig

HOTSPOT_CONN_NAME = "laser-setup-ap"
DEFAULT_WEB_STATE_DIR = Path("/var/lib/laser-web")
MIN_STUDIO_PASSWORD_CHARS = 8
MAX_STUDIO_PASSWORD_CHARS = 1024

_LOG = logging.getLogger("laserstation.netsetup.nm")
_REG_UNSET = re.compile(r"(?m)^country 00\b")


@dataclass(frozen=True)
class ActiveConnection:
    connection: Literal["wifi", "ethernet"]
    interface: str
    ip4: str
    ssid: str


@dataclass(frozen=True)
class ScannedNetwork:
    ssid: str
    signal: int
    security: str

    @property
    def secured(self) -> bool:
        return bool(self.security and self.security != "--")


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], str | None, float], CommandResult]


class NetworkBackend(Protocol):
    def check_connection(self) -> ActiveConnection | None: ...

    def scan_wifi(self) -> list[ScannedNetwork]: ...

    def start_hotspot(self, ssid: str, password: str, portal_ip: str) -> None: ...

    def stop_hotspot(self) -> None: ...

    def connect_wifi(self, ssid: str, password: str) -> tuple[bool, str]: ...

    def ensure_web_started(self) -> None: ...


class AuthBackend(Protocol):
    def is_configured(self) -> bool: ...

    def configure(
        self, mode: Literal["none", "password"], password: str = ""
    ) -> tuple[bool, str]: ...


def default_command_runner(
    cmd: Sequence[str], stdin_text: str | None = None, timeout: float = 30.0
) -> CommandResult:
    """Run an external command without a shell, returning stdout/stderr safely."""
    try:
        proc = subprocess.run(
            list(cmd),
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)
    except FileNotFoundError:
        return CommandResult(127, "", f"Command not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"Command timed out: {cmd[0]}")
    except OSError as exc:
        return CommandResult(1, "", str(exc))


def split_nmcli_terse(line: str) -> list[str]:
    """Split a ``nmcli -t -e yes`` output line on unescaped ``:`` separators."""
    fields: list[str] = []
    current: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(ch)
    if escaped:
        current.append("\\")
    fields.append("".join(current))
    return fields


class NmcliBackend:
    """NetworkManager backend for Raspberry Pi OS Trixie."""

    def __init__(
        self,
        config: NetsetupConfig,
        *,
        runner: CommandRunner = default_command_runner,
        sleep: Callable[[float], None] = time.sleep,
        dhcp_wait_attempts: int = 10,
        dhcp_wait_s: float = 1.0,
        ready_wait_attempts: int = 8,
        ready_wait_s: float = 0.5,
        scan_retry_attempts: int = 5,
        scan_retry_s: float = 0.8,
    ) -> None:
        self._config = config
        self._run = runner
        self._sleep = sleep
        self._dhcp_wait_attempts = max(1, dhcp_wait_attempts)
        self._dhcp_wait_s = max(0.0, dhcp_wait_s)
        self._ready_wait_attempts = max(1, ready_wait_attempts)
        self._ready_wait_s = max(0.0, ready_wait_s)
        self._scan_retry_attempts = max(0, scan_retry_attempts)
        self._scan_retry_s = max(0.0, scan_retry_s)

    def prepare_radio(self) -> None:
        """Ensure the Wi-Fi radio is unblocked and has a regulatory domain set."""
        self._prepare_wifi_radio()

    def check_connection(self) -> ActiveConnection | None:
        result = self._run(
            ["nmcli", "-t", "-e", "yes", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"],
            None,
            10.0,
        )
        if result.returncode != 0:
            _LOG.warning("nmcli device status failed (%d): %s", result.returncode, result.stderr)
            return None

        wifi_candidate: tuple[str, str] | None = None
        for raw in result.stdout.splitlines():
            if not raw.strip():
                continue
            parts = split_nmcli_terse(raw)
            if len(parts) < 4:
                continue
            device, dev_type, state, conn_name = parts[0], parts[1], parts[2], parts[3]
            if not _is_connected_state(state):
                continue
            if dev_type == "ethernet":
                ip4 = self._device_ip4(device)
                if ip4 is not None:
                    return ActiveConnection(
                        connection="ethernet", interface=device, ip4=ip4, ssid=""
                    )
            elif (
                dev_type == "wifi"
                and device == self._config.wifi_interface
                and conn_name not in ("", "--", HOTSPOT_CONN_NAME)
            ):
                wifi_candidate = (device, conn_name)

        if wifi_candidate is not None:
            device, conn_name = wifi_candidate
            mode, ssid = self._wifi_connection_details(conn_name)
            if mode == "ap":
                return None
            ip4 = self._device_ip4(device)
            if ip4 is not None:
                return ActiveConnection(
                    connection="wifi",
                    interface=device,
                    ip4=ip4,
                    ssid=ssid or conn_name,
                )
        return None

    def scan_wifi(self) -> list[ScannedNetwork]:
        self._prepare_wifi_radio()
        self._wait_for_wifi_ready()
        iface = self._config.wifi_interface
        result = self._wifi_list(rescan="yes", timeout=25.0)
        if result.returncode != 0:
            # Active rescan can fail on brcmfmac while AP mode is up; try cached results.
            result = self._wifi_list(rescan="no", timeout=10.0)
            if result.returncode != 0:
                _LOG.warning("nmcli wifi scan failed (%d): %s", result.returncode, result.stderr)
                return []

        networks = self._parse_scan_output(result.stdout)
        if networks or self._scan_retry_attempts == 0:
            return networks

        # Immediately after rfkill unblock or leaving AP mode, nmcli often returns rc=0 with
        # empty stdout while wpa_supplicant is still sweeping channels. Retry briefly.
        for _ in range(self._scan_retry_attempts):
            if self._scan_retry_s > 0:
                self._sleep(self._scan_retry_s)
            self._run(["nmcli", "device", "wifi", "rescan", "ifname", iface], None, 15.0)
            cached = self._wifi_list(rescan="no", timeout=10.0)
            if cached.returncode == 0:
                networks = self._parse_scan_output(cached.stdout)
                if networks:
                    return networks
        return networks

    def start_hotspot(self, ssid: str, password: str, portal_ip: str) -> None:
        self._run(["systemctl", "stop", self._config.web_service], None, 15.0)
        self._write_dnsmasq_conf(portal_ip)
        self._run(["nmcli", "connection", "delete", "id", HOTSPOT_CONN_NAME], None, 10.0)

        add_cmd = [
            "nmcli",
            "connection",
            "add",
            "type",
            "wifi",
            "ifname",
            self._config.wifi_interface,
            "con-name",
            HOTSPOT_CONN_NAME,
            "autoconnect",
            "no",
            "ssid",
            ssid,
            "802-11-wireless.mode",
            "ap",
            "802-11-wireless.band",
            "bg",
            "ipv4.method",
            "shared",
            "ipv4.addresses",
            f"{portal_ip}/24",
            "ipv6.method",
            "ignore",
        ]
        if password:
            add_cmd.extend(["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password])

        added = self._run(add_cmd, None, 15.0)
        if added.returncode != 0:
            raise RuntimeError(
                f"Could not create hotspot profile {HOTSPOT_CONN_NAME}: "
                f"{added.stderr.strip() or added.stdout.strip()}"
            )

        up = self._run(
            ["nmcli", "--wait", "20", "connection", "up", "id", HOTSPOT_CONN_NAME], None, 25.0
        )
        if up.returncode != 0:
            raise RuntimeError(
                f"Could not activate hotspot {HOTSPOT_CONN_NAME}: "
                f"{up.stderr.strip() or up.stdout.strip()}"
            )

    def stop_hotspot(self) -> None:
        self._run(["nmcli", "connection", "down", "id", HOTSPOT_CONN_NAME], None, 10.0)
        self._run(["nmcli", "connection", "delete", "id", HOTSPOT_CONN_NAME], None, 10.0)
        with contextlib.suppress(FileNotFoundError, OSError):
            self._config.dnsmasq_conf_path.unlink()

    def forget_wifi_ssid(self, ssid: str) -> None:
        """Delete any saved Wi-Fi profiles for ``ssid`` (never the setup hotspot)."""
        self._delete_wifi_profiles_for_ssid(ssid, fallback_delete_id=True)

    def connect_wifi(self, ssid: str, password: str) -> tuple[bool, str]:
        self.stop_hotspot()
        self._delete_wifi_profiles_for_ssid(ssid)
        self._prepare_wifi_radio()
        self._wait_for_wifi_ready()

        iface = self._config.wifi_interface
        scanned_sec = self._scan_security_for_ssid(ssid)
        key_mgmt = _choose_key_mgmt(scanned_sec) if password else ""

        add_cmd = [
            "nmcli",
            "connection",
            "add",
            "type",
            "wifi",
            "ifname",
            iface,
            "con-name",
            ssid,
            "autoconnect",
            "no",
            "ssid",
            ssid,
            "ipv4.method",
            "auto",
            "ipv6.method",
            "auto",
        ]
        if password:
            add_cmd.extend(["wifi-sec.key-mgmt", key_mgmt, "wifi-sec.psk", password])

        added = self._run(add_cmd, None, 15.0)
        if added.returncode != 0:
            self._delete_wifi_profiles_for_ssid(ssid, fallback_delete_id=True)
            return False, _humanize_nmcli_error(added.stderr or added.stdout, ssid)

        up_cmd = ["nmcli", "--wait", "25", "connection", "up", "id", ssid, "ifname", iface]
        up = self._run(up_cmd, None, 35.0)
        if up.returncode != 0 and password and not scanned_sec and key_mgmt == "wpa-psk":
            # Hidden or unscanned WPA3-only AP fallback: retry once with SAE.
            mod = self._run(
                ["nmcli", "connection", "modify", "id", ssid, "wifi-sec.key-mgmt", "sae"],
                None,
                10.0,
            )
            if mod.returncode == 0:
                up = self._run(up_cmd, None, 35.0)

        if up.returncode != 0:
            self._delete_wifi_profiles_for_ssid(ssid, fallback_delete_id=True)
            return False, _humanize_nmcli_error(up.stderr or up.stdout, ssid)

        for attempt in range(self._dhcp_wait_attempts):
            if self._device_ip4(iface) is not None:
                self._run(
                    [
                        "nmcli",
                        "connection",
                        "modify",
                        "id",
                        ssid,
                        "connection.autoconnect",
                        "yes",
                    ],
                    None,
                    10.0,
                )
                return True, ""
            if attempt + 1 < self._dhcp_wait_attempts and self._dhcp_wait_s > 0:
                self._sleep(self._dhcp_wait_s)

        self._delete_wifi_profiles_for_ssid(ssid, fallback_delete_id=True)
        return (
            False,
            f"Joined {ssid}, but the router did not assign an IPv4 address in time.",
        )

    def ensure_web_started(self) -> None:
        enabled = self._run(
            ["systemctl", "is-enabled", "--quiet", self._config.web_service], None, 10.0
        )
        if enabled.returncode != 0:
            return
        active = self._run(
            ["systemctl", "is-active", "--quiet", self._config.web_service], None, 10.0
        )
        if active.returncode != 0:
            started = self._run(["systemctl", "start", self._config.web_service], None, 20.0)
            if started.returncode != 0:
                _LOG.warning(
                    "Could not start %s (%d): %s",
                    self._config.web_service,
                    started.returncode,
                    started.stderr.strip(),
                )

    def forget_all_wifi(
        self,
        *,
        cloud_dir: Path = Path("/etc/cloud"),
        netplan_file: Path = Path("/etc/netplan/50-cloud-init.yaml"),
    ) -> list[str]:
        """Delete all saved Wi-Fi profiles (leaving Ethernet untouched) and disable
        cloud-init/netplan Wi-Fi regeneration so the next boot starts the setup hotspot."""
        removed: list[str] = []
        listed = self._run(
            ["nmcli", "-t", "-e", "yes", "-f", "UUID,TYPE,NAME", "connection", "show"], None, 10.0
        )
        if listed.returncode == 0:
            for raw in listed.stdout.splitlines():
                parts = split_nmcli_terse(raw)
                if len(parts) < 3:
                    continue
                uuid, conn_type, name = parts[0].strip(), parts[1].strip().lower(), parts[2].strip()
                if conn_type not in ("802-11-wireless", "wifi") or not uuid:
                    continue
                deleted = self._run(["nmcli", "connection", "delete", "uuid", uuid], None, 10.0)
                if deleted.returncode == 0:
                    removed.append(name or uuid)
                else:
                    _LOG.warning(
                        "Could not delete Wi-Fi connection %s (%s): %s",
                        name or uuid,
                        uuid,
                        deleted.stderr.strip(),
                    )

        with contextlib.suppress(FileNotFoundError, OSError):
            self._config.dnsmasq_conf_path.unlink()

        if cloud_dir.is_dir():
            with contextlib.suppress(OSError):
                (cloud_dir / "cloud-init.disabled").write_text("", encoding="utf-8")

        if netplan_file.is_file():
            try:
                content = netplan_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                content = ""
            if "wifis:" in content:
                clean = "network:\n  version: 2\n  renderer: NetworkManager\n"
                write_atomic(netplan_file, clean.encode("utf-8"), mode=0o600)
                self._run(["netplan", "generate"], None, 10.0)

        return removed

    # ------------------------------------------------------------------ helpers

    def _prepare_wifi_radio(self) -> None:
        self._run(["rfkill", "unblock", "wifi"], None, 5.0)
        self._run(["nmcli", "radio", "wifi", "on"], None, 5.0)
        reg = self._run(["iw", "reg", "get"], None, 5.0)
        if reg.returncode == 0 and _REG_UNSET.search(reg.stdout):
            self._run(["iw", "reg", "set", self._config.country], None, 5.0)

    def _wait_for_wifi_ready(self) -> None:
        """Wait briefly for ``wifi_interface`` to leave unavailable/unmanaged/deactivating."""
        iface = self._config.wifi_interface
        not_ready = {"unavailable", "unmanaged", "deactivating"}
        for attempt in range(self._ready_wait_attempts):
            result = self._run(
                ["nmcli", "-t", "-e", "yes", "-f", "DEVICE,STATE", "device", "status"],
                None,
                5.0,
            )
            if result.returncode != 0:
                return
            state: str | None = None
            for raw in result.stdout.splitlines():
                parts = split_nmcli_terse(raw)
                if len(parts) >= 2 and parts[0] == iface:
                    state = parts[1].strip().lower()
                    break
            if state is None or state not in not_ready:
                return
            if attempt + 1 < self._ready_wait_attempts and self._ready_wait_s > 0:
                self._sleep(self._ready_wait_s)

    def _wifi_list(self, *, rescan: Literal["yes", "no"], timeout: float) -> CommandResult:
        return self._run(
            [
                "nmcli",
                "-t",
                "-e",
                "yes",
                "-f",
                "SSID,SIGNAL,SECURITY",
                "device",
                "wifi",
                "list",
                "--rescan",
                rescan,
                "ifname",
                self._config.wifi_interface,
            ],
            None,
            timeout,
        )

    def _parse_scan_output(self, stdout: str) -> list[ScannedNetwork]:
        best: dict[str, ScannedNetwork] = {}
        for raw in stdout.splitlines():
            if not raw:
                continue
            parts = split_nmcli_terse(raw)
            if len(parts) < 3:
                continue
            ssid = parts[0]
            if not ssid or not ssid.strip() or ssid == self._config.hotspot_ssid:
                continue
            try:
                signal = max(0, min(100, int(parts[1])))
            except ValueError:
                signal = 0
            security_raw = parts[2].strip()
            security = "" if security_raw in ("", "--") else security_raw
            candidate = ScannedNetwork(ssid=ssid, signal=signal, security=security)
            prev = best.get(ssid)
            if prev is None or candidate.signal > prev.signal:
                best[ssid] = candidate
        return sorted(best.values(), key=lambda net: (-net.signal, net.ssid.lower()))

    def _scan_security_for_ssid(self, ssid: str) -> str:
        """Refresh the Wi-Fi scan cache and return the advertised SECURITY for ``ssid``."""
        iface = self._config.wifi_interface
        attempts = min(3, self._scan_retry_attempts) + 1
        for attempt in range(attempts):
            self._run(["nmcli", "device", "wifi", "rescan", "ifname", iface], None, 15.0)
            listed = self._wifi_list(rescan="no", timeout=10.0)
            if listed.returncode == 0:
                for net in self._parse_scan_output(listed.stdout):
                    if net.ssid == ssid:
                        return net.security
            if attempt + 1 < attempts and self._scan_retry_s > 0:
                self._sleep(self._scan_retry_s)
        return ""

    def _delete_wifi_profiles_for_ssid(
        self, ssid: str, *, fallback_delete_id: bool = False
    ) -> None:
        """Delete saved Wi-Fi connection profiles matching ``ssid`` (never the hotspot)."""
        listed = self._run(
            ["nmcli", "-t", "-e", "yes", "-f", "UUID,TYPE,NAME", "connection", "show"],
            None,
            10.0,
        )
        matched_any = False
        if listed.returncode == 0:
            for raw in listed.stdout.splitlines():
                parts = split_nmcli_terse(raw)
                if len(parts) < 3:
                    continue
                uuid = parts[0].strip()
                conn_type = parts[1].strip().lower()
                name = parts[2]
                if conn_type not in ("802-11-wireless", "wifi") or not uuid:
                    continue
                if name == HOTSPOT_CONN_NAME:
                    continue
                matches = name == ssid
                if not matches:
                    _mode, profile_ssid = self._wifi_connection_details(uuid)
                    matches = profile_ssid == ssid
                if matches:
                    matched_any = True
                    deleted = self._run(["nmcli", "connection", "delete", "uuid", uuid], None, 10.0)
                    if deleted.returncode != 0:
                        _LOG.warning(
                            "Could not delete stale Wi-Fi profile %s (%s): %s",
                            name or uuid,
                            uuid,
                            deleted.stderr.strip(),
                        )
        if fallback_delete_id and not matched_any:
            self._run(["nmcli", "connection", "delete", "id", ssid], None, 10.0)

    def _write_dnsmasq_conf(self, portal_ip: str) -> None:
        conf_path = self._config.dnsmasq_conf_path
        conf_path.parent.mkdir(parents=True, exist_ok=True)
        port_part = "" if self._config.listen_port == 80 else f":{self._config.listen_port}"
        body = (
            f"address=/#/{portal_ip}\n"
            f"dhcp-option-force=114,http://{portal_ip}{port_part}/api/captive-portal\n"
        )
        write_atomic(conf_path, body.encode("utf-8"), mode=0o644)

    def _device_ip4(self, device: str) -> str | None:
        result = self._run(
            ["nmcli", "-t", "-e", "yes", "-f", "IP4.ADDRESS", "device", "show", device],
            None,
            10.0,
        )
        if result.returncode != 0:
            return None
        for raw in result.stdout.splitlines():
            parts = split_nmcli_terse(raw)
            if len(parts) < 2:
                continue
            value = parts[1].strip()
            if not value:
                continue
            ip_part = value.split("/", 1)[0].strip()
            try:
                addr = ipaddress.IPv4Address(ip_part)
            except ValueError:
                continue
            if not addr.is_loopback and not addr.is_unspecified:
                return str(addr)
        return None

    def _wifi_connection_details(self, conn_name: str) -> tuple[str, str]:
        result = self._run(
            [
                "nmcli",
                "-t",
                "-e",
                "yes",
                "-f",
                "802-11-wireless.mode,802-11-wireless.ssid",
                "connection",
                "show",
                conn_name,
            ],
            None,
            10.0,
        )
        if result.returncode != 0:
            return ("", "")
        mode = ""
        ssid = ""
        for raw in result.stdout.splitlines():
            parts = split_nmcli_terse(raw)
            if len(parts) < 2:
                continue
            key, value = parts[0].strip(), parts[1]
            if key == "802-11-wireless.mode":
                mode = value.strip().lower()
            elif key == "802-11-wireless.ssid":
                ssid = value
        return (mode, ssid)


def _is_connected_state(state: str) -> bool:
    norm = state.strip().lower()
    return norm == "connected" or norm.startswith("connected ")


def _choose_key_mgmt(security: str) -> str:
    """Choose NetworkManager ``wifi-sec.key-mgmt`` from an ``nmcli`` SECURITY string.

    Uses ``sae`` only for WPA3-only networks; mixed WPA2/WPA3 networks use ``wpa-psk``
    for broader reliability on Raspberry Pi ``brcmfmac`` radios.
    """
    tokens = set(re.findall(r"[A-Z0-9]+", security.upper()))
    has_wpa3 = bool(tokens & {"WPA3", "SAE"})
    has_wpa12 = bool(tokens & {"WPA1", "WPA2"})
    if has_wpa3 and not has_wpa12:
        return "sae"
    return "wpa-psk"


def _humanize_nmcli_error(raw: str, ssid: str) -> str:
    text = " ".join(raw.split())
    lower = text.lower()
    if "no network with ssid" in lower or "not found" in lower:
        return f"Could not find Wi-Fi network {ssid}."
    if (
        "secrets were required" in lower
        or "no secrets" in lower
        or "wrong password" in lower
        or "bad password" in lower
        or "authentication" in lower
        or "4-way handshake" in lower
        or "encryption key" in lower
        or ("psk" in lower and "property is missing" not in lower)
    ):
        return f"Wi-Fi password was rejected for {ssid}."
    if "timeout" in lower or "timed out" in lower:
        return f"Timed out connecting to {ssid}."
    if text:
        short = text[:160]
        return f"Could not connect to {ssid}: {short}"
    return f"Could not connect to {ssid}."


class WebdAuthBackend:
    """First-boot Studio Access checker and writer backed by ``web.db`` and ``webd`` CLI.

    Security invariant: this backend NEVER overwrites or clears existing Studio Access
    settings. Once ``is_configured()`` is True, ``configure()`` always refuses.
    """

    def __init__(
        self,
        web_config: Path,
        web_user: str = "laserweb",
        *,
        python_exe: str = sys.executable or "/usr/bin/python3",
        runner: CommandRunner = default_command_runner,
        is_root: Callable[[], bool] | None = None,
    ) -> None:
        self._web_config = Path(web_config)
        self._web_user = web_user
        self._python = python_exe
        self._run = runner
        self._is_root = is_root if is_root is not None else _default_is_root

    def state_dir(self) -> Path:
        """Resolve ``state_dir`` from ``web.toml``, defaulting to ``/var/lib/laser-web``."""
        try:
            with open(self._web_config, "rb") as handle:
                doc = tomllib.loads(handle.read(100_000).decode("utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            return DEFAULT_WEB_STATE_DIR
        raw = doc.get("state_dir")
        if isinstance(raw, str) and raw and "\x00" not in raw:
            return Path(raw)
        return DEFAULT_WEB_STATE_DIR

    def db_path(self) -> Path:
        return self.state_dir() / "web.db"

    def is_configured(self) -> bool:
        """Return True if Studio Access is already configured in ``web.db`` (read-only).

        Fails closed (returns True) if ``web.db`` exists on disk but cannot be read,
        so an existing studio password can never be overwritten over the setup hotspot.
        """
        path = self.db_path()
        if not path.is_file():
            return False
        uri = f"{path.resolve().as_uri()}?mode=ro"
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            rows = conn.execute(
                "SELECT key, value FROM meta "
                "WHERE key IN ('password', 'password_hash', 'auth_mode')"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return False
            _LOG.warning("Could not read %s (%s); treating Studio Access as configured.", path, exc)
            return True
        except sqlite3.Error as exc:
            _LOG.warning("Could not read %s (%s); treating Studio Access as configured.", path, exc)
            return True
        finally:
            if conn is not None:
                conn.close()

        meta = {str(k): str(v) for k, v in rows}
        if meta.get("password") or meta.get("password_hash"):
            return True
        return meta.get("auth_mode") == "none"

    def configure(self, mode: Literal["none", "password"], password: str = "") -> tuple[bool, str]:
        """Apply first-boot Studio Access via ``webd`` CLI. Refuses if already configured."""
        if self.is_configured():
            return (
                False,
                "Studio access is already configured and cannot be changed from the setup hotspot.",
            )
        if mode not in ("none", "password"):
            return False, "Studio access mode must be 'none' or 'password'."
        if mode == "password" and (
            not isinstance(password, str)
            or len(password) < MIN_STUDIO_PASSWORD_CHARS
            or len(password) > MAX_STUDIO_PASSWORD_CHARS
            or any(ch in password for ch in ("\x00", "\r", "\n"))
        ):
            return (
                False,
                f"Studio password must be {MIN_STUDIO_PASSWORD_CHARS} to "
                f"{MAX_STUDIO_PASSWORD_CHARS} single-line characters.",
            )

        subcommand = "clear-password" if mode == "none" else "set-password"
        stdin_text = f"{password}\n" if mode == "password" else None
        return self._run_webd(subcommand, stdin_text=stdin_text)

    def reset_access(self) -> tuple[bool, str]:
        """Reset Studio Access in ``web.db`` back to first-boot onboarding (local CLI only)."""
        return self._run_webd("reset-auth")

    def _run_webd(self, subcommand: str, *, stdin_text: str | None = None) -> tuple[bool, str]:
        if self._is_root():
            self._ensure_state_dir_owned()

        cmd = [
            self._python,
            "-m",
            "laserstation.webd",
            "--config",
            str(self._web_config),
            subcommand,
        ]
        if self._is_root():
            src_root = os.environ.get("PYTHONPATH") or str(Path(__file__).resolve().parents[2])
            cmd = ["runuser", "-u", self._web_user, "--", "env", f"PYTHONPATH={src_root}", *cmd]

        result = self._run(cmd, stdin_text, 20.0)
        if result.returncode != 0:
            detail = " ".join((result.stderr or result.stdout).split())
            return False, detail or "Could not save studio access settings."
        return True, ""

    def _ensure_state_dir_owned(self) -> None:
        """Create ``state_dir`` owned by ``web_user`` when running as root on Linux."""
        target = self.state_dir()
        if target.exists() or os.name != "posix":
            return
        try:
            import pwd  # noqa: PLC0415  (POSIX only)

            pw = pwd.getpwnam(self._web_user)
            target.mkdir(parents=True, exist_ok=True)
            os.chown(target, pw.pw_uid, pw.pw_gid)
            os.chmod(target, 0o750)
        except (KeyError, OSError) as exc:
            _LOG.warning("Could not prepare %s for %s: %s", target, self._web_user, exc)


def _default_is_root() -> bool:
    return os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0
