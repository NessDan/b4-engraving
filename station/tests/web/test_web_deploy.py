"""The deploy scripts install the web page on the Pi: its own user, unit and settings.

The scripts are POSIX sh, run as root on the Pi, so these tests read them as text, as
``test_web_unit.py`` reads the unit. The ``web.toml`` that ``bootstrap.sh`` makes from the
example is also loaded with the page's own reader, so the Pi's file is one the page accepts.
"""

from __future__ import annotations

import ipaddress
import itertools
import re
import shlex
from pathlib import Path

import pytest

import laserstation
from laserstation.netsetup.config import load_netsetup_config
from laserstation.web.settings import load_web_config

ROOT = Path(laserstation.__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
EXAMPLE = ROOT / "station" / "config" / "web.example.toml"
NETSETUP_EXAMPLE = ROOT / "station" / "config" / "netsetup.example.toml"
NETSETUP_UNIT = DEPLOY / "laser-netsetup.service"
# Not in a release (deploy.ps1 packs station/src, config, tests, pyproject.toml and deploy).
REQUIREMENTS_DEV = ROOT / "station" / "requirements-dev.txt"


def commands(name: str) -> list[str]:
    """The script's command lines: continuations joined, spaces squeezed, comments left out."""
    text = DEPLOY.joinpath(name).read_text(encoding="utf-8").replace("\\\n", " ")
    lines = []
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def index_of(lines: list[str], wanted: str) -> int:
    """The index of the one line that starts with ``wanted``."""
    found = [i for i, line in enumerate(lines) if line.startswith(wanted)]
    assert len(found) == 1, f"expected one line starting {wanted!r}, found {len(found)}"
    return found[0]


# bootstrap.sh


def test_bootstrap_makes_the_page_its_own_system_user_that_cannot_log_in() -> None:
    lines = commands("bootstrap.sh")
    made = lines[index_of(lines, "id laserweb >/dev/null 2>&1 || useradd ")]
    assert made.endswith(" laserweb")
    assert "--system" in made.split()
    assert "--shell /usr/sbin/nologin" in made
    assert "--no-create-home" in made.split()


def test_bootstrap_gives_the_page_the_spool_group_and_no_other() -> None:
    """usermod -G without -a sets the whole list, so a group added by hand (a device group,
    laser, sudo, disk) is taken away again at the next run."""
    lines = commands("bootstrap.sh")
    assert "usermod -G laserspool laserweb" in lines
    for line in lines:
        if line.startswith(("usermod", "gpasswd")) and "laserweb" in line:
            assert line == "usermod -G laserspool laserweb", line


def test_bootstrap_installs_the_pages_unit_and_enables_it_only_when_it_is_new() -> None:
    """Switched off with systemctl disable or mask, the page stays off when bootstrap.sh
    runs again: a masked unit is not overwritten, and only a new one is enabled."""
    lines = commands("bootstrap.sh")
    assert "web_unit=/etc/systemd/system/laser-web.service" in lines
    masked = index_of(lines, 'if [ "$(readlink "$web_unit" 2>/dev/null || true)" = /dev/null ]')
    assert lines[masked + 1 : masked + 6] == [
        "web_unit_state=masked",
        'elif [ -e "$web_unit" ]; then',
        "web_unit_state=known",
        "else",
        "web_unit_state=new",
    ]
    installed = index_of(lines, 'install -m 0644 "$here/laser-web.service" ')
    assert lines[installed] == 'install -m 0644 "$here/laser-web.service" "$web_unit"'
    assert lines[installed - 1] == 'if [ "$web_unit_state" != masked ]; then'
    enabled = index_of(lines, "systemctl enable laser-web.service")
    assert lines[enabled - 1] == 'if [ "$web_unit_state" = new ]; then'
    assert installed < index_of(lines, "systemctl daemon-reload") < enabled
    told = lines[index_of(lines, 'echo " The web page (laser-web): ')]
    assert "$(systemctl is-enabled laser-web.service 2>/dev/null || true)" in told


def test_bootstrap_installs_debian_packages_without_upgrading_the_ones_there() -> None:
    """A commissioned station keeps the library versions it was proven on."""
    lines = commands("bootstrap.sh")
    assert "--no-upgrade" in lines[index_of(lines, "apt-get install ")].split()


def pi_requirements() -> list[list[str]]:
    """Each requirement in deploy/requirements-pi.txt as its words, continuations joined."""
    text = (DEPLOY / "requirements-pi.txt").read_text(encoding="utf-8").replace("\\\n", " ")
    return [line.split() for line in text.splitlines() if line and not line.startswith("#")]


def test_the_pi_takes_svgelements_new_enough_and_only_by_its_hash() -> None:
    """Debian 13 has svgelements 1.7.2, older than normalize accepts, so the Pi takes it from
    PyPI, at 1.9.6 or later, and only the file whose hash is recorded."""
    wanted = pi_requirements()
    assert [words[0].partition("==")[0] for words in wanted] == ["svgelements"]
    version = wanted[0][0].partition("==")[2]
    assert tuple(int(n) for n in version.split(".")) >= (1, 9, 6)
    for words in wanted:
        assert len(words) > 1
        assert all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", w) for w in words[1:]), words


@pytest.mark.skipif(
    not REQUIREMENTS_DEV.is_file(), reason="a release on the Pi carries no requirements-dev.txt"
)
def test_the_pi_takes_the_svgelements_version_the_pc_tests_with() -> None:
    pinned = re.findall(r"(?m)^svgelements==(\S+)$", REQUIREMENTS_DEV.read_text(encoding="utf-8"))
    assert len(pinned) == 1
    assert [words[0] for words in pi_requirements()] == [f"svgelements=={pinned[0]}"]


def test_bootstrap_installs_the_pis_python_packages_by_hash_and_carries_on_if_it_cannot() -> None:
    """Only wheels (no setup.py runs as root), nothing unhashed, nothing pulled in; a PyPI
    outage is reported and leaves the rest of the bootstrap to finish."""
    lines = commands("bootstrap.sh")
    assert "python3-pip" in lines[index_of(lines, "apt-get install ")].split()
    pip = index_of(lines, "if ! python3 -m pip install ")
    words = lines[pip].split()
    for flag in ("--require-hashes", "--no-deps", "--only-binary=:all:", "--break-system-packages"):
        assert flag in words
    assert lines[pip].endswith(' -r "$here/requirements-pi.txt"; then')
    assert lines[pip + 1].startswith('echo " WARNING: ')
    assert lines[pip + 1].endswith(">&2")
    assert lines[pip + 2] == "fi"


def test_bootstrap_keeps_a_web_toml_that_is_already_there() -> None:
    lines = commands("bootstrap.sh")
    kept = index_of(lines, "if [ -e /etc/laser-station/web.toml ]; then")
    assert lines[kept + 1].startswith('echo " Kept the existing /etc/laser-station/web.toml.')
    assert lines[kept + 2].startswith("elif ")


def test_bootstrap_gives_the_web_toml_to_root_readable_by_the_page_only() -> None:
    lines = commands("bootstrap.sh")
    written = lines[index_of(lines, "install -m 0640 -o root -g laserweb ")]
    assert written.endswith(" /etc/laser-station/web.toml")
    # The group must exist before the file is given to it.
    assert index_of(lines, "id laserweb ") < index_of(lines, "install -m 0640 -o root -g laserweb ")


def test_the_pis_web_toml_opens_the_page_to_the_home_network_on_port_80(tmp_path: Path) -> None:
    """What bootstrap.sh writes: the example with its two lines changed by the script's own
    sed expressions, read back with the page's reader."""
    text = " ".join(commands("bootstrap.sh"))
    changes = re.findall(r"-e 's/\^(\w+) = \.\*/(\w+ = [^/']*)/'", text)
    assert sorted(key for key, _ in changes) == ["listen", "port"]
    example = EXAMPLE.read_text(encoding="utf-8")
    for key, new in changes:
        line = re.compile(rf"(?m)^{key} = .*$")
        assert len(line.findall(example)) == 1, f"the example must have one {key} line"
        example = line.sub(new, example)
    written = tmp_path / "web.toml"
    written.write_text(example, encoding="utf-8")

    config = load_web_config(written)

    assert (config.listen, config.port) == ("::", 80)
    assert config.require_password is True
    assert config.spool_dir.as_posix() == "/var/spool/laser-station"
    assert config.run_status.as_posix() == "/run/laser-station/status.json"
    assert config.state_dir.as_posix() == "/var/lib/laser-web"


# install.sh


def test_install_checks_that_the_page_and_its_converter_import() -> None:
    lines = commands("install.sh")
    prefix = 'PYTHONPATH="$dest.tmp/src" PYTHONDONTWRITEBYTECODE=1 python3 -c "import '
    imported = lines[index_of(lines, prefix)].removeprefix(prefix).rstrip('"').split(", ")
    assert "laserstation.webd" in imported
    assert "laserstation.web.child" in imported


def test_install_restarts_the_page_after_the_station_only_when_it_is_enabled() -> None:
    """A Pi without the page (before bootstrap.sh) is never asked to restart a unit it lacks,
    and the page restarts after the station."""
    lines = commands("install.sh")
    guard = index_of(lines, "if systemctl is-enabled --quiet laser-web.service 2>/dev/null; then")
    restart = lines[guard + 1]
    assert restart.startswith("systemctl restart laser-web.service || echo ")
    assert restart.endswith(">&2")
    assert lines[guard + 2] == "fi"
    assert index_of(lines, "systemctl restart laser-station.service") < guard
    assert [line for line in lines if line.startswith("systemctl restart laser-web")] == [restart]


def test_install_says_whether_the_page_came_up_without_failing_the_release() -> None:
    lines = commands("install.sh")
    report = index_of(
        lines,
        "if systemctl is-enabled --quiet laser-web.service 2>/dev/null && systemctl is-active ",
    )
    assert index_of(lines, "sleep 4") < report
    assert not any(line.startswith("exit") for line in lines[report : report + 6])


def test_install_warns_when_the_converters_library_is_missing_or_too_old() -> None:
    """Checked by version, as the tests do: Debian's own svgelements imports but is too old.
    A warning only: the station's release never waits on the page."""
    lines = commands("install.sh")
    warn = index_of(
        lines,
        "if systemctl is-enabled --quiet laser-web.service 2>/dev/null && ! "
        "PYTHONDONTWRITEBYTECODE=1 python3 -c ",
    )
    assert "svgelements" in lines[warn]
    assert "(1, 9, 6)" in lines[warn]
    assert lines[warn + 1].startswith('echo "WARNING: ')
    assert lines[warn + 1].endswith(">&2")
    assert lines[warn + 2] == "fi"


# check-sandbox.sh

UNIT = DEPLOY / "laser-web.service"
# The unit's settings the check's block does not take: what systemd-run itself does (the
# command, its restarts, the unit's ordering), and StateDirectory, which would make
# /var/lib/laser-web, while the check changes nothing.
NOT_IN_THE_CHECK = {
    "Description",
    "After",
    "Wants",
    "ConditionPathExists",
    "StartLimitIntervalSec",
    "Type",
    "Environment",
    "StateDirectory",
    "StateDirectoryMode",
    "ExecStart",
    "Restart",
    "RestartSec",
    "WantedBy",
}


def unit_settings() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for raw in UNIT.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith(("#", "[")):
            key, _, value = line.partition("=")
            found.setdefault(key, []).append(value)
    return found


def page_block() -> tuple[dict[str, str], list[str]]:
    """The web page's block in check-sandbox.sh: what it gives systemd-run, and its probes."""
    lines = commands("check-sandbox.sh")
    heading = index_of(lines, 'echo "== As the web page service runs')
    run = heading + 1
    assert lines[run].startswith("systemd-run ")
    words = shlex.split(lines[run].split(" python3 - <<", 1)[0])
    properties = {}
    for flag, setting in itertools.pairwise(words):
        if flag == "-p":
            key, _, value = setting.partition("=")
            assert key not in properties, f"{key} is given twice"
            properties[key] = value
    end = lines.index("EOF", run)
    return properties, lines[run + 1 : end]


def test_check_sandbox_runs_the_pages_block_with_exactly_the_units_settings() -> None:
    properties, _ = page_block()
    unit = unit_settings()
    expected = {key: values for key, values in unit.items() if key not in NOT_IN_THE_CHECK}
    assert sorted(properties) == sorted(expected)
    for key, value in properties.items():
        assert expected[key] == [value], key


def test_the_pages_address_list_is_in_prefixes_that_systemd_run_takes() -> None:
    """systemd-run refuses the unit file's names (localhost, link-local) with "Failed to parse
    IP address prefix" (seen on the Pi, 2026-11-28), so the list is written as prefixes."""
    properties, _ = page_block()
    for word in properties["IPAddressAllow"].split():
        ipaddress.ip_network(word)


def test_check_sandbox_proves_what_the_page_needs() -> None:
    _, probes = page_block()
    works = set(re.findall(r'must_work\("([^"]+)"', "\n".join(probes)))
    assert {
        "write the spool",
        "read the station's status",
        "bind a privileged port, as port 80 needs",
        "read its own copy of station.toml",
        "load the converter's library, svgelements 1.9.6 or later",
    } <= works


def test_check_sandbox_proves_what_the_page_must_not_have() -> None:
    _, probes = page_block()
    text = "\n".join(probes)
    fails = set(re.findall(r'must_fail\("([^"]+)"', text))
    assert {
        "see the station's database folder",
        "see USB devices",
        "open the GPIO chip",
        "open the screen's SPI device /dev/spidev0.0",
        "read station.toml directly",
    } <= fails
    # Refused by the address filter itself, not by a missing route.
    assert re.search(r'must_be_refused\("send outside the home network"', text)


def test_every_python_check_in_check_sandbox_compiles() -> None:
    text = DEPLOY.joinpath("check-sandbox.sh").read_text(encoding="utf-8")
    blocks = re.findall(r"python3 - <<'EOF'\n(.*?)\nEOF\n", text, flags=re.DOTALL)
    assert len(blocks) == 2
    for number, block in enumerate(blocks, start=1):
        compile(block, f"check-sandbox.sh block {number}", "exec")


# laser-netsetup


def test_netsetup_unit_orders_with_networkmanager_and_web_and_creates_runtime_dir() -> None:
    found: dict[str, list[str]] = {}
    for raw in NETSETUP_UNIT.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith(("#", "[")):
            key, _, value = line.partition("=")
            found.setdefault(key, []).append(value)

    assert found["After"] == ["NetworkManager.service"]
    assert found["Wants"] == ["NetworkManager.service"]
    assert found["Before"] == ["laser-web.service"]
    assert found["RuntimeDirectory"] == ["laser-netsetup"]
    assert found["RuntimeDirectoryMode"] == ["0755"]
    assert found["ExecStart"] == [
        "/usr/bin/python3 -m laserstation.netsetup --config /etc/laser-station/netsetup.toml"
    ]
    inaccessible = " ".join(found.get("InaccessiblePaths", []))
    assert "-/var/lib/laser-station" in inaccessible
    assert "-/dev/bus/usb" in inaccessible


def test_bootstrap_installs_dnsmasq_netsetup_unit_and_example_config() -> None:
    lines = commands("bootstrap.sh")
    assert "dnsmasq-base" in lines[index_of(lines, "apt-get install ")].split()
    assert "netsetup_unit=/etc/systemd/system/laser-netsetup.service" in lines
    masked = index_of(
        lines, 'if [ "$(readlink "$netsetup_unit" 2>/dev/null || true)" = /dev/null ]'
    )
    assert lines[masked + 1 : masked + 6] == [
        "netsetup_unit_state=masked",
        'elif [ -e "$netsetup_unit" ]; then',
        "netsetup_unit_state=known",
        "else",
        "netsetup_unit_state=new",
    ]
    installed = index_of(lines, 'install -m 0644 "$here/laser-netsetup.service" ')
    assert lines[installed] == 'install -m 0644 "$here/laser-netsetup.service" "$netsetup_unit"'
    assert lines[installed - 1] == 'if [ "$netsetup_unit_state" != masked ]; then'
    enabled = index_of(lines, "systemctl enable laser-netsetup.service")
    assert lines[enabled - 1] == 'if [ "$netsetup_unit_state" = new ]; then'
    assert installed < index_of(lines, "systemctl daemon-reload") < enabled

    kept = index_of(lines, "if [ -e /etc/laser-station/netsetup.toml ]; then")
    assert lines[kept + 1].startswith('echo " Kept the existing /etc/laser-station/netsetup.toml.')
    assert lines[kept + 2].startswith("elif ")
    cfg = load_netsetup_config(NETSETUP_EXAMPLE)
    assert cfg.hotspot_ssid == "B4-Laser-Setup"
    assert cfg.status_path.as_posix() == "/run/laser-netsetup/status.json"


def test_install_imports_and_restarts_netsetup_when_enabled() -> None:
    lines = commands("install.sh")
    prefix = 'PYTHONPATH="$dest.tmp/src" PYTHONDONTWRITEBYTECODE=1 python3 -c "import '
    imported = lines[index_of(lines, prefix)].removeprefix(prefix).rstrip('"').split(", ")
    assert "laserstation.netsetup" in imported

    web_guard = index_of(
        lines, "if systemctl is-enabled --quiet laser-web.service 2>/dev/null; then"
    )
    net_guard = index_of(
        lines, "if systemctl is-enabled --quiet laser-netsetup.service 2>/dev/null; then"
    )
    assert web_guard < net_guard
    restart = lines[net_guard + 1]
    assert restart.startswith("systemctl restart laser-netsetup.service || echo ")
    assert restart.endswith(">&2")
    assert lines[net_guard + 2] == "fi"

    report = index_of(
        lines,
        "if systemctl is-enabled --quiet laser-netsetup.service 2>/dev/null "
        "&& systemctl is-active ",
    )
    assert index_of(lines, "sleep 4") < report
    assert not any(line.startswith("exit") for line in lines[report : report + 6])


def test_pi_image_builder_and_github_workflow_exist_with_lf_endings() -> None:
    builder = DEPLOY / "build-image.sh"
    workflow = ROOT / ".github" / "workflows" / "build-pi-image.yml"
    assert builder.is_file()
    assert workflow.is_file()
    builder_bytes = builder.read_bytes()
    workflow_bytes = workflow.read_bytes()
    assert b"\r\n" not in builder_bytes
    assert b"\r\n" not in workflow_bytes
    builder_text = builder_bytes.decode("utf-8")
    workflow_text = workflow_bytes.decode("utf-8")
    assert "deploy/bootstrap.sh" in builder_text
    assert "deploy/install.sh" in builder_text
    assert "dtparam=spi=on" in builder_text
    assert "cfg80211.ieee80211_regdom=US" in builder_text
    assert "etc/modprobe.d/cfg80211.conf" in builder_text
    assert "B4-Laser-Setup" in builder_text
    assert "ubuntu-24.04-arm" in workflow_text
    assert "deploy/build-image.sh" in workflow_text
    assert "action-gh-release" in workflow_text
