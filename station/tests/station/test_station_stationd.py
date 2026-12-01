"""laserstation.stationd and laserstation.sdnotify: the station service.

The contract is station.md ("Services") with station-addendum.md sections 1 (entry points,
systemd notifications, status.json) and 9 (the missing-journal marker). Most tests run the
service in this process with a stop event; two start it as a real process in simulated mode
and work it the way laserctl would, through the journal's command table.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import laserstation
import laserstation.stationd as stationd_module
from laserstation import commands
from laserstation.config import StationConfig, station_config_from_dict
from laserstation.errors import ControllerNotFound, StoreError
from laserstation.interlock import GateState
from laserstation.jobs.store import JobStore
from laserstation.laserloop import LoopSnapshot
from laserstation.lmc.link import LinkMode, boot_clock
from laserstation.model import ControllerSettings, FieldCalibration, JobState
from laserstation.sdnotify import Notifier
from laserstation.spool import Spool, SpoolJob, SpoolStatus
from laserstation.stationd import (
    FAILED_EXIT,
    JOURNAL_MISSING,
    LOCKED_EXIT,
    SimulatedLaser,
    Watchdog,
    build_laser,
    open_journal,
    run_station,
    take_lock,
    usb_link_maker,
)

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"
WINDOWS = os.name == "nt"
SMALL = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" '
    b'width="90mm" height="90mm" viewBox="0 0 90 90" data-engraving-profile="1">'
    b'<path d="M30 25 L40 25 L40 30 L30 30 Z"/></svg>\n'
)
LOG_LINE = r"(DEBUG|INFO|WARNING|ERROR|CRITICAL) [A-Za-z0-9_.]+: \S.*"


def document(tmp_path: Path, **changes: Any) -> dict[str, Any]:
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        data[key] = str(folder)
    data["materials"]["gold"]["calibrated"] = True
    data["indicator"]["kind"] = "none"
    data["display"]["kind"] = "none"
    data["gate"]["warmup_s"] = 1.0
    data.update(changes)
    return data


def make_config(tmp_path: Path, **changes: Any) -> StationConfig:
    config = station_config_from_dict(document(tmp_path, **changes), source="test.toml")
    Spool(config.spool_dir).ensure_layout()  # on the Pi, made at boot (tmpfiles)
    return config


def commissioned_document(tmp_path: Path) -> dict[str, Any]:
    """A complete, commissioned hardware configuration (the real laser's limits apply)."""
    data = document(tmp_path)
    data["gate"]["warmup_s"] = 60.0
    data.update(
        mode="hardware",
        commissioned=True,
        mark_button="covered",
        replays_by_itself="no",
        allow_no_correction=True,
    )
    controller = data["controller"]
    controller["pedal_bit"] = 14
    controller["pedal_pressed_level"] = 0
    controller["idle_input_word"] = 0xFFFA
    controller["board_serial"] = [0, 7, 6, 0]
    return data


def write_toml(path: Path, data: dict[str, Any]) -> None:
    """A small TOML writer for the example's shapes: tables, arrays of tables, values."""
    lines: list[str] = []

    def value(item: Any) -> str:
        if isinstance(item, bool):
            return "true" if item else "false"
        if isinstance(item, (int, float)):
            return repr(item)
        if isinstance(item, str):
            return json.dumps(item)
        return "[" + ", ".join(value(part) for part in item) + "]"

    def table(name: str, body: dict[str, Any]) -> None:
        plain = {
            k: v
            for k, v in body.items()
            if not isinstance(v, (dict, list)) or (isinstance(v, list) and _is_values(v))
        }
        if name:
            lines.append(f"[{name}]")
        lines.extend(f"{key} = {value(item)}" for key, item in plain.items())
        for key, item in body.items():
            if isinstance(item, dict):
                table(f"{name}.{key}" if name else key, item)
            elif isinstance(item, list) and not _is_values(item):
                for entry in item:
                    lines.append(f"[[{name}.{key}]]")
                    lines.extend(f"{k} = {value(v)}" for k, v in entry.items())

    table("", data)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _is_values(item: list[Any]) -> bool:
    return all(not isinstance(part, dict) for part in item)


class Recorder:
    """Stands in for systemd's notification socket."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def ready(self) -> bool:
        self.sent.append("READY=1")
        return True

    def watchdog(self) -> bool:
        self.sent.append("WATCHDOG=1")
        return True

    def stopping(self) -> bool:
        self.sent.append("STOPPING=1")
        return True


def run_in_thread(
    config: StationConfig, **kwargs: Any
) -> tuple[threading.Thread, threading.Event, dict[str, int]]:
    stop = threading.Event()
    result: dict[str, int] = {}

    def target() -> None:
        result["code"] = run_station(config, stop=stop, **kwargs)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, stop, result


def wait_for(condition: Callable[[], bool], seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the awaited moment never came"
        time.sleep(0.05)


def read_status(config: StationConfig) -> dict[str, Any] | None:
    try:
        return json.loads(config.status_path.read_text(encoding="ascii"))
    except (FileNotFoundError, PermissionError, json.JSONDecodeError):
        return None


# --------------------------------------------------------------------- sdnotify


def test_without_a_notify_socket_nothing_is_sent() -> None:
    notifier = Notifier({})

    assert notifier.enabled is False
    assert notifier.ready() is False
    assert notifier.watchdog() is False
    assert notifier.stopping() is False


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or WINDOWS, reason="needs Unix datagrams")
def test_each_notification_is_one_datagram_to_the_socket(tmp_path: Path) -> None:
    address = str(tmp_path / "notify")
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.bind(address)
    receiver.settimeout(2.0)
    try:
        notifier = Notifier({"NOTIFY_SOCKET": address})

        assert notifier.ready() is True
        assert notifier.watchdog() is True
        assert notifier.stopping() is True

        assert [receiver.recv(64) for _ in range(3)] == [b"READY=1", b"WATCHDOG=1", b"STOPPING=1"]
    finally:
        receiver.close()


def test_a_socket_that_cannot_be_reached_is_logged_and_never_raised(tmp_path: Path) -> None:
    notifier = Notifier({"NOTIFY_SOCKET": str(tmp_path / "nobody-listens")})

    assert notifier.ready() is False
    assert notifier.watchdog() is False


# -------------------------------------------------------------------- the lock


def test_the_lock_is_held_by_one_copy_only(tmp_path: Path) -> None:
    first = take_lock(tmp_path)
    assert first is not None

    assert take_lock(tmp_path) is None

    first.release()
    again = take_lock(tmp_path)
    assert again is not None
    again.release()


def test_a_second_copy_of_the_station_exits(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    held = take_lock(config.run_dir)
    assert held is not None
    try:
        code = run_station(config, stop=threading.Event(), notifier=Recorder())
    finally:
        held.release()

    assert code == LOCKED_EXIT


# --------------------------------------------------------------- the journal


def test_a_new_journal_leaves_a_marker_that_it_was_made(tmp_path: Path) -> None:
    config = make_config(tmp_path)

    store = open_journal(config)
    store.close()

    marker = config.journal_marker_path.read_text(encoding="ascii")
    assert config.journal_path.name in marker


def test_a_journal_that_disappeared_is_not_made_again(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    open_journal(config).close()
    for leftover in config.state_dir.glob("station.db*"):
        leftover.unlink()

    with pytest.raises(StoreError) as refused:
        open_journal(config)

    assert str(refused.value) == JOURNAL_MISSING
    assert not config.journal_path.exists()


def test_with_the_journal_missing_the_station_shows_why_and_never_runs_the_laser(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path)
    config.journal_marker_path.write_text("2026-11-16 station.db\n", encoding="ascii")
    opened: list[object] = []
    notifier = Recorder()

    thread, stop, result = run_in_thread(
        config,
        notifier=notifier,
        make_laser=lambda *args, **kwargs: opened.append(args) or pytest.fail("built the laser"),
    )
    wait_for(lambda: read_status(config) is not None)
    status = read_status(config)
    stop.set()
    thread.join(10)

    assert result["code"] == 0
    assert status is not None
    assert status["problem"] == "station_error"
    assert status["message"] == JOURNAL_MISSING
    assert not config.journal_path.exists()
    assert opened == []
    assert "READY=1" in notifier.sent


def test_a_journal_that_cannot_be_recovered_is_shown_and_the_service_stays_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Added after review (spool-net-store D1): a StoreError from ``recover_after_restart``
    (a full disk with jobs caught mid-way) crashed the service at every start, systemd
    restarted it every 3 s, and nothing ever said why."""
    config = make_config(tmp_path)
    sentence = "The job database could not be written."

    def full_disk(self: JobStore) -> list[object]:
        raise StoreError(sentence)

    monkeypatch.setattr(JobStore, "recover_after_restart", full_disk)
    opened: list[object] = []
    notifier = Recorder()

    thread, stop, result = run_in_thread(
        config,
        notifier=notifier,
        make_laser=lambda *args, **kwargs: opened.append(args) or pytest.fail("built the laser"),
    )
    wait_for(lambda: read_status(config) is not None)
    status = read_status(config)
    spool_status = Spool(config.spool_dir).read_status()
    stop.set()
    thread.join(10)

    assert "code" in result, "run_station raised"
    assert result["code"] == 0
    assert status is not None
    assert status["problem"] == "station_error"
    assert status["message"] == sentence
    assert opened == []
    assert "READY=1" in notifier.sent
    assert spool_status is not None
    assert spool_status.station["message"] == sentence


def test_while_a_journal_problem_is_shown_the_backend_gets_it_and_a_fresh_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Added after review (spool-net-store D2): the phone is the only screen, and it kept
    showing the last good status ("Switch the laser off and on...") and then nothing. The
    spool's status now carries the problem and is written again every 5 s; the old ``have``
    list is carried over unchanged, so the backend neither re-sends nor infers anything."""
    monkeypatch.setattr(stationd_module, "STATUS_EVERY_S", 0.2)
    config = make_config(tmp_path)
    spool = Spool(config.spool_dir)
    spool.write_status(
        SpoolStatus(
            station={
                "id": config.station_id,
                "version": "0.1.0",
                "mode": "not_armed",
                "message": "Switch the laser off and on to arm the waiting job.",
                "problem": None,
                "current_job": {"job_id": "j1", "attempt": 1},
                "last_outcome": None,
                "laser_connected": True,
                "queue_length": 1,
            },
            have=(("j1", 1, "ready"),),
            written_at="2026-11-16T10:00:00Z",
        )
    )
    config.journal_marker_path.write_text("2026-11-16 station.db\n", encoding="ascii")

    thread, stop, result = run_in_thread(config, notifier=Recorder())

    def shown() -> bool:
        current = spool.read_status()
        return current is not None and current.station["message"] == JOURNAL_MISSING

    wait_for(shown)
    first = spool.read_status()
    assert first is not None
    wait_for(lambda: (spool.read_status() or first).written_at != first.written_at, 10.0)
    later = spool.read_status()
    stop.set()
    thread.join(10)

    assert result["code"] == 0
    assert first.station["problem"] == "station_error"
    assert first.station["mode"] == "fault"
    assert first.station["laser_connected"] is False
    assert first.have == (("j1", 1, "ready"),)
    assert later is not None
    assert later.station["message"] == JOURNAL_MISSING
    assert later.have == (("j1", 1, "ready"),)


# ------------------------------------------------- hardware, not commissioned


class UntouchableUsb:
    """A USB module that fails the test the moment anything looks at it."""

    def __init__(self) -> None:
        object.__setattr__(self, "touched", [])

    def __getattr__(self, name: str) -> Any:
        self.touched.append(name)
        raise AssertionError(f"the USB module was touched: {name}")


def test_hardware_mode_before_commissioning_never_opens_the_controller(tmp_path: Path) -> None:
    # Changed after review (interlock D8): hardware mode refuses a warm-up under 60 s, so
    # the shortened warm-up of ``document`` is put back. Nothing here waits for it.
    data = document(tmp_path, mode="hardware")
    data["gate"]["warmup_s"] = 60.0
    config = station_config_from_dict(data, source="test.toml")
    Spool(config.spool_dir).ensure_layout()
    sysfs = tmp_path / "sysfs"
    device = sysfs / "1-1.3"
    device.mkdir(parents=True)
    (device / "idVendor").write_text("9588\n", encoding="ascii")
    (device / "idProduct").write_text("9899\n", encoding="ascii")
    usb = UntouchableUsb()

    thread, stop, result = run_in_thread(
        config, notifier=Recorder(), usb_core=usb, sysfs_root=sysfs
    )
    wait_for(lambda: (read_status(config) or {}).get("mode") == "not_commissioned")
    time.sleep(2.5)  # more than two presence checks
    status = read_status(config)
    stop.set()
    thread.join(10)

    assert result["code"] == 0
    assert usb.touched == []
    assert status is not None
    assert status["problem"] == "not_commissioned"
    assert status["laser_connected"] is False


# ------------------------------------------------------------ the watchdog


class StubLoop:
    def __init__(self, heartbeat: float | None) -> None:
        self.snapshot = LoopSnapshot(
            heartbeat=heartbeat,
            gate_state=GateState.OFFLINE,
            fault_kind=None,
            job_digest=None,
            deadline=None,
            seconds_left=None,
            link_mode=LinkMode.CLOSED,
            progress=None,
            warmup_left_s=None,
            stopped=False,
        )
        self.stop_asked = 0

    def request_stop(self) -> None:
        self.stop_asked += 1


class StubThread:
    def __init__(self, alive: bool = True) -> None:
        self.alive = alive

    def is_alive(self) -> bool:
        return self.alive


class StubStation:
    def __init__(self, heartbeat: float) -> None:
        self.heartbeat = heartbeat


def watchdog(loop: StubLoop, thread: StubThread, station: StubStation, now: float) -> Watchdog:
    return Watchdog(
        loop=loop,  # type: ignore[arg-type]
        thread=thread,  # type: ignore[arg-type]
        station=station,  # type: ignore[arg-type]
        clock=lambda: now,
        sleep=lambda seconds: None,
        exit_now=lambda code: None,
    )


def test_both_loops_moving_is_healthy() -> None:
    assert watchdog(StubLoop(98.0), StubThread(), StubStation(99.0), 100.0).check() is None


@pytest.mark.parametrize(
    ("loop", "thread", "station", "words"),
    [
        (StubLoop(90.0), StubThread(), StubStation(99.0), "laser"),
        (StubLoop(99.0), StubThread(alive=False), StubStation(99.0), "laser"),
        (StubLoop(99.0), StubThread(), StubStation(90.0), "supervisor"),
    ],
)
def test_a_thread_that_dies_or_stalls_for_five_seconds_is_noticed(
    loop: StubLoop, thread: StubThread, station: StubStation, words: str
) -> None:
    reason = watchdog(loop, thread, station, 100.0).check()

    assert reason is not None
    assert words in reason


def test_a_stall_stops_the_laser_waits_a_second_and_exits_with_an_error() -> None:
    loop = StubLoop(90.0)
    slept: list[float] = []
    exits: list[int] = []
    dog = Watchdog(
        loop=loop,  # type: ignore[arg-type]
        thread=StubThread(),  # type: ignore[arg-type]
        station=StubStation(99.9),  # type: ignore[arg-type]
        clock=lambda: 100.0,
        sleep=slept.append,
        exit_now=exits.append,
        every_s=0.01,
    )

    dog.run()

    assert loop.stop_asked == 1
    assert slept == [1.0]
    assert exits == [FAILED_EXIT]
    assert dog.failed is not None


def test_a_stall_darkens_the_screen_before_the_process_ends() -> None:
    """os._exit skips every close(), so the screen's last picture (perhaps "ENGRAVING")
    would stay lit: the watchdog switches it off first."""
    order: list[str] = []
    dog = Watchdog(
        loop=StubLoop(90.0),  # type: ignore[arg-type]
        thread=StubThread(),  # type: ignore[arg-type]
        station=StubStation(99.9),  # type: ignore[arg-type]
        clock=lambda: 100.0,
        sleep=lambda seconds: None,
        exit_now=lambda code: order.append(f"exit {code}"),
        every_s=0.01,
        grace_s=0.01,
        before_exit=lambda: order.append("dark"),
    )

    dog.run()

    assert order == ["dark", f"exit {FAILED_EXIT}"]


def test_a_screen_that_hangs_or_raises_cannot_hold_up_the_exit() -> None:
    hang = threading.Event()
    for before_exit in (lambda: hang.wait(30), lambda: 1 / 0):
        exits: list[int] = []
        dog = Watchdog(
            loop=StubLoop(90.0),  # type: ignore[arg-type]
            thread=StubThread(),  # type: ignore[arg-type]
            station=StubStation(99.9),  # type: ignore[arg-type]
            clock=lambda: 100.0,
            sleep=lambda seconds: None,
            exit_now=exits.append,
            every_s=0.01,
            grace_s=0.01,
            before_exit=before_exit,
        )
        started = time.monotonic()
        dog.run()
        assert exits == [FAILED_EXIT]
        assert time.monotonic() - started < 2.0
    hang.set()


# --------------------------------------------------------- the simulated laser

SETTINGS = ControllerSettings(pedal_bit=15, pedal_pressed_level=0, idle_input_word=0xFFFA)
FIELD = FieldCalibration()


def test_the_simulated_laser_runs_the_real_link_on_the_wall_clock() -> None:
    laser = SimulatedLaser(SETTINGS, FIELD)
    assert laser.present() is False
    with pytest.raises(ControllerNotFound):
        laser.make_link(lambda *args: False)

    ok, message = laser.power(True)
    link = laser.make_link(lambda *args: False)
    info = link.open()
    sample = link.poll()
    link.close()

    assert ok
    assert "on" in message
    assert laser.present() is True
    assert info.simulated is True
    assert sample.inputs == 0xFFFA
    assert sample.at <= laser.now() <= time.monotonic()


def test_the_simulated_pedal_is_worked_through_the_controllers_input() -> None:
    laser = SimulatedLaser(SETTINGS, FIELD)
    ok, _ = laser.tap()
    assert ok is False

    laser.power(True)
    link = laser.make_link(lambda *args: False)
    link.open()
    ok, _ = laser.hold(0.3)
    pressed = link.poll().inputs
    time.sleep(0.4)
    released = link.poll().inputs
    link.close()
    laser.power(False)

    assert ok is True
    assert (pressed >> 15) & 1 == 0
    assert (released >> 15) & 1 == 1
    assert laser.present() is False


def test_the_simulated_board_moves_at_the_speed_unit_the_configuration_gives() -> None:
    settings = ControllerSettings(
        pedal_bit=15, pedal_pressed_level=0, idle_input_word=0xFFFA, speed_tick_ms=1.0
    )
    laser = SimulatedLaser(settings, FIELD)

    laser.power(True)

    board = laser._sim  # the board itself: its options say how fast it moves
    assert board is not None
    assert board.options.speed_tick_ms == 1.0  # as laserctl render's simulator does


def test_the_simulated_board_keeps_a_bounded_record() -> None:
    """Added after review (the designer's ruling 6; a bug the station's builders found): the
    simulated board kept every transfer for ever, about 69 MB an hour with the laser on."""
    laser = SimulatedLaser(SETTINGS, FIELD)

    laser.power(True)

    board = laser._sim
    assert board is not None
    assert board.options.records_limit == stationd_module.SIMULATED_RECORDS_LIMIT
    assert 1_000 <= stationd_module.SIMULATED_RECORDS_LIMIT <= 100_000


def spy_on_links(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keyword arguments of every SafeLink the service makes."""
    made: list[dict[str, Any]] = []
    real = stationd_module.SafeLink

    def spy(*args: Any, **kwargs: Any) -> Any:
        made.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(stationd_module, "SafeLink", spy)
    return made


@pytest.mark.parametrize("mask", [0xFFF0, 0xFFFF, 0xFFF8])
def test_the_link_reads_the_pedal_with_the_monitors_check_mask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mask: int
) -> None:
    """Added after review (interlock D4): the link held the start's pedal reading to every
    input bit while the monitor ignored the laser source's four status lines, so a status
    line that moved made every hold run its warning and then be refused as "the pedal does
    not read as pressed". The link is now given the monitor's own mask."""
    made = spy_on_links(monkeypatch)
    data = document(tmp_path)
    data["pedal"]["check_mask"] = mask
    config = station_config_from_dict(data, source="test.toml")
    assert config.pedal is not None

    make_link, _present, _clock, laser = build_laser(config)
    assert laser is not None
    laser.power(True)
    make_link(lambda *args: False)

    data = commissioned_document(tmp_path)
    data["pedal"]["check_mask"] = mask
    hardware = station_config_from_dict(data, source="test.toml")
    usb_link_maker(hardware, usb_core=UntouchableUsb())(lambda *args: False)

    assert [kwargs.get("pedal_check_mask") for kwargs in made] == [mask, mask]


