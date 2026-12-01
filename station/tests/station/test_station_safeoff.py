"""laserstation.safeoff: the controller put in its safe state after the station stops.

The contract is station.md ("Services", safeoff) as the task restates it: in simulated mode,
or with no controller present (sysfs), it does nothing and exits 0. Otherwise it opens the
controller through SafeLink (which sends the safe state first), closes it (the exit
sequence), and exits 0 unless that failed. It never sends anything that could emit, and it
finishes within 10 s whatever happens.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

import laserstation
from laserstation import safeoff, stationd
from laserstation.config import StationConfig, station_config_from_dict
from laserstation.errors import ControllerNotFound
from laserstation.lmc import dialect
from laserstation.lmc import opcodes as op
from laserstation.lmc.packets import iter_packet
from laserstation.lmc.simlmc import SimClock, SimLmc
from laserstation.safeoff import safe_off
from laserstation.tools import doctor

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"


def document(**changes: Any) -> dict[str, Any]:
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    data.update(changes)
    return data


def commissioned(run_dir: Path | None = None) -> dict[str, Any]:
    """A commissioned hardware configuration. Tests that reach the controller give it a run
    folder of their own: safeoff takes the station's lock there, and the shipped
    /run/laser-station may be the real station's on the Pi."""
    data = document(
        mode="hardware",
        commissioned=True,
        mark_button="covered",
        replays_by_itself="no",
        allow_no_correction=True,
    )
    if run_dir is not None:
        data["run_dir"] = str(run_dir)
    controller = data["controller"]
    controller["pedal_bit"] = 15
    controller["pedal_pressed_level"] = 0
    controller["idle_input_word"] = 0xFFFA
    controller["board_serial"] = [
        0,
        7,
        6,
        0,
    ]  # the reply words of GetSerialNo, as SafeLink reads them
    return data


def config_of(data: dict[str, Any]) -> StationConfig:
    return station_config_from_dict(data, source="test.toml")


class Transports:
    """Counts the transports safeoff asks for; hands out the one given."""

    def __init__(self, transport: object = None) -> None:
        self.transport = transport
        self.made = 0

    def __call__(self) -> object:
        self.made += 1
        if self.transport is None:
            pytest.fail("safeoff reached for the controller")
        return self.transport


def emission_capable(sim: SimLmc) -> list[str]:
    found = []
    for record in sim.records:
        commands = (
            [(record.opcode, record.data)] if record.kind == "single" else iter_packet(record.data)
        )
        for opcode, params in commands:
            kind = op.classify(opcode, params)
            if kind.emission_capable or kind.never:
                found.append(kind.name)
    return found


def test_in_simulated_mode_it_does_nothing() -> None:
    transports = Transports()

    code = safe_off(config_of(document()), present=lambda: True, make_transport=transports)

    assert code == 0
    assert transports.made == 0


def test_before_commissioning_it_never_opens_the_controller() -> None:
    transports = Transports()

    code = safe_off(
        config_of(document(mode="hardware")), present=lambda: True, make_transport=transports
    )

    assert code == 0
    assert transports.made == 0


def test_with_no_controller_present_it_does_nothing() -> None:
    transports = Transports()

    code = safe_off(config_of(commissioned()), present=lambda: False, make_transport=transports)

    assert code == 0
    assert transports.made == 0


def test_it_sends_the_safe_state_first_then_the_exit_sequence_and_nothing_that_can_emit(
    tmp_path: Path,
) -> None:
    clock = SimClock()
    sim = SimLmc(clock)  # by default the board starts with the oscillator and outputs on
    config = config_of(commissioned(tmp_path))

    code = safe_off(
        config,
        present=lambda: True,
        make_transport=Transports(sim),
        clock=clock.now,
        sleep=clock.sleep,
    )

    assert code == 0
    singles = [(r.opcode, *r.data) for r in sim.records if r.kind == "single"]
    safe = [tuple(c) + (0,) * (6 - len(c)) for c in dialect.safe_state(config.controller)]
    assert singles[: len(safe)] == safe
    assert emission_capable(sim) == []
    assert sim.mo_on is False
    assert sim.port_word == 0
    assert sim.memory_can_emit is False
    assert sim.is_open is False


