"""Tests for ``laserstation.netsetup.config`` and ``netsetup.example.toml``."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

import laserstation
from laserstation.errors import ConfigError
from laserstation.netsetup.config import (
    MAX_CONFIG_BYTES,
    NetsetupConfig,
    load_netsetup_config,
    netsetup_config_from_dict,
    wifi_qr_payload,
)

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "netsetup.example.toml"


def test_example_toml_loads_cleanly_with_expected_defaults() -> None:
    cfg = load_netsetup_config(EXAMPLE)
    assert cfg.hotspot_ssid == "B4-Laser-Setup"
    assert cfg.hotspot_password == ""
    assert cfg.portal_ip == "10.42.0.1"
    assert cfg.listen_port == 80
    assert cfg.wifi_interface == "wlan0"
    assert cfg.boot_grace_s == 20.0
    assert cfg.disconnect_grace_s == 45.0
    assert cfg.poll_s == 5.0
    assert cfg.country == "US"
    assert cfg.hostname != ""
    assert cfg.status_path.as_posix() == "/run/laser-netsetup/status.json"
    assert (
        cfg.dnsmasq_conf_path.as_posix()
        == "/etc/NetworkManager/dnsmasq-shared.d/laser-captive.conf"
    )
    assert cfg.web_service == "laser-web.service"
    assert cfg.web_config.as_posix() == "/etc/laser-station/web.toml"
    assert cfg.web_user == "laserweb"
    assert cfg.portal_url == "http://10.42.0.1"
    assert cfg.lan_url == f"http://{cfg.hostname}.local"


def test_missing_keys_take_defaults_and_unknown_keys_are_ignored(tmp_path: Path) -> None:
    path = tmp_path / "netsetup.toml"
    path.write_text('future_feature = "ignored"\nlisten_port = 8088\n', encoding="utf-8")

    cfg = load_netsetup_config(path)

    assert cfg.hotspot_ssid == "B4-Laser-Setup"
    assert cfg.listen_port == 8088
    assert cfg.portal_url == "http://10.42.0.1:8088"
    assert cfg.boot_grace_s == 20.0


def test_empty_hostname_defaults_to_short_system_hostname_or_laser_pi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "shop-pi.local")
    cfg = netsetup_config_from_dict({"hostname": ""}, source="test.toml")
    assert cfg.hostname == "shop-pi"
    assert cfg.lan_url == "http://shop-pi.local"

    monkeypatch.setattr(socket, "gethostname", lambda: "")
    fallback = netsetup_config_from_dict({}, source="test.toml")
    assert fallback.hostname == "laser-pi"
    assert fallback.lan_url == "http://laser-pi.local"

    explicit = netsetup_config_from_dict({"hostname": "b4-bench"}, source="test.toml")
    assert explicit.hostname == "b4-bench"
    assert explicit.lan_url == "http://b4-bench.local"


def test_wifi_qr_payload_open_wpa_and_escaping() -> None:
    assert wifi_qr_payload("B4-Laser-Setup") == "WIFI:S:B4-Laser-Setup;T:nopass;;"
    assert wifi_qr_payload("B4-Laser-Setup", "") == "WIFI:S:B4-Laser-Setup;T:nopass;;"
    assert (
        wifi_qr_payload("B4-Laser-Setup", "laser1234")
        == "WIFI:S:B4-Laser-Setup;T:WPA;P:laser1234;;"
    )
    assert (
        wifi_qr_payload('A\\B;C,D:E"F', 'p\\w;1,2:3"4')
        == 'WIFI:S:A\\\\B\\;C\\,D\\:E\\"F;T:WPA;P:p\\\\w\\;1\\,2\\:3\\"4;;'
    )


def test_hotspot_password_bounds_accept_empty_8_and_63_ascii() -> None:
    assert netsetup_config_from_dict({"hotspot_password": ""}, source="t").hotspot_password == ""
    assert (
        netsetup_config_from_dict({"hotspot_password": "12345678"}, source="t").hotspot_password
        == "12345678"
    )
    pw63 = "a" * 63
    assert (
        netsetup_config_from_dict({"hotspot_password": pw63}, source="t").hotspot_password == pw63
    )


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [
        ("hotspot_ssid", ""),
        ("hotspot_ssid", "x" * 33),
        ("hotspot_ssid", "é" * 17),  # 34 UTF-8 bytes
        ("hotspot_ssid", "bad\nssid"),
        ("hotspot_ssid", 123),
        ("hotspot_password", "short77"),
        ("hotspot_password", "a" * 64),
        ("hotspot_password", "pässword123"),
        ("hotspot_password", "bad\npassword"),
        ("hotspot_password", 12345678),
        ("portal_ip", "::1"),
        ("portal_ip", "not-an-ip"),
        ("portal_ip", "0.0.0.0"),
        ("portal_ip", "224.0.0.1"),
        ("portal_ip", 10),
        ("listen_port", 0),
        ("listen_port", 65536),
        ("listen_port", True),
        ("listen_port", "80"),
        ("wifi_interface", ""),
        ("wifi_interface", "-wlan0"),
        ("wifi_interface", "wlan 0"),
        ("wifi_interface", "a" * 16),
        ("boot_grace_s", -0.1),
        ("boot_grace_s", 300.1),
        ("boot_grace_s", True),
        ("boot_grace_s", float("nan")),
        ("disconnect_grace_s", -1),
        ("disconnect_grace_s", 601),
        ("disconnect_grace_s", False),
        ("poll_s", 0.4),
        ("poll_s", 60.1),
        ("poll_s", True),
        ("poll_s", float("inf")),
        ("country", "us"),
        ("country", "USA"),
        ("country", "12"),
        ("country", 1),
        ("hostname", "bad host"),
        ("hostname", "-leading"),
        ("hostname", 42),
        ("status_path", "relative/status.json"),
        ("status_path", "/run/bad\x00path"),
        ("dnsmasq_conf_path", "relative.conf"),
        ("web_config", "web.toml"),
        ("web_service", "-bad.service"),
        ("web_user", "ROOT"),
    ],
)
def test_invalid_values_raise_config_error_naming_the_key(key: str, bad_value: object) -> None:
    with pytest.raises(ConfigError) as exc_info:
        netsetup_config_from_dict({key: bad_value}, source="netsetup.toml")
    message = str(exc_info.value)
    assert key in message
    assert "netsetup.toml" in message
    assert "\n" not in message


def test_file_read_errors_raise_config_error(tmp_path: Path) -> None:
    missing = tmp_path / "missing.toml"
    with pytest.raises(ConfigError, match="does not exist"):
        load_netsetup_config(missing)

    oversized = tmp_path / "huge.toml"
    oversized.write_bytes(b"a" * (MAX_CONFIG_BYTES + 1))
    with pytest.raises(ConfigError, match="too large"):
        load_netsetup_config(oversized)

    bad_utf8 = tmp_path / "binary.toml"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ConfigError, match="UTF-8"):
        load_netsetup_config(bad_utf8)

    bad_toml = tmp_path / "broken.toml"
    bad_toml.write_text("listen_port = [unterminated", encoding="utf-8")
    with pytest.raises(ConfigError, match="valid TOML"):
        load_netsetup_config(bad_toml)


def test_default_dataclass_properties() -> None:
    cfg = NetsetupConfig(hostname="laser-pi")
    assert cfg.portal_url == "http://10.42.0.1"
    assert cfg.lan_url == "http://laser-pi.local"
