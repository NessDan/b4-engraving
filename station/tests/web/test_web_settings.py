"""The web page's own configuration, ``web.toml``."""

from __future__ import annotations

from pathlib import Path

import pytest

import laserstation
from laserstation.errors import ConfigError
from laserstation.web.settings import (
    WebConfig,
    load_web_config,
    station_config_path,
    web_config_from_dict,
)

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "web.example.toml"


def test_an_empty_file_gives_the_defaults() -> None:
    config = web_config_from_dict({}, source="web.toml")
    assert config == WebConfig()
    assert config.listen == "127.0.0.1"
    assert config.port == 8080
    assert config.require_password is True
    assert config.allowed_hosts == ()
    assert config.spool_dir == Path("/var/spool/laser-station")
    assert config.run_status == Path("/run/laser-station/status.json")
    assert config.netsetup_status == Path("/run/laser-netsetup/status.json")
    assert config.station_config == Path("/etc/laser-station/station.toml")
    assert config.state_dir == Path("/var/lib/laser-web")


def test_the_shipped_example_loads() -> None:
    config = load_web_config(EXAMPLE)
    assert config.listen == "127.0.0.1"
    assert config.require_password is True


def test_unknown_keys_are_ignored() -> None:
    assert web_config_from_dict({"future_setting": True}, source="web.toml") == WebConfig()


@pytest.mark.parametrize("port", [0, 65536, True, "80", 80.0])
def test_a_port_outside_1_to_65535_is_refused(port: object) -> None:
    with pytest.raises(ConfigError, match="port"):
        web_config_from_dict({"port": port}, source="web.toml")


@pytest.mark.parametrize("listen", ["laser-pi.local", "", "300.1.1.1", 5])
def test_listen_must_be_an_ip_address(listen: object) -> None:
    with pytest.raises(ConfigError, match="listen"):
        web_config_from_dict({"listen": listen}, source="web.toml")


@pytest.mark.parametrize("listen", ["127.0.0.1", "::1", "0.0.0.0", "::", "192.168.1.50"])
def test_require_password_false_is_allowed_on_any_listen_address(listen: str) -> None:
    config = web_config_from_dict({"listen": listen, "require_password": False}, source="web.toml")
    assert config.listen == listen
    assert config.require_password is False


def test_require_password_must_be_boolean() -> None:
    with pytest.raises(ConfigError, match="require_password"):
        web_config_from_dict({"require_password": "false"}, source="web.toml")


def test_netsetup_status_accepts_absolute_path_and_refuses_relative() -> None:
    config = web_config_from_dict(
        {"netsetup_status": "/tmp/netsetup-status.json"}, source="web.toml"
    )
    assert config.netsetup_status == Path("/tmp/netsetup-status.json")
    with pytest.raises(ConfigError, match="netsetup_status"):
        web_config_from_dict({"netsetup_status": "status.json"}, source="web.toml")


def test_allowed_hosts_are_host_names() -> None:
    config = web_config_from_dict({"allowed_hosts": ["Laser.Home.Arpa"]}, source="web.toml")
    assert config.allowed_hosts == ("laser.home.arpa",)
    with pytest.raises(ConfigError, match="allowed_hosts"):
        web_config_from_dict({"allowed_hosts": ["bad host/"]}, source="web.toml")


def test_folders_must_be_absolute() -> None:
    with pytest.raises(ConfigError, match="spool_dir"):
        web_config_from_dict({"spool_dir": "spool"}, source="web.toml")


def test_a_missing_file_is_one_sentence(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="does not exist"):
        load_web_config(tmp_path / "web.toml")


def test_systemds_copy_of_the_station_file_wins_when_it_is_there(tmp_path: Path) -> None:
    config = WebConfig(station_config=tmp_path / "station.toml")
    assert station_config_path(config, {}) == tmp_path / "station.toml"
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    environ = {"CREDENTIALS_DIRECTORY": str(credentials)}
    assert station_config_path(config, environ) == tmp_path / "station.toml"
    (credentials / "station.toml").write_text("", encoding="utf-8")
    assert station_config_path(config, environ) == credentials / "station.toml"