def test_a_controller_with_another_serial_is_refused(tmp_path: Path) -> None:
    clock = SimClock()
    sim = SimLmc(clock)
    data = commissioned(tmp_path)
    data["controller"]["board_serial"] = [0, 1, 2, 0]

    code = safe_off(
        config_of(data),
        present=lambda: True,
        make_transport=Transports(sim),
        clock=clock.now,
        sleep=clock.sleep,
    )

    assert code == 1
    assert emission_capable(sim) == []


def test_a_controller_that_left_between_looking_and_opening_is_nothing_to_do(
    tmp_path: Path,
) -> None:
    def gone() -> object:
        raise ControllerNotFound("No laser controller is on USB.")

    code = safe_off(config_of(commissioned(tmp_path)), present=lambda: True, make_transport=gone)

    assert code == 0


@pytest.mark.parametrize("holder", ["station", "doctor"])
def test_while_another_process_holds_the_station_lock_it_leaves_the_controller_alone(
    tmp_path: Path, holder: str
) -> None:
    """The station service or a doctor command holds the controller (and the lock in the run
    folder): opening it again would put the safe state, init and the harmless list into the
    middle of their session."""
    transports = Transports()
    config = config_of(commissioned(tmp_path))

    if holder == "station":
        lock = stationd.take_lock(tmp_path)
        assert lock is not None
        try:
            code = safe_off(config, present=lambda: True, make_transport=transports)
        finally:
            lock.release()
    else:
        with doctor.hold_station_lock(tmp_path):
            code = safe_off(config, present=lambda: True, make_transport=transports)

    assert code == 0
    assert transports.made == 0


def test_it_uses_the_same_lock_file_as_the_station_and_the_doctor() -> None:
    assert safeoff.LOCK_NAME == stationd.LOCK_NAME == doctor.LOCK_NAME


def test_it_holds_the_station_lock_while_it_works(tmp_path: Path) -> None:
    """So no station or doctor command can start in the middle of it."""
    clock = SimClock()
    sim = SimLmc(clock)
    seen: list[bool] = []

    def transport() -> SimLmc:
        seen.append(doctor.station_lock_held(tmp_path))
        return sim

    code = safe_off(
        config_of(commissioned(tmp_path)),
        present=lambda: True,
        make_transport=transport,
        clock=clock.now,
        sleep=clock.sleep,
    )

    assert code == 0
    assert seen == [True]
    assert doctor.station_lock_held(tmp_path) is False


class HangingTransport:
    """A transport whose first write never returns."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def write(self, data: bytes) -> None:
        self.release.wait(60)

    def read(self) -> bytes:
        return b"\x00" * 8


def test_it_gives_up_in_time_whatever_the_controller_does(tmp_path: Path) -> None:
    transport = HangingTransport()
    began = time.monotonic()
    try:
        code = safe_off(
            config_of(commissioned(tmp_path)),
            present=lambda: True,
            make_transport=Transports(transport),
            limit_s=0.5,
        )
    finally:
        transport.release.set()

    assert code == 1
    assert time.monotonic() - began < 2.0


def run_module(config_path: Path) -> tuple[subprocess.CompletedProcess[str], float]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(laserstation.__file__).resolve().parents[1])
    began = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-m", "laserstation.safeoff", "--config", str(config_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    return result, time.monotonic() - began


def test_as_a_program_in_simulated_mode_it_exits_0_within_ten_seconds() -> None:
    result, took = run_module(EXAMPLE)

    assert result.returncode == 0, result.stdout + result.stderr
    assert took < 10.0


def test_as_a_program_with_a_bad_configuration_it_says_so_in_one_sentence(tmp_path: Path) -> None:
    config_path = tmp_path / "station.toml"
    config_path.write_text('mode = "simulated"\n', encoding="utf-8")

    result, _ = run_module(config_path)

    assert result.returncode == 2
    assert len(result.stderr.splitlines()) == 1