def test_the_hardware_link_counts_on_the_clock_the_laser_loop_is_given(tmp_path: Path) -> None:
    """The laser loop refuses, before opening it, a link that does not count on its own clock
    (laserloop.DIFFERENT_CLOCKS). SafeLink's default became boot_clock (CLOCK_BOOTTIME on
    Linux) while build_laser still gave the loop time.monotonic: the real controller would
    never have been opened. Both are boot_clock now, before commissioning too."""
    hardware = station_config_from_dict(commissioned_document(tmp_path), source="test.toml")
    make_link, _present, clock, laser = build_laser(hardware, usb_core=UntouchableUsb())

    assert laser is None
    assert clock is boot_clock
    assert make_link(lambda *args: False).clock == clock

    data = document(tmp_path, mode="hardware")
    data["gate"]["warmup_s"] = 60.0
    before = station_config_from_dict(data, source="test.toml")
    assert build_laser(before, usb_core=UntouchableUsb())[2] is boot_clock


def test_the_simulated_link_counts_on_the_simulated_lasers_clock(tmp_path: Path) -> None:
    make_link, _present, clock, laser = build_laser(make_config(tmp_path))
    assert laser is not None
    laser.power(True)

    assert make_link(lambda *args: False).clock == clock


def test_the_configured_stall_limit_reaches_the_laser_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """station.md listed controller.stall_limit_s as read and checked but never used."""
    made: list[dict[str, Any]] = []
    real = stationd_module.LaserLoop

    def spy(**kwargs: Any) -> Any:
        made.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(stationd_module, "LaserLoop", spy)
    data = document(tmp_path)
    data["controller"]["stall_limit_s"] = 0.3
    config = station_config_from_dict(data, source="test.toml")
    Spool(config.spool_dir).ensure_layout()

    thread, stop, result = run_in_thread(config, notifier=Recorder())
    wait_for(lambda: (read_status(config) or {}).get("mode") == "laser_off")
    stop.set()
    thread.join(10)

    assert result["code"] == 0
    assert [kwargs["stall_limit_s"] for kwargs in made] == [0.3]


