"""Tests for ``NmcliBackend``, ``WebdAuthBackend``, and ``NetsetupDaemon``."""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import pytest

from laserstation.netsetup.__main__ import CONFIG_ERROR_EXIT
from laserstation.netsetup.__main__ import main as netsetup_main
from laserstation.netsetup.config import NetsetupConfig
from laserstation.netsetup.daemon import NetsetupDaemon, write_status_file
from laserstation.netsetup.nm import (
    HOTSPOT_CONN_NAME,
    ActiveConnection,
    CommandResult,
    NmcliBackend,
    ScannedNetwork,
    WebdAuthBackend,
    _choose_key_mgmt,
    _humanize_nmcli_error,
    split_nmcli_terse,
)
from laserstation.netsetup.portal import ConnectRequest, PortalApp, PortalServerHandle

# ------------------------------------------------------------------ fake backends


class FakeNetwork:
    def __init__(self) -> None:
        self.connection: ActiveConnection | None = None
        self.scan_results: list[ScannedNetwork] = [
            ScannedNetwork(ssid="HomeWiFi", signal=85, security="WPA2")
        ]
        self.connect_result: tuple[bool, str] = (True, "")
        self.connect_sets_connection: ActiveConnection | None = None
        self.calls: list[tuple[object, ...]] = []

    def check_connection(self) -> ActiveConnection | None:
        return self.connection

    def prepare_radio(self) -> None:
        self.calls.append(("prepare_radio",))

    def scan_wifi(self) -> list[ScannedNetwork]:
        self.calls.append(("scan_wifi",))
        return list(self.scan_results)

    def start_hotspot(self, ssid: str, password: str, portal_ip: str) -> None:
        self.calls.append(("start_hotspot", ssid, password, portal_ip))
        self.connection = None

    def stop_hotspot(self) -> None:
        self.calls.append(("stop_hotspot",))

    def forget_wifi_ssid(self, ssid: str) -> None:
        self.calls.append(("forget_wifi_ssid", ssid))
        if self.connection is not None and self.connection.ssid == ssid:
            self.connection = None

    def connect_wifi(self, ssid: str, password: str) -> tuple[bool, str]:
        self.calls.append(("connect_wifi", ssid, password))
        ok, err = self.connect_result
        if ok:
            self.connection = self.connect_sets_connection or ActiveConnection(
                connection="wifi", interface="wlan0", ip4="192.168.1.42", ssid=ssid
            )
        return ok, err

    def ensure_web_started(self) -> None:
        self.calls.append(("ensure_web_started",))


class FakeAuth:
    def __init__(self, *, configured: bool = False) -> None:
        self.configured = configured
        self.configure_result: tuple[bool, str] = (True, "")
        self.calls: list[tuple[str, str]] = []

    def is_configured(self) -> bool:
        return self.configured

    def configure(self, mode: Literal["none", "password"], password: str = "") -> tuple[bool, str]:
        self.calls.append((mode, password))
        ok, err = self.configure_result
        if ok:
            self.configured = True
        return ok, err


class FakePortalHandle:
    def __init__(self, events: list[str]) -> None:
        self._events = events
        self.running = False

    def start(self) -> None:
        self.running = True
        self._events.append("portal_start")

    def stop(self) -> None:
        if self.running:
            self.running = False
            self._events.append("portal_stop")


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_config(tmp_path: Path, **overrides: object) -> NetsetupConfig:
    defaults: dict[str, object] = {
        "hotspot_ssid": "B4-Laser-Setup",
        "hotspot_password": "",
        "portal_ip": "10.42.0.1",
        "listen_port": 80,
        "wifi_interface": "wlan0",
        "boot_grace_s": 20.0,
        "disconnect_grace_s": 45.0,
        "poll_s": 5.0,
        "hostname": "laser-pi",
        "status_path": tmp_path / "run" / "status.json",
        "dnsmasq_conf_path": tmp_path / "dnsmasq" / "laser-captive.conf",
        "web_config": tmp_path / "web.toml",
    }
    defaults.update(overrides)
    return NetsetupConfig(**defaults)  # type: ignore[arg-type]


# --------------------------------------------------------------- NmcliBackend tests


def test_split_nmcli_terse_handles_escaped_colons_and_backslashes() -> None:
    assert split_nmcli_terse(r"My\:Home\\WiFi:78:WPA2") == ["My:Home\\WiFi", "78", "WPA2"]
    assert split_nmcli_terse("OpenNet:60:") == ["OpenNet", "60", ""]


