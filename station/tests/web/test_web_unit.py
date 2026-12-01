"""The web page's systemd unit gives it the network and nothing of the laser.

bootstrap.sh installs it (``test_web_deploy.py``); this test keeps the unit's own settings
honest, as the station's own unit tests do for theirs.
"""

from __future__ import annotations

from pathlib import Path

import laserstation

UNIT = Path(laserstation.__file__).resolve().parents[3] / "deploy" / "laser-web.service"


def settings() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for raw in UNIT.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith(("#", "[")):
            key, _, value = line.partition("=")
            found.setdefault(key, []).append(value)
    return found


def test_it_runs_the_page_as_its_own_user_in_the_spool_group_only() -> None:
    unit = settings()
    assert unit["User"] == ["laserweb"]
    assert unit["Group"] == ["laserweb"]
    assert unit["SupplementaryGroups"] == ["laserspool"]
    assert unit["ExecStart"][0].endswith(
        "-m laserstation.webd --config /etc/laser-station/web.toml"
    )


def test_it_has_no_devices_and_cannot_see_the_journal() -> None:
    unit = settings()
    assert unit["PrivateDevices"] == ["yes"]
    assert unit["DevicePolicy"] == ["closed"]
    assert unit["ReadWritePaths"] == ["/var/spool/laser-station"]
    assert "-/var/lib/laser-station" in unit["InaccessiblePaths"][0].split()
    assert unit["NoNewPrivileges"] == ["yes"]
    assert unit["ProtectSystem"] == ["strict"]


def test_it_has_the_network_and_may_use_port_80_but_nothing_else() -> None:
    unit = settings()
    assert unit["RestrictAddressFamilies"] == ["AF_INET AF_INET6 AF_UNIX"]
    assert unit["AmbientCapabilities"] == ["CAP_NET_BIND_SERVICE"]
    assert unit["CapabilityBoundingSet"] == ["CAP_NET_BIND_SERVICE"]


def test_it_reads_a_private_copy_of_the_stations_settings() -> None:
    unit = settings()
    assert unit["LoadCredential"] == ["station.toml:/etc/laser-station/station.toml"]
    assert unit["StateDirectory"] == ["laser-web"]


def test_it_gives_way_to_the_station_for_memory_and_cpu() -> None:
    unit = settings()
    assert int(unit["OOMScoreAdjust"][0]) > 0
    assert unit["MemoryMax"][0].endswith("M")
    assert int(unit["Nice"][0]) > 0


def test_it_answers_the_home_network_only() -> None:
    """The proposal's "the LAN only": the kernel drops everything else, so a port forward or a
    public IPv6 address cannot expose the page. Tailscale's range is how it is used remotely."""
    unit = settings()
    assert unit["IPAddressDeny"] == ["any"]
    allowed = unit["IPAddressAllow"][0].split()
    for kept in (
        "127.0.0.0/8",  # localhost
        "::1/128",
        "169.254.0.0/16",  # link-local
        "fe80::/64",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
        "100.64.0.0/10",
    ):
        assert kept in allowed