def test_the_supervisor_and_the_watchdog_count_on_the_laser_loops_clock(tmp_path: Path) -> None:
    """On the Pi the laser loop counts on CLOCK_BOOTTIME, which keeps counting through a
    suspend where time.monotonic does not. The watchdog compared the loop's heartbeat with
    time.monotonic, and the supervisor the time of a power-on with its own: with the two
    clocks apart, the watchdog went blind or stopped a healthy station, and a power-on offer
    could arm a job that became ready later. Here the laser's clock is 1000 s behind
    time.monotonic: the service must run on as it does when they agree."""
    config = make_config(tmp_path)
    exits: list[int] = []

    def make_laser(config: StationConfig, **_kwargs: Any) -> Any:
        laser = SimulatedLaser(
            config.controller, config.field, wall=lambda: time.monotonic() - 1000.0
        )
        return laser.make_link, laser.present, laser.now, laser

    thread, stop, result = run_in_thread(
        config, notifier=Recorder(), make_laser=make_laser, exit_now=exits.append
    )
    wait_for(lambda: (read_status(config) or {}).get("mode") == "laser_off")
    time.sleep(2.0)  # four of the watchdog's checks
    stop.set()
    thread.join(15)

    assert exits == []
    assert result["code"] == 0


def test_the_simulated_pedal_is_pressed_for_the_seconds_given_and_then_released() -> None:
    """``laserctl sim hold --seconds N`` presses for N s and then releases; since the owner's
    decision of 2026-11-16 that release is what engraves, and its words say so."""
    now = [100.0]

    def sleep(seconds: float) -> None:  # a wall clock that moves only when slept on
        now[0] += seconds

    laser = SimulatedLaser(SETTINGS, FIELD, wall=lambda: now[0], sleep=sleep)
    laser.power(True)
    link = laser.make_link(lambda *args: False)
    link.open()

    start = now[0]
    ok, message = laser.hold(2.5)
    readings = []
    for at in (0.1, 2.4, 2.6, 4.0):
        now[0] = max(now[0], start + at)
        readings.append((link.poll().inputs >> 15) & 1)
    link.close()

    assert ok is True
    assert message == "The simulated pedal is pressed for 2.5 s and then released."
    assert readings == [0, 0, 1, 1]  # pressed reads 0 on the simulated board