def test_nmcli_check_connection_prefers_ethernet_and_resolves_preconfigured_wifi(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)

    # Case 1: Ethernet connected alongside Wi-Fi -> Ethernet wins.
    def runner_eth(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        if cmd[-2:] == ["device", "status"]:
            return CommandResult(
                0,
                "eth0:ethernet:connected:Wired connection 1\nwlan0:wifi:connected:preconfigured\n",
                "",
            )
        if cmd[-3:] == ["device", "show", "eth0"]:
            return CommandResult(0, "IP4.ADDRESS[1]:192.168.1.10/24\n", "")
        return CommandResult(1, "", "unexpected")

    eth_conn = NmcliBackend(cfg, runner=runner_eth).check_connection()
    assert eth_conn == ActiveConnection(
        connection="ethernet", interface="eth0", ip4="192.168.1.10", ssid=""
    )

    # Case 2: Wi-Fi connected with profile name "preconfigured" -> reads true SSID.
    def runner_wifi(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        if cmd[-2:] == ["device", "status"]:
            return CommandResult(
                0,
                "eth0:ethernet:unavailable:--\nwlan0:wifi:connected:preconfigured\n",
                "",
            )
        if cmd[-3:] == ["connection", "show", "preconfigured"]:
            return CommandResult(
                0,
                "802-11-wireless.mode:infrastructure\n802-11-wireless.ssid:My\\:ShopWiFi\n",
                "",
            )
        if cmd[-3:] == ["device", "show", "wlan0"]:
            return CommandResult(0, "IP4.ADDRESS[1]:192.168.1.42/24\n", "")
        return CommandResult(1, "", "unexpected")

    wifi_conn = NmcliBackend(cfg, runner=runner_wifi).check_connection()
    assert wifi_conn == ActiveConnection(
        connection="wifi", interface="wlan0", ip4="192.168.1.42", ssid="My:ShopWiFi"
    )

    # Case 3: Hotspot AP connection is ignored.
    def runner_ap(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        if cmd[-2:] == ["device", "status"]:
            return CommandResult(0, f"wlan0:wifi:connected:{HOTSPOT_CONN_NAME}\n", "")
        return CommandResult(1, "", "unexpected")

    assert NmcliBackend(cfg, runner=runner_ap).check_connection() is None


def test_nmcli_scan_wifi_prepares_radio_dedupes_drops_self_and_sorts(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, country="US", hotspot_ssid="B4-Laser-Setup")
    seen_cmds: list[list[str]] = []

    def runner(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        seen_cmds.append(list(cmd))
        if cmd[:3] == ["iw", "reg", "get"]:
            return CommandResult(0, "global\ncountry 00: DFS-UNSET\n", "")
        if "wifi" in cmd and "list" in cmd:
            return CommandResult(
                0,
                "\n".join(
                    [
                        ":90:WPA2",
                        "B4-Laser-Setup:100:--",
                        "Shop\\:Net:55:WPA2",
                        "Shop\\:Net:82:WPA2",
                        "OpenCafe:70:--",
                        "FarAway:30:WPA3",
                    ]
                )
                + "\n",
                "",
            )
        return CommandResult(0, "", "")

    networks = NmcliBackend(cfg, runner=runner).scan_wifi()
    assert networks == [
        ScannedNetwork(ssid="Shop:Net", signal=82, security="WPA2"),
        ScannedNetwork(ssid="OpenCafe", signal=70, security=""),
        ScannedNetwork(ssid="FarAway", signal=30, security="WPA3"),
    ]
    assert ["rfkill", "unblock", "wifi"] in seen_cmds
    assert ["nmcli", "radio", "wifi", "on"] in seen_cmds
    assert ["iw", "reg", "set", "US"] in seen_cmds


def test_nmcli_start_stop_hotspot_and_connect_wifi(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    seen_cmds: list[list[str]] = []

    def runner(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        seen_cmds.append(list(cmd))
        if cmd[:2] == ["nmcli", "-t"] and cmd[-2:] == ["device", "status"]:
            return CommandResult(0, "wlan0:disconnected\n", "")
        if "wifi" in cmd and "list" in cmd:
            return CommandResult(0, "HomeNet:80:WPA2\n", "")
        if cmd[:2] == ["nmcli", "-t"] and cmd[-3:] == ["device", "show", "wlan0"]:
            return CommandResult(0, "IP4.ADDRESS[1]:192.168.1.99/24\n", "")
        return CommandResult(0, "", "")

    backend = NmcliBackend(
        cfg,
        runner=runner,
        sleep=lambda _s: None,
        dhcp_wait_attempts=1,
        dhcp_wait_s=0.0,
        ready_wait_s=0.0,
        scan_retry_s=0.0,
    )
    backend.start_hotspot("B4-Laser-Setup", "hotspotpw", "10.42.0.1")

    assert cfg.dnsmasq_conf_path.read_text(encoding="utf-8") == (
        "address=/#/10.42.0.1\ndhcp-option-force=114,http://10.42.0.1/api/captive-portal\n"
    )
    assert ["systemctl", "stop", "laser-web.service"] in seen_cmds
    add_cmd = next(c for c in seen_cmds if c[:3] == ["nmcli", "connection", "add"])
    assert "802-11-wireless.mode" in add_cmd
    assert "ap" in add_cmd
    assert "ipv4.method" in add_cmd
    assert "shared" in add_cmd
    assert "10.42.0.1/24" in add_cmd
    assert "wpa-psk" in add_cmd
    assert "hotspotpw" in add_cmd

    ok, err = backend.connect_wifi("HomeNet", "mywifipw")
    assert (ok, err) == (True, "")
    assert not cfg.dnsmasq_conf_path.exists()
    assert [
        "nmcli",
        "connection",
        "add",
        "type",
        "wifi",
        "ifname",
        "wlan0",
        "con-name",
        "HomeNet",
        "autoconnect",
        "no",
        "ssid",
        "HomeNet",
        "ipv4.method",
        "auto",
        "ipv6.method",
        "auto",
        "wifi-sec.key-mgmt",
        "wpa-psk",
        "wifi-sec.psk",
        "mywifipw",
    ] in seen_cmds
    assert [
        "nmcli",
        "--wait",
        "25",
        "connection",
        "up",
        "id",
        "HomeNet",
        "ifname",
        "wlan0",
    ] in seen_cmds
    assert [
        "nmcli",
        "connection",
        "modify",
        "id",
        "HomeNet",
        "connection.autoconnect",
        "yes",
    ] in seen_cmds

    backend.stop_hotspot()  # Idempotent when dnsmasq file already removed.


def test_nmcli_connect_wifi_returns_human_error_without_leaking_password(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    seen_cmds: list[list[str]] = []

    def runner(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        seen_cmds.append(list(cmd))
        if "wifi" in cmd and "list" in cmd:
            return CommandResult(0, "HomeNet:75:WPA2\n", "")
        if cmd[:5] == ["nmcli", "--wait", "25", "connection", "up"]:
            return CommandResult(4, "", "Error: Secrets were required, but not provided.")
        return CommandResult(0, "", "")

    backend = NmcliBackend(
        cfg,
        runner=runner,
        sleep=lambda _s: None,
        dhcp_wait_attempts=1,
        dhcp_wait_s=0.0,
        ready_wait_s=0.0,
        scan_retry_s=0.0,
    )
    ok, err = backend.connect_wifi("HomeNet", "top-secret-pw")
    assert ok is False
    assert "rejected" in err.lower()
    assert "top-secret-pw" not in err
    assert ["nmcli", "connection", "delete", "id", "HomeNet"] in seen_cmds


def test_nmcli_scan_wifi_waits_for_radio_ready_and_retries_empty_initial_scan(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    seen_cmds: list[list[str]] = []
    sleeps: list[float] = []
    status_calls = 0
    list_calls = 0

    def runner(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        nonlocal status_calls, list_calls
        seen_cmds.append(list(cmd))
        if cmd[-2:] == ["device", "status"]:
            status_calls += 1
            state = "unavailable" if status_calls < 3 else "disconnected"
            return CommandResult(0, f"wlan0:{state}\n", "")
        if "wifi" in cmd and "list" in cmd:
            list_calls += 1
            if list_calls < 3:
                # Exit 0 with empty stdout while wpa_supplicant is still sweeping channels.
                return CommandResult(0, "", "")
            return CommandResult(0, "ShopWiFi:84:WPA2\nGuest:55:--\n", "")
        return CommandResult(0, "", "")

    backend = NmcliBackend(
        cfg,
        runner=runner,
        sleep=sleeps.append,
        ready_wait_attempts=5,
        ready_wait_s=0.25,
        scan_retry_attempts=4,
        scan_retry_s=0.5,
    )
    networks = backend.scan_wifi()
    assert networks == [
        ScannedNetwork(ssid="ShopWiFi", signal=84, security="WPA2"),
        ScannedNetwork(ssid="Guest", signal=55, security=""),
    ]
    assert ["rfkill", "unblock", "wifi"] in seen_cmds
    assert ["nmcli", "radio", "wifi", "on"] in seen_cmds
    assert ["nmcli", "device", "wifi", "rescan", "ifname", "wlan0"] in seen_cmds
    assert sleeps == [0.25, 0.25, 0.5, 0.5]


def test_nmcli_wrong_password_cleans_profile_so_right_password_succeeds(tmp_path: Path) -> None:
    """Reproduces entering a wrong Wi-Fi password first and then retrying with the right one."""
    cfg = _make_config(tmp_path)
    # Seed a stale pre-existing profile for the same SSID under a different connection name.
    profiles: dict[str, dict[str, str]] = {
        "uuid-stale": {
            "type": "802-11-wireless",
            "name": "netplan-wlan0-HomeNet",
            "ssid": "HomeNet",
            "mode": "infrastructure",
            "key_mgmt": "wpa-psk",
            "psk": "old-bad-pw",
            "autoconnect": "yes",
        },
        "uuid-eth": {
            "type": "802-3-ethernet",
            "name": "Wired connection 1",
            "ssid": "",
            "mode": "",
            "key_mgmt": "",
            "psk": "",
            "autoconnect": "yes",
        },
    }
    next_uuid = 1
    connected_ip = ""

    def runner(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        nonlocal next_uuid, connected_ip
        if cmd[:2] == ["nmcli", "-t"] and cmd[-2:] == ["device", "status"]:
            return CommandResult(0, "wlan0:disconnected\n", "")
        if "wifi" in cmd and "list" in cmd:
            return CommandResult(0, "HomeNet:88:WPA2 WPA3\n", "")
        if cmd[:6] == ["nmcli", "-t", "-e", "yes", "-f", "UUID,TYPE,NAME"]:
            lines = [f"{u}:{p['type']}:{p['name']}" for u, p in profiles.items()]
            return CommandResult(0, "\n".join(lines) + ("\n" if lines else ""), "")
        if cmd[:6] == [
            "nmcli",
            "-t",
            "-e",
            "yes",
            "-f",
            "802-11-wireless.mode,802-11-wireless.ssid",
        ] and cmd[6:8] == ["connection", "show"]:
            ref = cmd[8]
            prof = profiles.get(ref) or next(
                (p for p in profiles.values() if p["name"] == ref), None
            )
            if prof is None:
                return CommandResult(10, "", "Error: unknown connection")
            return CommandResult(
                0,
                f"802-11-wireless.mode:{prof['mode']}\n802-11-wireless.ssid:{prof['ssid']}\n",
                "",
            )
        if cmd[:4] == ["nmcli", "connection", "delete", "uuid"]:
            profiles.pop(cmd[4], None)
            return CommandResult(0, "", "")
        if cmd[:4] == ["nmcli", "connection", "delete", "id"]:
            for u, p in list(profiles.items()):
                if p["name"] == cmd[4]:
                    profiles.pop(u, None)
            return CommandResult(0, "", "")
        if cmd[:3] == ["nmcli", "connection", "add"]:
            args = dict(zip(cmd[3::2], cmd[4::2], strict=False))
            uuid = f"uuid-{next_uuid}"
            next_uuid += 1
            profiles[uuid] = {
                "type": "802-11-wireless",
                "name": args["con-name"],
                "ssid": args["ssid"],
                "mode": args.get("802-11-wireless.mode", "infrastructure"),
                "key_mgmt": args.get("wifi-sec.key-mgmt", ""),
                "psk": args.get("wifi-sec.psk", ""),
                "autoconnect": args.get("autoconnect", "yes"),
            }
            return CommandResult(0, "", "")
        if cmd[:5] == ["nmcli", "--wait", "25", "connection", "up"]:
            name = cmd[6]
            matching = [p for p in profiles.values() if p["name"] == name]
            # Fail like real NM if duplicate profiles exist or key-mgmt missing.
            if len(matching) != 1 or matching[0]["key_mgmt"] != "wpa-psk":
                return CommandResult(
                    4, "", "Error: 802-11-wireless-security.key-mgmt: property is missing."
                )
            if matching[0]["psk"] != "right-pass":
                return CommandResult(
                    4,
                    "",
                    "Error: Connection activation failed: Secrets were required, but not provided.",
                )
            connected_ip = "192.168.1.55"
            return CommandResult(0, "Connection successfully activated\n", "")
        if cmd[:4] == ["nmcli", "connection", "modify", "id"]:
            name, key, val = cmd[4], cmd[5], cmd[6]
            for p in profiles.values():
                if p["name"] == name and key == "connection.autoconnect":
                    p["autoconnect"] = val
            return CommandResult(0, "", "")
        if cmd[:2] == ["nmcli", "-t"] and cmd[-3:] == ["device", "show", "wlan0"]:
            return CommandResult(
                0, f"IP4.ADDRESS[1]:{connected_ip}/24\n" if connected_ip else "", ""
            )
        return CommandResult(0, "", "")

    backend = NmcliBackend(
        cfg,
        runner=runner,
        sleep=lambda _s: None,
        dhcp_wait_attempts=2,
        dhcp_wait_s=0.0,
        ready_wait_s=0.0,
        scan_retry_s=0.0,
    )

    # Attempt 1: wrong password fails cleanly and deletes both the stale and failed profiles.
    ok1, err1 = backend.connect_wifi("HomeNet", "wrong-pass")
    assert ok1 is False
    assert "password was rejected" in err1.lower()
    assert [p["name"] for p in profiles.values()] == ["Wired connection 1"]

    # Attempt 2: right password creates one clean profile, connects, and enables autoconnect.
    ok2, err2 = backend.connect_wifi("HomeNet", "right-pass")
    assert (ok2, err2) == (True, "")
    wifi_profiles = [p for p in profiles.values() if p["type"] == "802-11-wireless"]
    assert len(wifi_profiles) == 1
    assert wifi_profiles[0]["ssid"] == "HomeNet"
    assert wifi_profiles[0]["key_mgmt"] == "wpa-psk"
    assert wifi_profiles[0]["psk"] == "right-pass"
    assert wifi_profiles[0]["autoconnect"] == "yes"


def test_nmcli_connect_wifi_key_mgmt_modes_dhcp_cleanup_and_error_messages(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)

    # Key-mgmt selection helper.
    assert _choose_key_mgmt("WPA3") == "sae"
    assert _choose_key_mgmt("SAE") == "sae"
    assert _choose_key_mgmt("WPA2 WPA3") == "wpa-psk"
    assert _choose_key_mgmt("WPA2") == "wpa-psk"
    assert _choose_key_mgmt("") == "wpa-psk"

    # Property-missing error must NOT be misreported as a wrong Wi-Fi password.
    missing_msg = _humanize_nmcli_error(
        "Error: 802-11-wireless-security.key-mgmt: property is missing.", "HomeNet"
    )
    assert "password was rejected" not in missing_msg.lower()
    assert "property is missing" in missing_msg.lower()

    # Case A: WPA3-only AP uses wifi-sec.key-mgmt sae.
    cmds_wpa3: list[list[str]] = []

    def runner_wpa3(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        cmds_wpa3.append(list(cmd))
        if "wifi" in cmd and "list" in cmd:
            return CommandResult(0, "OnlyWPA3:77:WPA3\n", "")
        if cmd[:2] == ["nmcli", "-t"] and cmd[-3:] == ["device", "show", "wlan0"]:
            return CommandResult(0, "IP4.ADDRESS[1]:192.168.1.77/24\n", "")
        return CommandResult(0, "", "")

    ok, err = NmcliBackend(
        cfg,
        runner=runner_wpa3,
        sleep=lambda _s: None,
        dhcp_wait_attempts=1,
        dhcp_wait_s=0.0,
        ready_wait_s=0.0,
        scan_retry_s=0.0,
    ).connect_wifi("OnlyWPA3", "wpa3-pass")
    assert (ok, err) == (True, "")
    add_wpa3 = next(c for c in cmds_wpa3 if c[:3] == ["nmcli", "connection", "add"])
    assert "sae" in add_wpa3
    assert "wpa-psk" not in add_wpa3

    # Case B: Open network omits wifi-sec.* completely.
    cmds_open: list[list[str]] = []

    def runner_open(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        cmds_open.append(list(cmd))
        if "wifi" in cmd and "list" in cmd:
            return CommandResult(0, "CafeOpen:70:--\n", "")
        if cmd[:2] == ["nmcli", "-t"] and cmd[-3:] == ["device", "show", "wlan0"]:
            return CommandResult(0, "IP4.ADDRESS[1]:10.0.0.15/24\n", "")
        return CommandResult(0, "", "")

    ok, err = NmcliBackend(
        cfg,
        runner=runner_open,
        sleep=lambda _s: None,
        dhcp_wait_attempts=1,
        dhcp_wait_s=0.0,
        ready_wait_s=0.0,
        scan_retry_s=0.0,
    ).connect_wifi("CafeOpen", "")
    assert (ok, err) == (True, "")
    add_open = next(c for c in cmds_open if c[:3] == ["nmcli", "connection", "add"])
    assert "wifi-sec.key-mgmt" not in add_open
    assert "wifi-sec.psk" not in add_open

    # Case C: Hidden WPA3-only network (not in scan) retries once with sae after wpa-psk fails.
    cmds_hidden: list[list[str]] = []
    up_calls = 0

    def runner_hidden(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        nonlocal up_calls
        cmds_hidden.append(list(cmd))
        if cmd[:5] == ["nmcli", "--wait", "25", "connection", "up"]:
            up_calls += 1
            if up_calls == 1:
                return CommandResult(4, "", "Error: Connection activation failed.")
            return CommandResult(0, "", "")
        if cmd[:2] == ["nmcli", "-t"] and cmd[-3:] == ["device", "show", "wlan0"]:
            return CommandResult(0, "IP4.ADDRESS[1]:192.168.1.88/24\n", "")
        return CommandResult(0, "", "")

    ok, err = NmcliBackend(
        cfg,
        runner=runner_hidden,
        sleep=lambda _s: None,
        dhcp_wait_attempts=1,
        dhcp_wait_s=0.0,
        ready_wait_s=0.0,
        scan_retry_attempts=0,
        scan_retry_s=0.0,
    ).connect_wifi("HiddenWPA3", "hidden-secret")
    assert (ok, err) == (True, "")
    assert [
        "nmcli",
        "connection",
        "modify",
        "id",
        "HiddenWPA3",
        "wifi-sec.key-mgmt",
        "sae",
    ] in cmds_hidden

    # Case D: DHCP timeout cleans up the profile and returns a clear IPv4 error.
    cmds_dhcp: list[list[str]] = []

    def runner_dhcp(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        cmds_dhcp.append(list(cmd))
        if "wifi" in cmd and "list" in cmd:
            return CommandResult(0, "SlowDHCP:80:WPA2\n", "")
        return CommandResult(0, "", "")

    ok, err = NmcliBackend(
        cfg,
        runner=runner_dhcp,
        sleep=lambda _s: None,
        dhcp_wait_attempts=2,
        dhcp_wait_s=0.0,
        ready_wait_s=0.0,
        scan_retry_s=0.0,
    ).connect_wifi("SlowDHCP", "some-password")
    assert ok is False
    assert "ipv4" in err.lower()
    assert ["nmcli", "connection", "delete", "id", "SlowDHCP"] in cmds_dhcp


def test_nmcli_ensure_web_started_respects_enabled_and_active_state(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    seen: list[list[str]] = []

    def runner_enabled_inactive(
        cmd: Sequence[str], _stdin: str | None, _timeout: float
    ) -> CommandResult:
        seen.append(list(cmd))
        if "is-enabled" in cmd:
            return CommandResult(0, "", "")
        if "is-active" in cmd:
            return CommandResult(3, "", "")
        return CommandResult(0, "", "")

    NmcliBackend(cfg, runner=runner_enabled_inactive).ensure_web_started()
    assert ["systemctl", "start", "laser-web.service"] in seen

    seen.clear()

    def runner_disabled(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        seen.append(list(cmd))
        return CommandResult(1, "", "")

    NmcliBackend(cfg, runner=runner_disabled).ensure_web_started()
    assert not any("start" in c for c in seen)


# --------------------------------------------------------------- WebdAuthBackend tests


def _write_web_db(path: Path, rows: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


def test_webd_auth_backend_reads_state_and_enforces_no_overwrite_invariant(tmp_path: Path) -> None:
    state_dir = tmp_path / "web-state"
    web_toml = tmp_path / "web.toml"
    web_toml.write_text(f'state_dir = "{state_dir.as_posix()}"\n', encoding="utf-8")

    invocations: list[tuple[list[str], str | None]] = []

    def runner(cmd: Sequence[str], stdin: str | None, _timeout: float) -> CommandResult:
        invocations.append((list(cmd), stdin))
        return CommandResult(0, "ok\n", "")

    auth = WebdAuthBackend(
        web_toml, "laserweb", python_exe="/usr/bin/python3", runner=runner, is_root=lambda: True
    )

    # Missing DB -> unconfigured.
    assert auth.is_configured() is False

    # Unconfigured -> clear-password allowed, drops privileges via runuser.
    ok, err = auth.configure("none")
    assert (ok, err) == (True, "")
    cmd, stdin = invocations[-1]
    assert cmd[:4] == ["runuser", "-u", "laserweb", "--"]
    assert cmd[-4:] == ["laserstation.webd", "--config", str(web_toml), "clear-password"]
    assert stdin is None

    # Unconfigured -> set-password pipes password on stdin.
    ok2, err2 = auth.configure("password", "studio-secret")
    assert (ok2, err2) == (True, "")
    cmd2, stdin2 = invocations[-1]
    assert cmd2[-1] == "set-password"
    assert stdin2 == "studio-secret\n"

    # Once web.db has password_hash, legacy password, or auth_mode='none', configure MUST refuse!
    for meta_rows in (
        [("password_hash", "scrypt$1$2$3$aa$bb")],
        [("password", "scrypt$1$2$3$aa$bb")],
        [("auth_mode", "none")],
    ):
        db = state_dir / "web.db"
        if db.exists():
            db.unlink()
        _write_web_db(db, meta_rows)
        assert auth.is_configured() is True
        invocations.clear()
        ok_none, _ = auth.configure("none")
        ok_pw, _ = auth.configure("password", "attacker-password")
        assert ok_none is False
        assert ok_pw is False
        assert invocations == []

    # Corrupt DB fails closed (treated as configured).
    (state_dir / "web.db").write_bytes(b"not-a-sqlite-database")
    assert auth.is_configured() is True


# --------------------------------------------------------------- NetsetupDaemon tests


def test_daemon_connected_on_boot_writes_status_and_starts_web(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    net = FakeNetwork()
    net.connection = ActiveConnection(
        connection="wifi", interface="wlan0", ip4="192.168.1.42", ssid="ShopWiFi"
    )
    auth = FakeAuth(configured=False)
    clock = FakeClock()
    events: list[str] = []

    daemon = NetsetupDaemon(
        cfg,
        network=net,
        auth=auth,
        clock=clock,
        now_iso=lambda: "2026-12-10T12:00:00Z",
        portal_factory=lambda _app: FakePortalHandle(events),
        connect_delay_s=0.0,
    )
    daemon.step()

    assert daemon.state == "connected"
    assert events == []
    assert ("ensure_web_started",) in net.calls
    assert not any(c[0] == "start_hotspot" for c in net.calls)

    doc = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    assert doc == {
        "version": 1,
        "mode": "connected",
        "ssid": "ShopWiFi",
        "hotspot_password": "",
        "portal_ip": "10.42.0.1",
        "portal_url": "http://10.42.0.1",
        "wifi_qr": "",
        "hostname": "laser-pi",
        "lan_url": "http://laser-pi.local",
        "ip4": "192.168.1.42",
        "connection": "wifi",
        "interface": "wlan0",
        "updated_at": "2026-12-10T12:00:00Z",
    }


def test_daemon_boot_grace_and_hotspot_entry_and_ethernet_auto_exit(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, boot_grace_s=20.0)
    net = FakeNetwork()
    auth = FakeAuth(configured=False)
    clock = FakeClock(100.0)
    events: list[str] = []

    daemon = NetsetupDaemon(
        cfg,
        network=net,
        auth=auth,
        clock=clock,
        now_iso=lambda: "2026-12-10T12:00:20Z",
        portal_factory=lambda _app: FakePortalHandle(events),
        connect_delay_s=0.0,
    )

    daemon.step()
    assert daemon.state == "starting"
    assert not cfg.status_path.exists()

    clock.advance(19.9)
    daemon.step()
    assert daemon.state == "starting"

    clock.advance(0.1)
    daemon.step()
    assert daemon.state == "hotspot"
    assert events == ["portal_start"]
    assert ("scan_wifi",) in net.calls
    assert ("start_hotspot", "B4-Laser-Setup", "", "10.42.0.1") in net.calls

    doc = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    assert doc == {
        "version": 1,
        "mode": "hotspot",
        "ssid": "B4-Laser-Setup",
        "hotspot_password": "",
        "portal_ip": "10.42.0.1",
        "portal_url": "http://10.42.0.1",
        "wifi_qr": "WIFI:S:B4-Laser-Setup;T:nopass;;",
        "hostname": "laser-pi",
        "lan_url": "http://laser-pi.local",
        "ip4": None,
        "connection": None,
        "interface": "wlan0",
        "updated_at": "2026-12-10T12:00:20Z",
    }

    # Plugging in Ethernet exits hotspot automatically.
    net.connection = ActiveConnection(
        connection="ethernet", interface="eth0", ip4="192.168.1.50", ssid=""
    )
    daemon.step()
    assert daemon.state == "connected"
    assert events == ["portal_start", "portal_stop"]
    assert ("stop_hotspot",) in net.calls
    assert ("ensure_web_started",) in net.calls
    doc2 = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    assert doc2["mode"] == "connected"
    assert doc2["connection"] == "ethernet"
    assert doc2["ssid"] == ""
    assert doc2["ip4"] == "192.168.1.50"
    assert doc2["wifi_qr"] == ""


def test_daemon_disconnect_grace_recovers_or_enters_hotspot(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, disconnect_grace_s=45.0)
    net = FakeNetwork()
    net.connection = ActiveConnection(
        connection="wifi", interface="wlan0", ip4="192.168.1.42", ssid="ShopWiFi"
    )
    auth = FakeAuth(configured=True)
    clock = FakeClock(500.0)
    events: list[str] = []

    daemon = NetsetupDaemon(
        cfg,
        network=net,
        auth=auth,
        clock=clock,
        portal_factory=lambda _app: FakePortalHandle(events),
        connect_delay_s=0.0,
    )
    daemon.step()
    assert daemon.state == "connected"

    # Brief drop recovers before disconnect_grace_s -> no hotspot.
    net.connection = None
    daemon.step()
    assert daemon.state == "disconnected_grace"
    clock.advance(30.0)
    net.connection = ActiveConnection(
        connection="wifi", interface="wlan0", ip4="192.168.1.42", ssid="ShopWiFi"
    )
    daemon.step()
    assert daemon.state == "connected"
    assert events == []

    # Sustained drop past 45s -> opens hotspot.
    net.connection = None
    daemon.step()
    assert daemon.state == "disconnected_grace"
    clock.advance(44.0)
    daemon.step()
    assert daemon.state == "disconnected_grace"
    clock.advance(1.0)
    daemon.step()
    assert daemon.state == "hotspot"
    assert events == ["portal_start"]


def test_daemon_connect_applies_auth_when_unconfigured_and_recovers_on_failure(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, boot_grace_s=0.0)
    net = FakeNetwork()
    auth = FakeAuth(configured=False)
    clock = FakeClock()
    events: list[str] = []

    daemon = NetsetupDaemon(
        cfg,
        network=net,
        auth=auth,
        clock=clock,
        portal_factory=lambda _app: FakePortalHandle(events),
        connect_delay_s=0.0,
    )
    daemon.step()
    assert daemon.state == "hotspot"

    # First attempt fails Wi-Fi (wrong password): Studio Access MUST NOT be locked yet!
    net.connect_result = (False, "Wi-Fi password was rejected for ShopWiFi.")
    assert daemon.queue_connect(
        ConnectRequest(
            ssid="ShopWiFi",
            wifi_password="wrong",
            auth_mode="password",
            studio_password="studio-pass-1",
        )
    )
    daemon.step()
    assert auth.calls == []
    assert auth.configured is False
    assert daemon.state == "hotspot"
    assert daemon.last_error == "Wi-Fi password was rejected for ShopWiFi."
    assert events == ["portal_start", "portal_stop", "portal_start"]

    # Second attempt succeeds Wi-Fi: now Studio Access is applied and locked.
    net.connect_result = (True, "")
    assert daemon.queue_connect(
        ConnectRequest(
            ssid="ShopWiFi",
            wifi_password="right-password",
            auth_mode="password",
            studio_password="studio-pass-1",
        )
    )
    daemon.step()
    assert auth.calls == [("password", "studio-pass-1")]
    assert auth.configured is True
    assert daemon.state == "connected"
    assert daemon.last_error == ""
    assert ("ensure_web_started",) in net.calls
    doc = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    assert doc["mode"] == "connected"
    assert doc["ssid"] == "ShopWiFi"
    assert doc["ip4"] == "192.168.1.42"

    # Once configured, a subsequent connect request cannot overwrite Studio Access.
    assert daemon.queue_connect(
        ConnectRequest(
            ssid="OtherWiFi",
            wifi_password="other-password",
            auth_mode="none",
            studio_password="",
        )
    )
    daemon.step()
    assert auth.calls == [("password", "studio-pass-1")]
    assert daemon.state == "connected"


def test_daemon_shutdown_cleans_up_hotspot_and_portal(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, boot_grace_s=0.0)
    net = FakeNetwork()
    auth = FakeAuth(configured=True)
    events: list[str] = []

    daemon = NetsetupDaemon(
        cfg,
        network=net,
        auth=auth,
        clock=FakeClock(),
        portal_factory=lambda _app: FakePortalHandle(events),
        connect_delay_s=0.0,
    )
    daemon.step()
    assert daemon.state == "hotspot"

    daemon.shutdown()
    assert events == ["portal_start", "portal_stop"]
    assert ("stop_hotspot",) in net.calls


def test_end_to_end_http_portal_connect_wakes_daemon_and_transitions_to_connected(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, boot_grace_s=0.0, poll_s=10.0)
    net = FakeNetwork()
    auth = FakeAuth(configured=False)
    created_portals: list[PortalServerHandle] = []

    def make_portal(app: PortalApp) -> PortalServerHandle:
        handle = PortalServerHandle(app, bind_host="127.0.0.1", port=0)
        created_portals.append(handle)
        return handle

    daemon = NetsetupDaemon(
        cfg,
        network=net,
        auth=auth,
        portal_factory=make_portal,
        connect_delay_s=0.0,
    )
    thread = threading.Thread(target=daemon.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while daemon.state != "hotspot" or not created_portals:
            assert time.monotonic() < deadline
            time.sleep(0.02)

        port = created_portals[0].server_port
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            body = json.dumps(
                {"ssid": "HomeWiFi", "password": "secret", "auth_mode": "none"}
            ).encode("utf-8")
            conn.request(
                "POST",
                "/api/connect",
                body=body,
                headers={"X-Netsetup": "1", "Content-Length": str(len(body))},
            )
            resp = conn.getresponse()
            assert resp.status == 202
            assert json.loads(resp.read().decode("utf-8")) == {
                "ok": True,
                "ssid": "HomeWiFi",
                "lan_url": "http://laser-pi.local",
            }
        finally:
            conn.close()

        deadline = time.monotonic() + 5.0
        while daemon.state != "connected":
            assert time.monotonic() < deadline
            time.sleep(0.02)

        assert ("prepare_radio",) in net.calls
        assert auth.calls == [("none", "")]
        assert ("connect_wifi", "HomeWiFi", "secret") in net.calls
        doc = json.loads(cfg.status_path.read_text(encoding="utf-8"))
        assert doc["mode"] == "connected"
        assert doc["ssid"] == "HomeWiFi"
    finally:
        daemon.request_stop()
        thread.join(timeout=5.0)
        assert not thread.is_alive()


def test_write_status_file_creates_parent_and_replaces_atomically(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "status.json"
    write_status_file(target, {"version": 1, "mode": "hotspot"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1, "mode": "hotspot"}
    write_status_file(target, {"version": 1, "mode": "connected"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1, "mode": "connected"}


def test_nmcli_scan_wifi_falls_back_to_cached_list_when_rescan_fails(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)

    def runner(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        if "--rescan" in cmd:
            mode = cmd[cmd.index("--rescan") + 1]
            if mode == "yes":
                return CommandResult(8, "", "Error: Scanning not allowed while AP active.")
            if mode == "no":
                return CommandResult(0, "CachedNet:64:WPA2\n", "")
        return CommandResult(0, "", "")

    networks = NmcliBackend(cfg, runner=runner).scan_wifi()
    assert networks == [ScannedNetwork(ssid="CachedNet", signal=64, security="WPA2")]


def test_daemon_auth_failure_forgets_wifi_and_restarts_hotspot(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, boot_grace_s=0.0)
    net = FakeNetwork()
    auth = FakeAuth(configured=False)
    auth.configure_result = (False, "Could not write web.db.")
    events: list[str] = []

    daemon = NetsetupDaemon(
        cfg,
        network=net,
        auth=auth,
        clock=FakeClock(),
        portal_factory=lambda _app: FakePortalHandle(events),
        connect_delay_s=0.0,
    )
    daemon.step()
    assert daemon.state == "hotspot"

    assert daemon.queue_connect(
        ConnectRequest(
            ssid="ShopWiFi",
            wifi_password="pw",
            auth_mode="password",
            studio_password="goodpassword",
        )
    )
    daemon.step()
    assert daemon.state == "hotspot"
    assert daemon.last_error == "Could not write web.db."
    assert ("connect_wifi", "ShopWiFi", "pw") in net.calls
    assert ("forget_wifi_ssid", "ShopWiFi") in net.calls
    assert events == ["portal_start", "portal_stop", "portal_start"]


def test_cli_returns_config_error_exit_on_missing_explicit_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = netsetup_main(["--config", str(tmp_path / "missing.toml")])
    assert code == CONFIG_ERROR_EXIT
    captured = capsys.readouterr()
    assert "does not exist" in captured.err


def test_nmcli_forget_all_wifi_deletes_only_wifi_and_neutralizes_cloud_init(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    cfg.dnsmasq_conf_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.dnsmasq_conf_path.write_text("address=/#/10.42.0.1\n", encoding="utf-8")
    cloud_dir = tmp_path / "cloud"
    cloud_dir.mkdir()
    netplan_file = tmp_path / "50-cloud-init.yaml"
    netplan_file.write_text(
        "network:\n"
        "  version: 2\n"
        "  wifis:\n"
        "    wlan0:\n"
        "      access-points:\n"
        "        Home:\n"
        "          password: pw\n",
        encoding="utf-8",
    )

    seen: list[list[str]] = []

    def runner(cmd: Sequence[str], _stdin: str | None, _timeout: float) -> CommandResult:
        seen.append(list(cmd))
        if cmd[:6] == ["nmcli", "-t", "-e", "yes", "-f", "UUID,TYPE,NAME"]:
            return CommandResult(
                0,
                "1111:802-3-ethernet:Wired connection 1\n"
                "2222:802-11-wireless:netplan-wlan0-HomeWiFi\n"
                "3333:802-11-wireless:laser-setup-ap\n"
                "4444:loopback:lo\n",
                "",
            )
        return CommandResult(0, "", "")

    removed = NmcliBackend(cfg, runner=runner).forget_all_wifi(
        cloud_dir=cloud_dir, netplan_file=netplan_file
    )
    assert removed == ["netplan-wlan0-HomeWiFi", "laser-setup-ap"]
    assert ["nmcli", "connection", "delete", "uuid", "2222"] in seen
    assert ["nmcli", "connection", "delete", "uuid", "3333"] in seen
    assert ["nmcli", "connection", "delete", "uuid", "1111"] not in seen
    assert ["nmcli", "connection", "delete", "uuid", "4444"] not in seen
    assert not cfg.dnsmasq_conf_path.exists()
    assert (cloud_dir / "cloud-init.disabled").is_file()
    rewritten = netplan_file.read_text(encoding="utf-8")
    assert "wifis:" not in rewritten
    assert "renderer: NetworkManager" in rewritten
    assert ["netplan", "generate"] in seen


def test_cli_forget_wifi_with_reset_studio_access_resets_web_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from laserstation.netsetup import __main__ as netsetup_cli  # noqa: PLC0415
    from laserstation.spool import Spool  # noqa: PLC0415
    from laserstation.web.store import WebStore  # noqa: PLC0415

    spool = tmp_path / "spool"
    Spool(spool).ensure_layout()
    state_dir = tmp_path / "web-state"
    state_dir.mkdir()
    web_toml = tmp_path / "web.toml"
    web_toml.write_text(
        f'listen = "127.0.0.1"\nport = 8080\nrequire_password = true\n'
        f"spool_dir = {json.dumps(str(spool))}\n"
        f"run_status = {json.dumps(str(tmp_path / 'status.json'))}\n"
        f"state_dir = {json.dumps(str(state_dir))}\n",
        encoding="utf-8",
    )
    store = WebStore(state_dir / "web.db")
    try:
        store.set_passwordless()
        assert store.auth_mode() == "none"
    finally:
        store.close()

    net_toml = tmp_path / "netsetup.toml"
    net_toml.write_text(
        f'hotspot_ssid = "B4-Laser-Setup"\n'
        f"status_path = {json.dumps(str(tmp_path / 'net-status.json'))}\n"
        f"dnsmasq_conf_path = {json.dumps(str(tmp_path / 'captive.conf'))}\n"
        f"web_config = {json.dumps(str(web_toml))}\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        NmcliBackend,
        "forget_all_wifi",
        lambda self, **_kw: ["netplan-wlan0-Home"],
    )
    code = netsetup_cli.main(["--config", str(net_toml), "forget-wifi", "--reset-studio-access"])
    assert code == 0
    out = capsys.readouterr().out
    assert "Studio access reset" in out
    assert "netplan-wlan0-Home" in out
    assert "B4-Laser-Setup" in out

    check = WebStore(state_dir / "web.db")
    try:
        assert check.auth_mode() == "unconfigured"
    finally:
        check.close()