def test_the_simulated_laser_draws_what_it_engraved(tmp_path: Path) -> None:
    laser = SimulatedLaser(SETTINGS, FIELD)
    ok, _ = laser.render(tmp_path / "nothing.png")
    assert ok is False

    laser.power(True)
    ok, _ = laser.render(tmp_path / "render.png")

    assert ok is True
    assert (tmp_path / "render.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


# ------------------------------------------------------ the service in-process


def test_the_service_starts_tells_systemd_and_stops_cleanly(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    notifier = Recorder()

    thread, stop, result = run_in_thread(config, notifier=notifier)
    wait_for(lambda: (read_status(config) or {}).get("mode") == "laser_off")
    wait_for(lambda: "WATCHDOG=1" in notifier.sent)
    status_mode = stat.S_IMODE(config.status_path.stat().st_mode)
    stop.set()
    thread.join(15)

    assert result["code"] == 0
    assert notifier.sent[0] == "READY=1"
    assert notifier.sent[-1] == "STOPPING=1"
    if os.name == "posix":
        assert status_mode == 0o644
    assert not config.status_path.exists()
    lock = take_lock(config.run_dir)
    assert lock is not None
    lock.release()


# ------------------------------------------------------- the service as a process


def start_process(config_path: Path) -> subprocess.Popen[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(laserstation.__file__).resolve().parents[1])
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("NOTIFY_SOCKET", None)
    return subprocess.Popen(
        [sys.executable, "-m", "laserstation.stationd", "--config", str(config_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
    )


def ask_to_stop(process: subprocess.Popen[str]) -> None:
    process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)


@pytest.fixture
def station_process(tmp_path: Path) -> Iterator[tuple[StationConfig, subprocess.Popen[str]]]:
    data = document(tmp_path)
    data["display"]["kind"] = "png"
    data["display"]["png_path"] = str(tmp_path / "run_dir" / "screen.png")
    config_path = tmp_path / "station.toml"
    write_toml(config_path, data)
    config = station_config_from_dict(
        tomllib.loads(config_path.read_text(encoding="utf-8")), source="x"
    )
    Spool(config.spool_dir).ensure_layout()
    process = start_process(config_path)
    try:
        yield config, process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=30)


def command(config: StationConfig, item: commands.Command) -> commands.CommandAnswer:
    store = JobStore(config.journal_path)
    try:
        command_id = commands.send_command(store, item)
    finally:
        store.close()
    answer = commands.wait_for_answer(config.run_dir, command_id, timeout_s=15.0)
    assert answer is not None, f"no answer to {item}"
    commands.discard_answer(config.run_dir, command_id)
    return answer


def wait_for_mode(config: StationConfig, process: subprocess.Popen[str], *modes: str) -> None:
    deadline = time.monotonic() + 60.0
    while (read_status(config) or {}).get("mode") not in modes:
        if process.poll() is not None:
            pytest.fail(f"stationd exited early: {process.communicate()[0]}")
        assert time.monotonic() < deadline, f"never reached {modes}: {read_status(config)}"
        time.sleep(0.05)


@pytest.mark.slow
def test_the_whole_simulated_station_engraves_a_job_from_the_spool(
    station_process: tuple[StationConfig, subprocess.Popen[str]],
) -> None:
    config, process = station_process
    Spool(config.spool_dir).write_job(
        SpoolJob(
            job_id="j_sim",
            attempt=1,
            kind="order",
            label="SIM",
            order_ref="#1",
            material="gold",
            artwork_sha256=hashlib.sha256(SMALL).hexdigest(),
            artwork_svg=SMALL,
        )
    )
    wait_for_mode(config, process, "laser_off")
    began = time.monotonic()
    wait_for(lambda: ((read_status(config) or {}).get("job") or {}).get("state") == "ready", 60)
    time.sleep(max(0.0, 7.0 - (time.monotonic() - began)))  # the laser has been off 5 s

    assert command(config, commands.SimPower(on=True)).ok
    wait_for_mode(config, process, "armed")
    time.sleep(1.0)
    assert command(config, commands.SimTap()).ok
    wait_for_mode(config, process, "preview")
    time.sleep(2.5)
    assert command(config, commands.SimHold(seconds=3.0)).ok
    wait_for_mode(config, process, "marking", "not_armed")
    wait_for(lambda: (read_status(config) or {}).get("last_outcome") == "done", 30)
    picture = command(config, commands.SimRender(file_name="render.png"))
    ask_to_stop(process)
    out, _ = process.communicate(timeout=30)

    assert process.returncode == 0, out
    store = JobStore(config.journal_path)
    try:
        job = store.get_job("j_sim", 1)
        assert job is not None
        assert job.state is JobState.DONE
    finally:
        store.close()
    types = [event.type for event in Spool(config.spool_dir).read_events(50)]
    assert types == ["received", "started", "done"]
    assert picture.ok
    assert picture.path is not None
    assert Path(picture.path).read_bytes()[:4] == b"\x89PNG"
    lines = [line for line in out.splitlines() if line]
    assert lines
    assert all(re.fullmatch(LOG_LINE, line) for line in lines), out


def test_a_bad_configuration_stops_the_service_with_one_sentence(tmp_path: Path) -> None:
    config_path = tmp_path / "station.toml"
    config_path.write_text('station_id = "garage"\n', encoding="utf-8")

    process = start_process(config_path)
    out, _ = process.communicate(timeout=60)

    assert process.returncode == 2
    lines = out.splitlines()
    assert len(lines) == 1
    assert lines[0].endswith(".")


def test_every_script_in_pyproject_names_a_module_and_function_that_exist() -> None:
    """Added after review (a bug the station's builders found): ``laserstationd`` pointed at
    ``laserstation.daemon``, which does not exist, so an installed command failed on import.
    The service is ``laserstation.stationd``."""
    import importlib  # noqa: PLC0415

    pyproject = Path(laserstation.__file__).resolve().parents[2] / "pyproject.toml"
    scripts = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["scripts"]

    assert scripts["laserstationd"] == "laserstation.stationd:main"
    for target in scripts.values():
        module_name, _, function = target.partition(":")
        module = importlib.import_module(module_name)
        assert callable(getattr(module, function)), target
