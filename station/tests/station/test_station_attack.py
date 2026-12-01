"""Attacks on the station layer: can anything but a tap and a deliberate hold at the pedal make
the simulated laser emit, make the pedal live, or leave the station lying about its state?

The contracts are station.md and station-addendum.md, with lmc.md (link.py), interlock.md,
jobs.md, ui.md and device-api.md. Three rigs are used:

- ``Desk``: the real supervisor (``Station``) with a real journal and spool and a fake laser
  loop whose snapshot the test sets. For attacks on the supervisor alone.
- ``World``: the real supervisor wired to the real ``LaserLoop``, ``SafeLink`` and pedal ``Gate``
  over a ``SimLmc`` on virtual time, exactly as ``stationd`` wires them. The test works the
  simulated pedal and switches the simulated laser; the supervisor ticks every 10 ms.
- ``run_station`` in this process, for start-up, shutdown and the lock, with a recording
  ``SimLmc`` or a fake USB module that fails the test if it is touched.

A test that fails here is a defect report; none is skipped or marked as expected to fail.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import itertools
import json
import math
import queue
import sqlite3
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import laserstation
from laserstation import cli, commands, stationd
from laserstation.config import StationConfig, load_station_config
from laserstation.errors import ArtworkError, ControllerNotFound, StoreError
from laserstation.geometry.profile import ProfileLimits, parse_profile_svg
from laserstation.interlock import GateState
from laserstation.interlock import machine as gate_rules
from laserstation.jobs.planner import make_plan, plan_digest
from laserstation.jobs.store import BUSY, JobStore
from laserstation.jobs.worker import Prepared
from laserstation.laserloop import (
    SCREEN_DID_NOT_SHOW_LIFT,
    ArmedJob,
    LaserLoop,
    LoopReport,
    LoopSnapshot,
)
from laserstation.lmc import opcodes as op
from laserstation.lmc.compiler import compile_mark, compile_preview
from laserstation.lmc.link import LinkMode, SafeLink
from laserstation.lmc.packets import iter_packet
from laserstation.lmc.simlmc import SimClock, SimLmc, SimOptions
from laserstation.model import (
    Job,
    JobState,
    LaserParams,
    Outcome,
    PlanPass,
    Problem,
    StationMode,
)
from laserstation.safeoff import safe_off
from laserstation.spool import Spool, SpoolJob
from laserstation.station import (
    SCREEN_BROKEN,
    SCREEN_GRACE_S,
    JournalRequest,
    Station,
    journal_requester,
)
from laserstation.tools import doctor
from laserstation.ui.buttons import NoButtons
from laserstation.ui.display import NullDisplay
from laserstation.ui.indicator import Blink, RecordingIndicator

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"
HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n'
ROOT = (
    'xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90" '
    'data-engraving-profile="1"'
)
PEDAL_BIT = 15
PRESSED, RELEASED = 0, 1
IDLE_WORD = 0xFFFA
STEP = 0.01
S = GateState
LIVE_MODES = ("armed", "preview", "holding", "marking")


def svg(*paths: str) -> bytes:
    body = "".join(f'<path d="{d}"/>' for d in paths)
    return f"{HEADER}<svg {ROOT}>{body}</svg>\n".encode("ascii")


SMALL = svg("M30 25 L40 25 L40 30 L30 30 Z")
OTHER = svg("M20 20 L30 20 L30 30 L20 30 Z")
_CURVES = "M10 10 " + "C70 50 10 50 70 10 C10 50 70 50 10 10 " * 20 + "Z"
HEAVY = svg(*([_CURVES] * 250))
"""About 195 KB of valid artwork inside the engrave window: 10,000 curves that flatten to
about 970,000 points, just under the profile's limit of 1,000,000."""


# ----------------------------------------------------------------------- configuration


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
    data["gate"]["auto_arm"] = False
    data["gate"]["auto_preview"] = False
    data.update(changes)
    return data


def hardware(data: dict[str, Any]) -> dict[str, Any]:
    """The same document in hardware mode, commissioned, with the simulator's pedal."""
    # Changed after review (interlock D8): hardware mode now refuses a warm-up under 60 s,
    # so the shortened simulator warm-up of ``document`` is put back. No test that uses
    # this helper waits for the warm-up.
    data["gate"]["warmup_s"] = 60.0
    data["mode"] = "hardware"
    data["commissioned"] = True
    data["mark_button"] = "covered"
    data["replays_by_itself"] = "no"
    data["allow_no_correction"] = True
    data["controller"]["pedal_bit"] = PEDAL_BIT
    data["controller"]["pedal_pressed_level"] = PRESSED
    data["controller"]["idle_input_word"] = IDLE_WORD
    data["controller"]["board_serial"] = [0, 7, 6, 0]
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

    def plain(item: Any) -> bool:
        return not isinstance(item, dict) and not (
            isinstance(item, list) and any(isinstance(part, dict) for part in item)
        )

    def table(name: str, body: dict[str, Any]) -> None:
        if name:
            lines.append(f"[{name}]")
        lines.extend(f"{key} = {value(item)}" for key, item in body.items() if plain(item))
        for key, item in body.items():
            if isinstance(item, dict):
                table(f"{name}.{key}" if name else key, item)
            elif not plain(item):
                for entry in item:
                    lines.append(f"[[{name}.{key}]]")
                    lines.extend(f"{k} = {value(v)}" for k, v in entry.items())

    table("", data)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load(tmp_path: Path, data: dict[str, Any]) -> tuple[StationConfig, Path]:
    path = tmp_path / "station.toml"
    write_toml(path, data)
    config = load_station_config(path)
    Spool(config.spool_dir).ensure_layout()  # on the Pi, made at boot (tmpfiles)
    return config, path


# ---------------------------------------------------------------------------- helpers


def prepare_here(
    job, artwork, profile, jig, field, settings, limits, *, test_spec=None, timeout_s=120.0
) -> Prepared:
    """What the worker child does, in this process."""
    window = ProfileLimits(
        face_width_mm=jig.face_width_mm,
        face_height_mm=jig.face_height_mm,
        engrave_window_mm=jig.engrave_window_mm,
    )
    plan = make_plan(job, parse_profile_svg(artwork, window), profile, jig, field, limits)
    return Prepared(
        plan=plan,
        mark=compile_mark(plan, field, settings),
        preview=compile_preview(plan, field, settings),
    )


def refuse_to_prepare(*_args: object, **_kwargs: object) -> Prepared:
    raise ArtworkError("Not prepared in this test.")


def no_render(*_args: object, **_kwargs: object) -> None:
    return None


def local_job(job_id: str = "local-1", artwork: bytes = SMALL, material: str = "gold") -> Job:
    return Job(
        id=job_id,
        attempt=1,
        source="local",
        kind="test",
        label="TEST",
        order_ref="",
        material=material,
        artwork_sha256=hashlib.sha256(artwork).hexdigest(),
        state=JobState.QUEUED,
        created_at="2026-11-16T00:00:00Z",
    )


def spool_job(
    job_id: str, *, artwork: bytes = SMALL, kind: str = "order", material: str = "gold"
) -> SpoolJob:
    return SpoolJob(
        job_id=job_id,
        attempt=1,
        kind=kind,
        label="NESSDAN",
        order_ref="#1042",
        material=material,
        artwork_sha256=hashlib.sha256(artwork).hexdigest(),
        artwork_svg=artwork,
    )


def commands_sent(sim: SimLmc, since: float = -math.inf) -> Iterator[tuple[int, tuple[int, ...]]]:
    """Every command the board received at or after ``since``, single or inside a packet."""
    for record in sim.records:
        if record.time < since:
            continue
        if record.kind == "single":
            yield record.opcode, tuple(record.data)
        else:
            yield from iter_packet(record.data)


def emission_capable(sim: SimLmc, since: float = -math.inf) -> list[str]:
    found = []
    for opcode, params in commands_sent(sim, since):
        kind = op.classify(opcode, params)
        if kind.emission_capable or kind.never:
            found.append(kind.name)
    return found


def assert_left_safe(sim: SimLmc) -> None:
    assert sim.mo_on is False
    assert sim.port_word == 0
    assert sim.memory_can_emit is False


def snapshot(state: GateState = S.OFFLINE, **changes: object) -> LoopSnapshot:
    values: dict[str, object] = {
        "heartbeat": 0.0,
        "gate_state": state,
        "fault_kind": None,
        "job_digest": None,
        "deadline": None,
        "seconds_left": None,
        "link_mode": LinkMode.CLOSED if state is S.OFFLINE else LinkMode.IDLE,
        "progress": None,
        "warmup_left_s": None,
        "stopped": False,
    }
    values.update(changes)
    return LoopSnapshot(**values)  # type: ignore[arg-type]


def wait_for(condition: Callable[[], bool], seconds: float = 30.0, what: str = "") -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"the awaited moment never came: {what}"
        time.sleep(0.02)


# ------------------------------------------------------------- the Desk: supervisor alone


class FakeLoop:
    """Stands in for the laser loop: keeps what the supervisor asks of it."""

    def __init__(self) -> None:
        self.offers: list[tuple[ArmedJob, str]] = []
        self.withdrawals: list[str] = []
        self.answers: list[tuple[str, bool]] = []
        self.snapshot = snapshot()

    def offer(self, armed: ArmedJob, origin: str) -> None:
        self.offers.append((armed, origin))

    def withdraw(self, reason: str) -> None:
        self.withdrawals.append(reason)

    def journal_result(self, job_digest: str, ok: bool, request: int) -> None:
        self.answers.append((job_digest, ok))


class Desk:
    """The supervisor with a real journal and spool, and a fake laser loop."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        data: dict[str, Any] | None = None,
        prepare: Callable[..., Prepared] = prepare_here,
        recovered: tuple[Job, ...] = (),
    ) -> None:
        self.config, self.toml = load(tmp_path, data or document(tmp_path))
        self.store = JobStore(self.config.journal_path)
        self.spool = Spool(self.config.spool_dir)
        self.loop = FakeLoop()
        self.inbox: queue.Queue[object] = queue.Queue()
        self.now = 1000.0
        self.indicator = RecordingIndicator()
        self.station = Station(
            self.config,
            store=self.store,
            spool=self.spool,
            loop=self.loop,
            prepare=prepare,
            indicator=self.indicator,
            display=NullDisplay(),
            inbox=self.inbox,
            clock=lambda: self.now,
            render=no_render,
            recovered=recovered,
        )

    def gate(self, kind: str, was: GateState, now: GateState, **changes: Any) -> None:
        digest = changes.pop("digest", None)
        fresh = changes.pop("fresh", None)
        holds = now in (S.ARMED, S.PREVIEW, S.HOLDING, S.STARTING, S.ENGRAVING)
        self.loop.snapshot = snapshot(
            now, job_digest=digest if holds else None, heartbeat=self.now, **changes
        )
        self.inbox.put(
            LoopReport(
                kind=kind,
                at=self.now,
                job_digest=digest,
                from_state=was,
                gate_state=now,
                fresh=fresh,
            )
        )
        self.station.tick()

    def ready(self, job_id: str, attempt: int = 1) -> None:
        def is_ready() -> bool:
            self.station.tick()
            job = self.store.get_job(job_id, attempt)
            return job is not None and job.state is JobState.READY

        wait_for(is_ready, 30.0, f"{job_id} READY")


# --------------------------------------------------- the World: supervisor and laser loop


class World:
    """``Station`` + ``LaserLoop`` + ``SafeLink`` + ``Gate`` over a ``SimLmc``, wired as
    ``stationd`` wires them, on one virtual clock.

    ``watched`` (added 2026-11-18, M1 of the review of 1289113): the screen is wired in as
    ``stationd`` wires it. The laser loop asks it at the lift whether LIFT was on the glass
    when the foot came up, and the supervisor reads its health, both from the ``Screen``
    the test builds, which ``run`` steps every ``SCREEN_TICK_S`` as the screen's thread
    does. Before a ``Screen`` is built the screen is not working."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        data: dict[str, Any] | None = None,
        prepare: Callable[..., Prepared] = prepare_here,
        recovered: tuple[Job, ...] = (),
        screen_healthy: Callable[[], bool] | None = None,
        watched: bool = False,
    ) -> None:
        self.config, self.toml = load(tmp_path, data or document(tmp_path))
        self.store = JobStore(self.config.journal_path)
        self.spool = Spool(self.config.spool_dir)
        self.clock = SimClock(100.0)
        self.back_s = 0.0
        """How far the station's clock (loop, link and supervisor) has stepped back from the
        board's. Zero unless a test steps it."""
        self.power = False
        self.sim: SimLmc | None = None
        self.sims: list[SimLmc] = []
        self.inbox: queue.Queue[object] = queue.Queue()
        self.requests = journal_requester(self.inbox)
        self.watched = watched
        self.screen: Screen | None = None
        """The watched screen (``Screen`` registers itself), or None."""
        self.lift_asked: list[bool] = []
        """Each answer the screen gave the laser loop at a lift, in order (watched)."""
        self._screen_due = -math.inf
        self.loop = LaserLoop(
            make_link=self._make_link,
            present=lambda: self.power,
            pedal=self.config.pedal,
            gate=self.config.gate,
            request_journal=self.requests,
            reports=self.inbox,
            clock=self.now,
            sleep=self.clock.sleep,
            screen_shows_lift=self._shows_lift if watched else None,
        )
        if watched and screen_healthy is None:
            screen_healthy = self._screen_works
        self.indicator = RecordingIndicator()
        self.station = Station(
            self.config,
            store=self.store,
            spool=self.spool,
            loop=self.loop,
            prepare=prepare,
            indicator=self.indicator,
            display=NullDisplay(),
            inbox=self.inbox,
            clock=self.now,
            render=no_render,
            recovered=recovered,
            screen_healthy=screen_healthy,
        )
        self.gates: list[GateState] = []

    def now(self) -> float:
        return self.clock.now() - self.back_s

    # the screen, when watched

    def _shows_lift(self, since: float, lifted_at: float) -> bool:
        screen = self.screen
        answer = screen is not None and screen.feeder.shows_lift(since, lifted_at)
        self.lift_asked.append(answer)
        return answer

    def _screen_works(self) -> bool:
        screen = self.screen
        return screen is not None and screen.feeder.healthy

    def _step_screen(self) -> None:
        screen = self.screen
        if screen is None or self.clock.now() < self._screen_due:
            return
        self._screen_due = self.clock.now() + stationd.SCREEN_TICK_S - 1e-9
        screen.check()

    # the laser

    def _make_link(self, redeem: Callable[..., bool]) -> SafeLink:
        if self.sim is None or not self.power:
            raise ControllerNotFound("No laser controller is on USB.")
        return SafeLink(
            self.sim,
            self.config.controller,
            self.config.field,
            cor=None,
            redeem=redeem,
            clock=self.now,
            sleep=self.clock.sleep,
        )

    def switch_on(self) -> None:
        options = SimOptions(
            idle_inputs=IDLE_WORD, speed_tick_ms=self.config.controller.speed_tick_ms
        )
        self.sim = SimLmc(self.clock, options)
        self.sims.append(self.sim)
        self.power = True

    def switch_off(self) -> None:
        assert self.sim is not None
        self.sim.vanish()
        self.power = False

    @property
    def gate(self) -> GateState:
        return self.loop.snapshot.gate_state

    # time

    def run(
        self, seconds: float, until: Callable[[], bool] | None = None, *, supervise: bool = True
    ) -> bool:
        end = self.clock.now() + seconds
        while self.clock.now() < end - 1e-9:
            self.loop.step()
            self.gates.append(self.gate)
            if supervise:
                self.station.tick()
            self._step_screen()
            if until is not None and until():
                return True
            self.clock.sleep(STEP)
        return False

    def run_until(self, state: GateState, seconds: float, *, supervise: bool = True) -> None:
        assert self.run(seconds, lambda: self.gate is state, supervise=supervise), (
            f"the gate never reached {state.value}; it is {self.gate.value}"
        )

    # the pedal

    def press(self) -> None:
        assert self.sim is not None
        self.sim.set_input(PEDAL_BIT, PRESSED)

    def release(self) -> None:
        assert self.sim is not None
        self.sim.set_input(PEDAL_BIT, RELEASED)

    def tap(self, *, supervise: bool = True) -> None:
        """A 150 ms press. The pedal monitor reports the TAP a little after the release."""
        self.press()
        self.run(0.15, supervise=supervise)
        self.release()
        self.run(0.5, supervise=supervise)

    # jobs

    def add_local(self, job_id: str = "local-1", artwork: bytes = SMALL) -> None:
        assert self.store.add_job(local_job(job_id, artwork), artwork)

    def wait_ready(self, job_id: str = "local-1") -> None:
        def is_ready() -> bool:
            self.station.tick()
            job = self.store.get_job(job_id, 1)
            return job is not None and job.state is JobState.READY

        wait_for(is_ready, 30.0, f"{job_id} READY")

    def state(self, job_id: str = "local-1") -> JobState:
        job = self.store.get_job(job_id, 1)
        assert job is not None
        return job.state

    # whole stages

    def armed(self, job_id: str = "local-1") -> None:
        """The laser switched on with a job waiting: the gate arms it (power-on offer)."""
        if self.store.get_job(job_id, 1) is None:
            self.add_local(job_id)
        self.wait_ready(job_id)
        self.run(6.0)  # the controller is seen absent for 5 s, so its arrival is fresh
        self.switch_on()
        self.run_until(S.ARMED, 3.0)

    def previewing(self, job_id: str = "local-1") -> None:
        self.armed(job_id)
        self.run(1.2)  # the pedal up for up_before_s since ARMED, and the warm-up over
        self.tap()
        assert self.gate is S.PREVIEW
        self.run(2.3)  # min_preview_s

    def holding(self, job_id: str = "local-1") -> None:
        self.previewing(job_id)
        self.press()
        self.run_until(S.HOLDING, 0.3)

    def lift_to_engrave(self) -> None:
        """Changed for the owner's decision of 2026-11-16 (the laser fires on the release
        after a completed hold): the hold completes (RELEASING), then the foot lifts, and
        only that release starts the engraving. It used to wait in the hold for ENGRAVING
        and lift afterwards."""
        self.run_until(S.RELEASING, 2.5)
        self.release()
        self.run_until(S.ENGRAVING, 0.5)

    def engraving(self, job_id: str = "local-1") -> None:
        self.holding(job_id)
        self.lift_to_engrave()
        self.run(0.1)

    @property
    def digest(self) -> str:
        digest = self.loop.snapshot.job_digest
        assert digest is not None
        return digest

    # what the operator sees

    def status_file(self) -> dict[str, Any]:
        return json.loads(self.config.status_path.read_text(encoding="ascii"))

    def laserctl_status(self) -> list[str]:
        lines: list[str] = []
        env = cli.CliEnv(out=lines.append, err=lines.append)
        assert cli.main(["--config", str(self.toml), "status"], env=env) == 0, lines
        return lines

    def spool_station(self) -> dict[str, Any]:
        status = self.spool.read_status()
        assert status is not None
        return dict(status.station)

    def spool_files_left(self, folder: str) -> list[str]:
        return sorted(p.name for p in (self.config.spool_dir / folder).iterdir())


@contextlib.contextmanager
def station_lock(run_dir: Path) -> Iterator[None]:
    """The station service's lock, held as a running ``stationd`` holds it."""
    lock = stationd.take_lock(run_dir)
    assert lock is not None
    try:
        yield
    finally:
        lock.release()


# ============================================================ local commands (laserctl)


def test_a_command_row_whose_payload_is_not_json_does_not_stop_the_supervisor(
    tmp_path: Path,
) -> None:
    """Another local user who can write the journal puts a command row in by hand. laserctl
    always stores JSON, but the journal does not insist on it. One bad row must be answered
    "not done" like any other bad command; it must not take the supervisor (and so the
    station, and an engraving under way) down."""
    desk = Desk(tmp_path)
    desk.loop.snapshot = snapshot(S.ENGRAVING, job_digest="ab" * 32, link_mode=LinkMode.ENGRAVING)
    connection = sqlite3.connect(desk.config.journal_path)
    with connection:
        connection.execute(
            "INSERT INTO commands (at, name, args) VALUES (?, ?, ?)",
            ("2026-11-16T00:00:00Z", "arm", "this is not json"),
        )
    connection.close()
    good = commands.send_command(desk.store, commands.CancelAllWaiting())

    try:
        desk.station.tick()
    except Exception as error:  # the defect: the supervisor's tick raises
        pytest.fail(f"One hand-written command row stopped the supervisor: {error!r}")

    assert commands.read_answer(desk.config.run_dir, good) is not None


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("sim_power", {"on": True}),
        ("sim_power", {"on": 1}),
        ("sim_tap", {}),
        ("sim_hold", {"seconds": 2.5}),
        ("sim_hold", {"seconds": 30}),
        ("sim_render", {"file_name": "x.png"}),
        ("sim_render", {"file_name": "../status.json.png"}),
        ("arm", {"extra": 1}),
        ("arm ", {}),
        ("ARM", {}),
        ("cancel", {"job_id": "../x", "attempt": 1}),
        ("cancel", {"job_id": "x", "attempt": True}),
        ("start", {}),
        ("fire", {}),
        ("engrave", {"job_id": "x"}),
    ],
)
def test_in_hardware_mode_no_simulator_command_or_made_up_command_does_anything(
    tmp_path: Path, name: str, args: dict[str, object]
) -> None:
    desk = Desk(tmp_path, data=hardware(document(tmp_path)))
    desk.loop.snapshot = snapshot(S.SPENT, heartbeat=desk.now)
    command_id = desk.store.put_command(name, **args)

    desk.station.tick()

    answer = commands.read_answer(desk.config.run_dir, command_id)
    assert answer is not None
    assert answer.ok is False
    assert desk.loop.offers == []
    assert not list((desk.config.run_dir).glob("*.png"))


def test_a_flood_of_commands_does_not_hold_up_the_journal_write_of_a_hold(
    tmp_path: Path,
) -> None:
    """Commands are taken from the journal all at once, without a limit, and each is audited
    and answered with a synced write on the supervisor's thread. A journal request that comes
    while that pass runs waits for all of it, and the contract wants it written within the
    operator's 2 s hold (station.md, supervisor step 1). With more than 5 s the watchdog ends
    the station, interrupting an engraving under way."""
    desk = Desk(tmp_path)
    desk.loop.snapshot = snapshot(S.SPENT, heartbeat=desk.now)
    connection = sqlite3.connect(desk.config.journal_path)
    with connection:
        connection.executemany(
            "INSERT INTO commands (at, name, args) VALUES (?, ?, ?)",
            [("2026-11-16T00:00:00Z", "arm", "{}")] * 2000,
        )
    connection.close()

    began = time.perf_counter()
    desk.station.tick()
    took = time.perf_counter() - began

    assert took < 2.0, f"one pass of the supervisor took {took:.1f} s"


# =========================================================== the spool, a hostile fetcher


def test_a_flood_of_valid_jobs_from_the_fetcher_keeps_one_pass_inside_the_hold(
    tmp_path: Path,
) -> None:
    """The supervisor checks each new job's artwork (``parse_profile_svg``) on its own thread,
    up to 20 jobs a pass. Artwork near the profile's point limit takes about half a second
    each on the dev PC (a Pi 4 is slower; not measured). A journal request that comes during
    that pass waits for all of it; the contract wants it written within the 2 s hold, and the
    watchdog ends the station after 5 s, interrupting an engraving under way.

    (Corrected by the fixer. The attacker asserted that the first job was stored by the end
    of the first pass. The contracts ask for the hold's journal write within 2 s and a
    heartbeat within 5 s, not for a job to be stored within one pass; the checks now run on
    a thread of their own and a job is stored by the pass that sees its check done. So the
    test now times every pass until the first two jobs are stored, which still shows the
    jobs are taken and asks more of the timing than one pass did.)"""
    desk = Desk(tmp_path, prepare=refuse_to_prepare)
    desk.loop.snapshot = snapshot(S.ENGRAVING, job_digest="ab" * 32, link_mode=LinkMode.ENGRAVING)
    for number in range(20):
        assert desk.spool.write_job(spool_job(f"heavy{number}", artwork=HEAVY))

    longest = 0.0
    deadline = time.monotonic() + 120.0
    while desk.store.get_job("heavy1", 1) is None:  # the jobs are taken
        assert time.monotonic() < deadline, "the jobs were never taken"
        began = time.perf_counter()
        desk.station.tick()
        longest = max(longest, time.perf_counter() - began)

    assert desk.store.get_job("heavy0", 1) is not None
    assert longest < 2.0, f"one pass of the supervisor took {longest:.1f} s"


@pytest.mark.parametrize("stage", ["armed", "preview", "holding", "marking"])
def test_hostile_spool_files_at_each_stage_never_engrave_twice_or_move_a_live_job(
    tmp_path: Path, stage: str
) -> None:
    """At each stage the fetcher drops: the same job again with other artwork, a reject for
    it, acknowledgements for events that do not exist, and a cancel. Before the hold the
    cancel wins; from the hold on the job is left alone. Nothing is engraved twice."""
    world = World(tmp_path)
    assert world.spool.write_job(spool_job("j1"))
    world.station.tick()
    {
        "armed": world.armed,
        "preview": world.previewing,
        "holding": world.holding,
        "marking": world.engraving,
    }[stage]("j1")
    sim = world.sim
    assert sim is not None
    marks_before = len(sim.emissions)

    world.spool.write_job(spool_job("j1", artwork=OTHER))
    world.spool.write_reject("j1", 1, "The fetcher says no.")
    for number in range(5):
        world.spool.write_ack(f"{number:032x}")
    world.spool.write_cancel("j1", 1)
    world.run(0.05)

    if stage in ("armed", "preview"):
        assert world.state("j1") is JobState.CANCELLED
        assert world.gate is S.SPENT
        assert len(sim.emissions) == marks_before == 0
    else:
        if stage == "holding":
            world.lift_to_engrave()  # the owner's decision of 2026-11-16: fire on the release
        world.run(10.0, lambda: world.gate is S.SPENT)
        world.run(0.5)
        assert world.state("j1") is JobState.DONE
    assert [job.id for job in world.store.list_jobs()] == ["j1"]
    # A new power-on never offers it again.
    world.switch_off()
    world.run(6.0)
    world.switch_on()
    world.run(2.0)
    assert world.gate is not S.ARMED
    assert_left_safe(sim)


def test_a_cancel_that_arrives_during_the_hold_is_kept_until_the_hold_ends(
    tmp_path: Path,
) -> None:
    """While the pedal is held the journal says MARKING, so a cancel is "left alone until it
    ends" (station.md) and its file is removed. If the operator then lets go, nothing was
    engraved and the job is back in the preview, but the owner's cancel has been forgotten:
    the job can still be engraved, and the cancel gets no answer (device-api.md, station rule
    9) until the backend happens to send it again.

    (Corrected by the fixer: the attacker also asserted that the gate is still in PREVIEW at
    the end. station.md, supervisor step 3, says a PREVIEWING job is "withdrawn from the
    gate and then cancelled", and interlock.md takes a Withdraw in PREVIEW to SPENT with a
    StopLink. A gate left tracing the red dot for a CANCELLED job would contradict both, so
    the gate must have left the preview: SPENT.)"""
    world = World(tmp_path)
    assert world.spool.write_job(spool_job("j1"))
    world.station.tick()
    world.holding("j1")
    assert world.state("j1") is JobState.MARKING
    world.spool.write_cancel("j1", 1)
    world.run(0.8)
    assert world.spool_files_left("cancel") == []  # the cancel was taken and removed

    world.release()  # let go before the 2 s: nothing is engraved
    world.run(0.5)

    assert world.sim is not None
    assert world.sim.emissions == ()
    assert world.gate is S.SPENT
    assert world.state("j1") is JobState.CANCELLED


def test_a_cancel_kept_during_a_hold_is_not_lost_to_a_failed_journal_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Found by the review of 2026-11-18. A cancel comes during the hold and is kept for later.
    The hold is let go, and the write that takes the job back to PREVIEWING fails (another
    writer held the journal past the pass's 3 s). The journal still said MARKING, so the kept
    cancel was never carried out and the next hold was answered "recorded" without a write:
    the cancelled job engraved to DONE. Now the failed write latches the journal's failure: the
    previewing job is withdrawn, and no hold is recorded and nothing armed until a restart."""
    world = World(tmp_path)
    assert world.spool.write_job(spool_job("j1"))
    world.station.tick()
    world.holding("j1")
    assert world.state("j1") is JobState.MARKING
    world.spool.write_cancel("j1", 1)
    world.run(0.8)
    assert world.spool_files_left("cancel") == []  # taken, and kept for when the hold ends
    real = world.store.transition

    def failing(job_id: str, attempt: int, to: JobState, detail: str = "") -> Job:
        if to is JobState.PREVIEWING:
            raise StoreError(BUSY)
        return real(job_id, attempt, to, detail)

    monkeypatch.setattr(world.store, "transition", failing)
    world.release()  # let go before the 2 s; the write back to PREVIEWING fails
    world.run(0.5)
    monkeypatch.undo()  # the journal works again

    # The operator waits a moment, holds again and lifts, as for a second try. Without the
    # latch (checked by hand on 2026-11-18) this hold was recorded with no write and the
    # cancelled job engraved to DONE.
    world.run(1.0)
    world.press()
    world.run(2.6)
    world.release()
    world.run(3.0)

    sim = world.sim
    assert sim is not None
    assert sim.emissions == ()
    assert S.STARTING not in world.gates
    assert world.gate is S.SPENT
    assert world.state("j1") is not JobState.DONE
    assert world.station.status.problem is Problem.STATION_ERROR
    # Nor does a new power-on arm it.
    world.switch_off()
    world.run(6.0)
    world.switch_on()
    world.run(2.0)
    assert world.gate is not S.ARMED
    assert sim.emissions == ()
    assert_left_safe(sim)


# ======================================================================= the pedal path


def test_the_honest_path_and_what_every_view_shows_at_each_stage(tmp_path: Path) -> None:
    """Tap, wait, hold, lift engraves once (changed for the owner's decision of 2026-11-16:
    the laser fires on the release after a completed hold; it was "tap, wait, hold"). At
    each stage status.json, laserctl status, the station block for the backend and the lamps
    agree with the gate. The backend has no "releasing" and is sent "holding"."""
    world = World(tmp_path)
    lamps = {
        "armed": lambda frame: frame.gold is Blink.SLOW,
        "preview": lambda frame: frame.gold is Blink.FAST,
        "holding": lambda frame: frame.laser is Blink.FAST and frame.ok is Blink.OFF,
        "releasing": lambda frame: frame.laser is Blink.FAST and frame.ok is Blink.FAST,
        "marking": lambda frame: frame.laser is Blink.ON,
    }
    words = {
        "armed": "Armed: the pedal is live.",
        "preview": "Red dot on.",
        "holding": "The pedal is being held: about to engrave.",
        "releasing": "The hold is done: lift your foot to engrave.",
        "marking": "Engraving.",
    }
    to_backend = {"releasing": "holding"}

    def check(mode: str) -> None:
        world.run(0.03)
        with station_lock(world.config.run_dir):
            said = world.laserctl_status()
        assert world.status_file()["mode"] == mode
        assert world.status_file()["laser_connected"] is True
        assert f"State: {words[mode]}" in said
        assert world.spool_station()["mode"] == to_backend.get(mode, mode)
        assert lamps[mode](world.indicator.frames[-1]), world.indicator.frames[-1]

    world.armed()
    check("armed")
    world.run(1.2)
    world.tap()
    check("preview")
    world.run(2.3)
    world.press()
    world.run_until(S.HOLDING, 0.3)
    check("holding")
    world.run_until(S.RELEASING, 2.5)
    check("releasing")
    assert world.sim is not None
    assert world.sim.emissions == ()  # nothing yet: the foot is down
    assert world.spool_station()["message"] == "Lift your foot to engrave."
    world.release()
    world.run_until(S.ENGRAVING, 0.5)
    check("marking")
    world.run(10.0, lambda: world.gate is S.SPENT)
    assert world.state() is JobState.DONE
    sim = world.sim
    assert sim is not None
    assert sim.emissions
    assert_left_safe(sim)


def test_a_late_journal_answer_for_an_earlier_hold_does_not_start_a_later_one(
    tmp_path: Path,
) -> None:
    """The journal's answer to the first hold arrives only after that hold was let go and a
    second one began (a slow disk: "the journal write answering after the hold ended"). The
    gate wants every hold to have its own answer, but the answer names only the job, and the
    laser loop passes it on as if it answered the second hold. The second hold then engraves
    although nothing recorded it: by the time of the first mark, the journal has moved the job
    back to PREVIEWING for the first hold's release (device-api.md, station rule 5)."""
    world = World(tmp_path)
    world.previewing()
    sim = world.sim
    assert sim is not None
    # The supervisor stalls from here on (a slow disk).
    world.press()
    world.run_until(S.HOLDING, 0.3, supervise=False)
    world.run(1.0, supervise=False)  # longer than a tap, shorter than the hold
    world.release()
    world.run_until(S.PREVIEW, 0.3, supervise=False)
    world.run(0.7, supervise=False)  # up for up_before_s: the next press is clean
    world.press()
    world.run_until(S.HOLDING, 0.3, supervise=False)
    requests = [item for item in list(world.inbox.queue) if isinstance(item, JournalRequest)]
    assert len(requests) == 2
    assert requests[0].request != requests[1].request
    # The answer to the first request, and only that one, arrives now. (The fixer's change:
    # an answer now names the request it answers, as the supervisor's own answer does, so
    # this is the first request's answer exactly as the supervisor would send it.)
    world.loop.journal_result(world.digest, True, requests[0].request)
    world.gates.clear()

    world.run(2.5, supervise=False)

    second = JobStore(world.config.journal_path)  # what is on disk, read by another connection
    try:
        on_disk = second.get_job("local-1", 1)
    finally:
        second.close()
    assert on_disk is not None
    assert sim.emissions == (), (
        f"the laser marked {len(sim.emissions)} lines for a hold the journal never recorded; "
        f"the journal says {on_disk.state.value}"
    )
    assert S.ENGRAVING not in world.gates


def test_a_supervisor_stalled_for_3_s_during_the_hold_engraves_nothing(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.previewing()
    sim = world.sim
    assert sim is not None
    world.press()
    world.run_until(S.HOLDING, 0.3, supervise=False)

    world.run(3.0, supervise=False)  # the supervisor does not move for 3 s
    world.release()
    # Changed for the owner's decision of 2026-11-16: the journal is judged at the release,
    # so the supervisor stays stalled until the release has been seen; it used to come back
    # at once, when the hold itself had already been refused. (A supervisor that comes back
    # before the release: the next test.)
    world.run(0.5, supervise=False)
    world.run(0.5)  # it comes back

    assert S.STARTING not in world.gates
    assert sim.emissions == ()
    assert world.state() in (JobState.PREVIEWING, JobState.READY)
    assert world.gate in (S.PREVIEW, S.ARMED)


@pytest.mark.parametrize(("seconds", "engraves"), [(2.5, True), (8.0, False)])
def test_a_press_of_2_5_s_engraves_and_one_of_8_s_does_not(
    tmp_path: Path, seconds: float, engraves: bool
) -> None:
    """The owner's decision of 2026-11-16, end to end through the laser loop, the gate and
    the supervisor: what ``laserctl sim hold --seconds N`` does. Released 0.5 s after the 2 s
    hold, the release engraves; held 8 s, past the 3 s release window, nothing is engraved and
    the operator is told he held too long."""
    world = World(tmp_path)
    world.previewing()
    sim = world.sim
    assert sim is not None
    world.press()
    world.run(seconds)
    assert sim.emissions == ()  # the foot is still down: nothing yet, whatever the length
    world.release()
    world.run(0.5)

    if engraves:
        assert S.ENGRAVING in world.gates
        world.run(10.0, lambda: world.gate is S.SPENT)
        assert sim.emissions
        assert world.state() is JobState.DONE
        assert_left_safe(sim)
    else:
        assert S.STARTING not in world.gates
        assert sim.emissions == ()
        assert sim.mo_on is False  # the red dot runs on; the laser source never opened
        assert world.gate is S.PREVIEW
        assert world.state() is JobState.PREVIEWING
        assert world.station.status.message == "Held too long: lift, then hold again."


def test_a_journal_written_late_in_the_hold_engraves_only_after_it_is_on_disk(
    tmp_path: Path,
) -> None:
    """Added for the owner's decision of 2026-11-16. The supervisor stalls through the whole
    two-second hold and comes back while the foot is still down: the journal then says
    MARKING before the release, and the release engraves. Every mark comes after the record
    that the blank may be marked."""
    world = World(tmp_path)
    world.previewing()
    sim = world.sim
    assert sim is not None
    world.press()
    world.run_until(S.HOLDING, 0.3, supervise=False)
    world.run_until(S.RELEASING, 2.5, supervise=False)
    assert world.state() is JobState.PREVIEWING  # nothing recorded yet
    world.run(0.3)  # the supervisor comes back: the journal answers
    assert world.state() is JobState.MARKING
    assert sim.emissions == ()

    world.release()
    world.run_until(S.ENGRAVING, 0.5)
    world.run(10.0, lambda: world.gate is S.SPENT)

    assert sim.emissions
    assert world.state() is JobState.DONE


class PageRecorder:
    """A screen that keeps the kind of each page it is given: a mode, or WAIT."""

    healthy = True

    def __init__(self) -> None:
        self.frames: list[object] = []

    def show(self, frame: object) -> None:
        self.frames.append(frame)

    def stay_lit(self, lit: bool) -> None:
        pass

    @property
    def page(self) -> object:
        return self.frames[-1] if self.frames else None


def lift_starts_the_laser(gate: Any) -> bool:
    """What the gate itself would judge of a clean release now (interlock ``_why_no_start``):
    RELEASING, the hold recorded, the window open and the red box's report fresh."""
    return bool(
        gate.state is S.RELEASING
        and gate._journal_ready
        and gate_rules._released_in_time(gate)
        and gate_rules._preview_seen(gate)
    )


class Screen:
    """The station's screen thread, stepped by hand on the world's clock (added 2026-11-18,
    after review): the real ``ScreenFeeder`` and the real decision (``stationd.screen_page``)
    over a ``StationView`` of the world's station, drawing each page's kind. Every ``check``
    steps it and holds the page to the gate itself: HOLD only while the gate holds (so never
    in RELEASING or while marking), and LIFT only while a clean lift would start the laser.

    Since M1 of the review of 1289113 it decides as the service does
    (``StationView.decide``) and in a watched world is the screen the laser loop asks at
    the lift. ``frozen``: the thread is stuck, nothing steps. ``failing``: every step
    raises, as when the status cannot be read, and is run as the thread runs it
    (``turn``: the fault frame); otherwise an unexpected error in a step fails the test."""

    def __init__(self, world: World, display: Any = None) -> None:
        self.world = world
        self.view = stationd.StationView()
        self.view.attach(world.station, requests=world.requests, clock=world.now)
        self.display = display if display is not None else PageRecorder()
        self.frozen = False
        self.failing = False
        late_s = 2 * world.config.stall_limit_s
        self.feeder = stationd.ScreenFeeder(
            display=self.display,
            buttons=NoButtons(),
            status=self._status,
            render=lambda status, page, blink_on, picture: status.mode,
            test_pattern=lambda lit: "test pattern",
            fault=lambda: "screen fault",
            decide=lambda status: self.view.decide(status, late_s=late_s),
            clock=world.now,
            loop_clock=self.view.now,
        )
        self.pages: list[object] = []
        if world.watched:
            world.screen = self

    def _status(self) -> Any:
        if self.failing:
            raise RuntimeError("the status cannot be read")
        return self.view.status()

    @property
    def page(self) -> object:
        return self.display.page

    def check(self) -> None:
        if self.frozen:
            return
        if self.failing:
            self.feeder.turn()  # as the thread runs a step that raises: the fault frame
        else:
            self.feeder.step()  # an unexpected error fails the test, as it always has
        page = self.display.page
        self.pages.append(page)
        gate = self.world.loop._gate
        if page is StationMode.HOLDING:
            assert gate.state is S.HOLDING, f"HOLD shown while the gate is {gate.state.value}"
        if page is StationMode.RELEASING:
            assert lift_starts_the_laser(gate), "LIFT shown while lifting would do nothing"


def advance(world: World, screen: Screen, seconds: float, *, supervise: bool) -> None:
    """As ``World.run``, with the screen stepped and checked after every turn."""
    end = world.clock.now() + seconds
    while world.clock.now() < end - 1e-9:
        world.loop.step()
        world.gates.append(world.gate)
        if supervise:
            world.station.tick()
        screen.check()
        world.clock.sleep(STEP)


def marks_of(sim: SimLmc | None) -> list[Any]:
    assert sim is not None
    return [e for e in sim.emissions if e.kind == "mark"]


@pytest.mark.parametrize("hold_s", [2.5, 4.0])
def test_the_screen_shows_the_gate_s_hold_and_lift_while_the_pass_blocks_after_its_answer(
    tmp_path: Path, hold_s: float
) -> None:
    """Added for the verifiers' start attack D2 of 2026-11-17 (probe_views3.py): the pass that
    answers the hold's journal request shows the hold first, then answers; status.json says
    HOLDING before the answer. Rewritten 2026-11-18 after review: this test used to pass by
    a LASER lamp that warned while the status, frozen by the blocked pass, still said
    HOLDING as the laser marked. There are no lamps now, and the screen draws the gate's own
    state: HOLD only while the gate holds, LIFT once the hold is done and recorded, and
    ENGRAVING while it marks, whatever the blocked supervisor still says."""
    world = World(tmp_path)
    screen = Screen(world)
    world.previewing()
    sim = world.sim
    world.press()
    world.run_until(S.HOLDING, 0.3, supervise=False)
    world.station._take_inbox()  # the pass answers the journal ... and blocks from here
    assert world.state() is JobState.MARKING
    assert world.station.status.mode is StationMode.HOLDING
    on_disk = json.loads(world.config.status_path.read_text(encoding="utf-8"))
    assert on_disk["mode"] == StationMode.HOLDING.value
    screen.check()
    assert screen.page is StationMode.HOLDING

    advance(world, screen, hold_s - 0.05, supervise=False)  # still blocked; the hold completes
    assert world.gate is S.RELEASING
    assert screen.page is StationMode.RELEASING  # LIFT: the record was answered and taken
    lift = world.clock.now()
    world.release()
    advance(world, screen, 0.5, supervise=False)  # still blocked
    marks = marks_of(sim)
    assert marks  # the release engraved, as it should
    assert all(e.start_time > lift for e in marks)
    assert world.station.status.mode is StationMode.HOLDING  # the supervisor never caught up
    assert screen.page is StationMode.MARKING


def test_a_journal_write_held_past_the_hold_shows_wait_until_the_record_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write that records the hold waits on the journal past the hold's two seconds: the
    gate is in RELEASING with nothing recorded, so lifting would engrave nothing. The screen
    shows WAIT, never LIFT, until the answer is taken; then LIFT, and the lift engraves."""
    world = World(tmp_path)
    screen = Screen(world)
    world.previewing()
    sim = world.sim
    real = world.store.transition
    held: list[object] = []

    def slow(job_id: str, attempt: int, to: JobState, detail: str = "") -> Job:
        if to is JobState.MARKING and not held:
            advance(world, screen, 2.4, supervise=False)  # the write waits, the gate goes on
            held.append(screen.page)
            assert world.gate is S.RELEASING
        return real(job_id, attempt, to, detail)

    monkeypatch.setattr(world.store, "transition", slow)
    world.press()
    advance(world, screen, 0.3, supervise=True)  # the pass takes the request, the write waits
    assert held == [stationd.WAIT]
    assert StationMode.HOLDING in screen.pages
    advance(world, screen, 0.1, supervise=True)  # the answer is taken
    assert screen.page is StationMode.RELEASING
    world.release()
    advance(world, screen, 1.0, supervise=True)
    assert marks_of(sim)


def test_an_earlier_hold_s_answer_never_shows_lift_for_a_new_hold(tmp_path: Path) -> None:
    """The first hold of a job is recorded and let go early; the supervisor then stalls
    through a second hold of the same job, whose request it never answers. The published
    answer has the same job's bytes but an earlier request: the screen shows WAIT, and the
    lift engraves nothing."""
    world = World(tmp_path)
    screen = Screen(world)
    world.previewing()
    sim = world.sim
    world.press()
    advance(world, screen, 0.5, supervise=True)  # the first hold, recorded
    first = world.station.hold_answer
    assert first is not None
    assert first.ok
    world.release()  # let go before the two seconds: nothing fires, the red box goes off
    advance(world, screen, 1.0, supervise=True)
    world.tap()  # the red box again
    advance(world, screen, 2.3, supervise=True)
    assert world.gate is S.PREVIEW
    world.press()  # the second hold; no pass runs from here
    advance(world, screen, 2.6, supervise=False)
    assert world.gate is S.RELEASING
    assert world.station.hold_answer == first
    assert world.requests.latest == first.request + 1
    assert screen.page == stationd.WAIT
    world.release()
    advance(world, screen, 1.0, supervise=False)
    assert marks_of(sim) == []


def test_a_hold_no_pass_answers_shows_hold_then_wait_and_engraves_nothing(tmp_path: Path) -> None:
    """No pass runs from the press on: the supervisor's status says PREVIEW throughout. The
    screen follows the gate: HOLD while it holds, WAIT once the hold is done unrecorded."""
    world = World(tmp_path)
    screen = Screen(world)
    world.previewing()
    sim = world.sim
    world.press()
    advance(world, screen, 2.6, supervise=False)
    assert world.gate is S.RELEASING
    assert world.station.status.mode is StationMode.PREVIEW
    assert StationMode.HOLDING in screen.pages
    assert screen.page == stationd.WAIT
    world.release()
    advance(world, screen, 1.0, supervise=False)
    assert marks_of(sim) == []


def test_a_whole_job_shows_the_gesture_s_pages_and_never_wait(tmp_path: Path) -> None:
    """In a job that goes as it should, WAIT never shows: the red box, the hold, the lift, the
    engraving, then the end, each from the gate as it happens."""
    world = World(tmp_path)
    screen = Screen(world)
    world.previewing()
    sim = world.sim
    advance(world, screen, 0.5, supervise=True)
    world.press()
    advance(world, screen, 2.5, supervise=True)
    world.release()
    advance(world, screen, 10.0, supervise=True)
    assert marks_of(sim)
    assert stationd.WAIT not in screen.pages
    order = [page for page, _run in itertools.groupby(screen.pages)]
    assert order == [
        StationMode.PREVIEW,
        StationMode.HOLDING,
        StationMode.RELEASING,
        StationMode.MARKING,
        StationMode.NOT_ARMED,
    ]


def test_a_screen_that_is_not_working_arms_nothing_and_says_so(tmp_path: Path) -> None:
    """Added 2026-11-18, after review: the screen is the only indicator, so a dead or dark
    one arms nothing, as lamps that may lie arm nothing; after its grace it is PROBLEM 6."""
    world = World(tmp_path, screen_healthy=lambda: False)
    world.add_local()
    world.wait_ready()
    world.run(6.0)
    world.switch_on()
    world.run(3.0)
    assert world.gate is not S.ARMED
    assert world.station.status.problem is None  # still within the screen's grace
    world.run(SCREEN_GRACE_S)
    status = world.station.status
    assert status.problem is Problem.STATION_ERROR
    assert status.problem_detail == SCREEN_BROKEN
    assert world.gate is not S.ARMED
    assert world.sim is not None
    assert world.sim.emissions == ()


def test_a_screen_that_stops_working_withdraws_the_armed_job(tmp_path: Path) -> None:
    healthy = [True]

    def check() -> bool:
        if healthy[0] is None:
            raise RuntimeError("the screen's thread is gone")
        return bool(healthy[0])

    world = World(tmp_path, screen_healthy=check)
    world.armed()
    healthy[0] = None  # type: ignore[call-overload]  a check that raises counts as False
    world.run(0.5)
    assert world.gate is S.SPENT
    assert world.sim is not None
    assert world.sim.emissions == ()


# ------------------------------------- the lift fires only under LIFT (M1, 2026-11-18)
#
# The review of 1289113 (its M1): a screen whose feeder thread stalled or kept failing during a
# hold left HOLD lit for up to 15 s, while the hold completed and a lift fired; its probe
# engraved 186 mark records under a frozen HOLD. Now the laser loop asks the screen at the lift
# whether LIFT was on the glass for this hold when the foot came up, and refuses the start
# when it was not.


class GlassRecorder(PageRecorder):
    """A screen whose panel says which frame it shows (``on_glass``), as the Mini PiTFT does.
    While ``stuck`` the panel keeps the frame it has: what the feeder sends then is taken but
    not on the glass, as when a write to the panel is slow or hangs."""

    def __init__(self) -> None:
        super().__init__()
        self.stuck = False
        self._glass: object = None

    def show(self, frame: object) -> None:
        super().show(frame)
        if not self.stuck:
            self._glass = frame

    @property
    def on_glass(self) -> object:
        return self._glass


def red_box_with_the_screen(tmp_path: Path, display: Any = None) -> tuple[World, Screen, SimLmc]:
    """A watched world whose job's red box traces, the screen stepping as its thread does,
    and the pedal up."""
    world = World(tmp_path, watched=True)
    screen = Screen(world, display)
    world.previewing()
    assert world.sim is not None
    return world, screen, world.sim


def test_a_screen_that_stalls_during_the_hold_never_lets_the_lift_fire(tmp_path: Path) -> None:
    """The review's probe, which engraved: the screen's thread stops half a second into the
    hold with HOLD on the glass. A second later the screen counts as not working, but a job in
    a hold is not withdrawn (addendum section 3). The hold completes and the operator lifts to
    back out, as the frozen HOLD says he may. The laser loop asks the screen whether LIFT is on
    the glass; it is not, so the start is refused and nothing engraves. The job, ARMED again,
    is then withdrawn: the screen is not working."""
    world, screen, sim = red_box_with_the_screen(tmp_path)
    world.press()
    world.run(0.5)
    assert world.gate is S.HOLDING
    assert screen.page is StationMode.HOLDING
    screen.frozen = True
    world.run(stationd.FEEDER_ALIVE_S + 0.05)
    assert not world.station._screen_ok()
    world.run_until(S.RELEASING, 2.5)
    lift = world.clock.now()
    world.release()
    world.run(1.0)

    assert screen.page is StationMode.HOLDING  # the frozen glass
    assert world.lift_asked == [False]
    assert marks_of(sim) == []
    assert emission_capable(sim, lift) == []
    assert world.gate is S.SPENT


@pytest.mark.parametrize("lift_at", [2.01, 2.1, 2.5, 4.9])
@pytest.mark.parametrize("frozen_at", [0.3, 1.0, 1.9, 1.99])
def test_a_screen_frozen_at_any_moment_of_the_hold_lets_no_lift_fire(
    tmp_path: Path, frozen_at: float, lift_at: float
) -> None:
    """The screen's thread stops ``frozen_at`` seconds after the press and the foot lifts at
    ``lift_at``: inside the release window or not, close behind the freeze or long after, the
    lift engraves nothing. A check of the beat's age alone would let a lift close behind a
    freeze through; the screen must have shown LIFT for this hold."""
    world, screen, sim = red_box_with_the_screen(tmp_path)
    pressed = world.clock.now()
    world.press()
    world.run(frozen_at)
    screen.frozen = True
    world.run(lift_at - (world.clock.now() - pressed))
    world.release()
    world.run(1.0)

    assert marks_of(sim) == []
    assert all(answer is False for answer in world.lift_asked)
    if lift_at >= 2.1:  # the hold had completed: the gate issued the start, the screen said no
        assert world.lift_asked == [False]


@pytest.mark.parametrize("lift_at", [2.1, 2.5, 4.9])
def test_a_working_screen_lets_the_lift_fire_under_lift(tmp_path: Path, lift_at: float) -> None:
    """The other side of the sweep: with the screen working, LIFT reaches the glass within a
    step of the hold completing, and the lift engraves."""
    world, screen, sim = red_box_with_the_screen(tmp_path)
    pressed = world.clock.now()
    world.press()
    world.run(lift_at - (world.clock.now() - pressed))
    assert screen.page is StationMode.RELEASING
    world.release()
    world.run(1.0)

    assert world.lift_asked == [True]
    assert marks_of(sim)


def test_a_screen_whose_steps_fail_in_the_hold_shows_its_fault_and_lets_no_lift_fire(
    tmp_path: Path,
) -> None:
    """Every step of the screen's thread raises from a second into the hold: the panel is given
    the fault frame at once, never left on HOLD, and the lift engraves nothing."""
    world, screen, sim = red_box_with_the_screen(tmp_path)
    world.press()
    world.run(1.0)
    assert screen.page is StationMode.HOLDING
    screen.failing = True
    world.run(0.1)
    assert screen.page == "screen fault"
    world.run_until(S.RELEASING, 1.5)
    world.release()
    world.run(1.0)

    assert world.lift_asked == [False]
    assert marks_of(sim) == []


def test_a_lift_before_lift_is_on_the_glass_engraves_nothing_and_the_next_hold_does(
    tmp_path: Path,
) -> None:
    """The panel says which frame it shows. LIFT is sent, but the panel still shows HOLD (a
    slow or hung write): the lift is refused, the station says why, and the job is armed
    again, since the screen still works. Once the panel keeps up, tap, hold and lift engrave."""
    display = GlassRecorder()
    world, screen, sim = red_box_with_the_screen(tmp_path, display)
    world.press()
    world.run(1.0)
    display.stuck = True
    world.run_until(S.RELEASING, 1.5)
    world.run(0.3)
    assert screen.page is StationMode.RELEASING  # sent
    assert display.on_glass is StationMode.HOLDING  # not on the glass
    world.release()
    world.run(1.0)  # and the foot stays up long enough for a clean tap

    assert world.lift_asked == [False]
    assert marks_of(sim) == []
    assert world.gate is S.ARMED  # row 24
    assert world.station.status.notice == SCREEN_DID_NOT_SHOW_LIFT

    display.stuck = False
    world.tap()
    assert world.gate is S.PREVIEW
    world.run(2.3)
    world.press()
    world.run(2.5)
    world.release()
    world.run(1.0)
    assert world.lift_asked == [False, True]
    assert marks_of(sim)


def test_a_foot_that_came_up_before_lift_reached_the_glass_engraves_nothing(
    tmp_path: Path,
) -> None:
    """The pedal's release is recognised only after its debounce, a few hundredths of a
    second after the foot came up. LIFT reaches the glass in between: the foot did not
    come up under LIFT, so the start is refused. The screen must have shown LIFT, without a
    break, since no later than the release's own time (the permit's ``issued_at``)."""
    display = GlassRecorder()
    world, screen, sim = red_box_with_the_screen(tmp_path, display)
    world.press()
    world.run(1.0)
    display.stuck = True  # the panel's write of LIFT will be late
    world.run_until(S.RELEASING, 1.5)
    world.run(0.3)
    assert display.on_glass is StationMode.HOLDING
    world.release()  # the foot comes up; the gate hears of it after the debounce
    world.loop.step()  # the first reading of the pedal up: the release's own time
    world.clock.sleep(STEP)
    assert world.gate is S.RELEASING
    display.stuck = False
    display.show(StationMode.RELEASING)  # the late write lands: LIFT on the glass now
    screen.check()
    beat = screen.feeder.beat
    assert beat is not None
    assert beat.page is StationMode.RELEASING  # LIFT is on the glass, but only from now
    world.run(0.5)

    assert world.lift_asked == [False]
    assert marks_of(sim) == []
    assert world.gate is S.ARMED


def test_a_hold_begun_while_the_screen_is_not_working_is_answered_no(tmp_path: Path) -> None:
    """The screen stops working between the supervisor's last pass and the press, before
    anything has withdrawn the red box. The pass that answers the hold's record answers no and
    writes nothing (gate row 18: back to PREVIEW), so the lift engraves nothing."""
    healthy = [True]
    world = World(tmp_path, screen_healthy=lambda: healthy[0])
    world.previewing()
    sim = world.sim
    healthy[0] = False
    world.press()
    world.run_until(S.HOLDING, 0.3, supervise=False)
    world.station._take_inbox()  # the pass that answers the record
    answer = world.station.hold_answer
    assert answer is not None
    assert not answer.ok
    assert world.state() is JobState.PREVIEWING  # nothing was written
    world.run(0.05, supervise=False)
    assert world.gate is S.PREVIEW
    world.run(2.5)
    world.release()
    world.run(1.0)
    assert marks_of(sim) == []


def test_with_the_screen_watched_a_whole_job_engraves_and_never_shows_wait(
    tmp_path: Path,
) -> None:
    """The honest path with the screen wired in as the service wires it: the hold, LIFT on the
    glass, the lift asked once and answered yes, the engraving, and WAIT never."""
    world, screen, sim = red_box_with_the_screen(tmp_path)
    world.press()
    world.run(2.5)
    assert screen.page is StationMode.RELEASING
    world.release()
    world.run(10.0)

    assert world.lift_asked == [True]
    assert marks_of(sim)
    assert stationd.WAIT not in screen.pages
    assert world.station.status.last_outcome is Outcome.DONE


def test_a_screen_whose_answer_raises_refuses_the_start_and_faults_nothing(
    tmp_path: Path,
) -> None:
    """The laser loop's question to the screen can only refuse: one that raises is a no,
    never a link fault, and the gate takes the job back to ARMED (row 24)."""
    world, screen, sim = red_box_with_the_screen(tmp_path)

    def broken(since: float, lifted_at: float) -> bool:
        raise RuntimeError("the screen's thread is gone")

    screen.feeder.shows_lift = broken  # type: ignore[method-assign]
    world.press()
    world.run(2.5)
    assert world.gate is S.RELEASING
    world.release()
    world.run(0.5)

    assert marks_of(sim) == []
    assert world.gate is S.ARMED
    assert world.loop.snapshot.fault_kind is None


class Service:
    """The whole station in this process (``run_station``) with the simulated laser, a local
    job waiting and the screen ``make_screen`` builds on the screen's thread; commands go as
    ``laserctl`` sends them. Every simulated board is kept (``boards``)."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        make_screen: Callable[[StationConfig], tuple[object, object]],
    ) -> None:
        self.boards: list[SimLmc] = []
        boards = self.boards

        class KeptSim(SimLmc):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                boards.append(self)

        monkeypatch.setattr(stationd, "SimLmc", KeptSim)
        data = document(tmp_path)
        data["display"]["kind"] = "st7789"
        self.config, _ = load(tmp_path, data)
        self.store = JobStore(self.config.journal_path)
        self.store.add_job(local_job(), SMALL)
        self.exits: list[int] = []
        self.result: dict[str, int] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(make_screen,), daemon=True)
        self._thread.start()

    def _run(self, make_screen: Callable[[StationConfig], tuple[object, object]]) -> None:
        self.result["code"] = stationd.run_station(
            self.config,
            stop=self._stop,
            notifier=Recorder(),
            exit_now=self.exits.append,
            make_screen=make_screen,
        )

    def status(self) -> dict[str, Any]:
        try:
            return dict(json.loads(self.config.status_path.read_text(encoding="ascii")))
        except (OSError, ValueError):
            return {}

    def ask(self, command: commands.Command) -> commands.CommandAnswer:
        command_id = commands.send_command(self.store, command)
        deadline = time.monotonic() + 10.0
        while True:
            try:
                answer = commands.wait_for_answer(
                    self.config.run_dir,
                    command_id,
                    timeout_s=max(0.0, deadline - time.monotonic()),
                )
                break
            except commands.CommandError:
                # Windows only: the answer file read while the station was replacing it
                # (a sharing violation; os.replace is atomic on the Pi). Read it again.
                assert time.monotonic() < deadline, f"no readable answer to {command}"
                time.sleep(0.02)
        assert answer is not None
        return answer

    def to_the_red_box(self) -> float:
        """Arm the job and start the red box; returns when ARMED was first seen."""
        wait_for(lambda: self.store.get_job("local-1", 1).state is JobState.READY, 30.0, "ready")
        assert self.ask(commands.SimPower(on=True)).ok
        wait_for(lambda: self.status().get("mode") == "not_armed", 10.0, "laser on")
        assert self.ask(commands.Arm()).ok
        wait_for(lambda: self.status().get("mode") == "armed", 10.0, "armed")
        armed_at = time.monotonic()
        time.sleep(1.2)  # the pedal up for up_before_s, and the warm-up over
        assert self.ask(commands.SimTap()).ok
        wait_for(lambda: self.status().get("mode") == "preview", 10.0, "preview")
        time.sleep(2.5)  # min_preview_s
        return armed_at

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(30.0)
        self.store.close()
        assert not self._thread.is_alive()
        assert self.exits == []
        assert self.result.get("code") == 0

    def marks(self) -> list[Any]:
        return [e for e in self.boards[-1].emissions if e.kind == "mark"]


@pytest.mark.slow
def test_the_service_refuses_the_lift_while_its_screen_is_stuck_on_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1 through ``run_station``, as the Pi runs it with the simulated laser and a recording
    panel: the screen's thread hangs drawing the hold's second frame, so HOLD stays on the
    panel. The simulated pedal is held 3 s, then lifted. The laser loop asks the screen,
    which never showed LIFT, and refuses the start: nothing is engraved, and the refusal is
    in the audit with its reason."""
    from laserstation.ui import display as ui_display  # noqa: PLC0415

    hang = threading.Event()
    holds: list[float] = []
    real = ui_display.render_small_frame

    def render(status: Any, *args: Any, **kwargs: Any) -> Any:
        if status.mode is StationMode.HOLDING:
            holds.append(time.monotonic())
            if len(holds) == 2:
                hang.wait(60)  # the screen's thread hangs, the first HOLD on the panel
        return real(status, *args, **kwargs)

    monkeypatch.setattr(ui_display, "render_small_frame", render)

    class Panel:
        size = (240, 135)
        rotation = 90
        healthy = True

        def show(self, frame: Any) -> None:
            pass

        def stay_lit(self, lit: bool) -> None:
            pass

        def close(self) -> None:
            pass

    service = Service(tmp_path, monkeypatch, lambda _config: (Panel(), NoButtons()))
    try:
        service.to_the_red_box()
        assert service.ask(commands.SimHold(seconds=3.0)).ok
        wait_for(lambda: len(holds) >= 2, 10.0, "the screen stuck on HOLD")
        time.sleep(4.0)  # the hold completes; at 3 s the foot comes up
        audit = service.store.recent_audit(500)
    finally:
        hang.set()
        service.stop()

    assert service.marks() == []
    kinds = [record["kind"] for record in audit]
    assert "permit_issued" in kinds  # the gate would have started the laser
    assert "engrave_started" not in kinds
    refused = [record["fields"]["detail"] for record in audit if record["kind"] == "start_refused"]
    assert refused == [SCREEN_DID_NOT_SHOW_LIFT]


@pytest.mark.slow
def test_the_service_engraves_under_lift_with_the_mini_pitft_as_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The honest path through ``run_station`` with the Mini PiTFT's own driver, over a fake SPI
    bus and gpiozero's mock pins, built as ``build_display`` builds it (the live bound
    included): the screen confirms LIFT from the panel's own ``on_glass``, the lift engraves
    the job to DONE with no refusal, and the backlight is never driven down from arming to
    DONE, however the feeder's beat and the 1 s live bound meet."""
    from dataclasses import asdict  # noqa: PLC0415

    from gpiozero.pins.mock import MockFactory, MockPWMPin  # noqa: PLC0415

    from laserstation.ui import display as ui_display  # noqa: PLC0415

    levels: list[tuple[float, float]] = []

    class Bus:
        max_speed_hz = 0
        mode = 0

        def writebytes2(self, data: Any) -> None:
            pass

        def close(self) -> None:
            pass

    class Panel(ui_display.St7789Display):
        """The real driver, with every backlight level it decides noted."""

        def _set_backlight(self, level: float, now: float | None = None) -> None:
            levels.append((time.monotonic(), level))
            super()._set_backlight(level, now)

        def _backlight_off(self) -> None:
            levels.append((time.monotonic(), 0.0))
            super()._backlight_off()

    def make_screen(config: StationConfig) -> tuple[object, object]:
        panel = Panel(
            **asdict(config.display.st7789),
            stale_after_s=stationd.STALE_AFTER_S,
            stale_live_s=stationd.STALE_LIVE_S,
            spi=Bus(),
            pin_factory=MockFactory(pin_class=MockPWMPin),
            sleep=lambda _s: None,
        )
        return panel, NoButtons()

    service = Service(tmp_path, monkeypatch, make_screen)
    try:
        armed_at = service.to_the_red_box()
        assert service.ask(commands.SimHold(seconds=2.5)).ok
        wait_for(lambda: service.status().get("last_outcome") == "done", 30.0, "done")
        done_at = time.monotonic()
        audit = service.store.recent_audit(500)
        job = service.store.get_job("local-1", 1)
    finally:
        service.stop()

    assert job is not None
    assert job.state is JobState.DONE
    assert service.marks()
    kinds = [record["kind"] for record in audit]
    assert "engrave_started" in kinds
    assert "start_refused" not in kinds
    live = [level for at, level in levels if armed_at <= at <= done_at]
    assert live, "the backlight was not driven while the pedal was live"
    assert set(live) == {1.0}


def test_a_journal_write_that_fails_during_the_hold_engraves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path)
    world.previewing()
    sim = world.sim
    assert sim is not None
    real = world.store.transition

    def failing(job_id: str, attempt: int, to: JobState, detail: str = "") -> Job:
        if to is JobState.MARKING:
            raise StoreError("The job database could not be written.")
        return real(job_id, attempt, to, detail)

    monkeypatch.setattr(world.store, "transition", failing)
    world.press()
    world.run(3.0)
    world.release()
    world.run(0.3)

    assert S.STARTING not in world.gates
    assert sim.emissions == ()
    assert world.station.status.problem is Problem.STATION_ERROR


def test_the_clock_stepping_backwards_during_the_hold_engraves_nothing(tmp_path: Path) -> None:
    """The station's clock (laser loop, link and supervisor) steps back half a second in the
    middle of a hold. The hold must not complete early or twice; the pedal reading the time
    go back is a fault, not a press."""
    world = World(tmp_path)
    world.previewing()
    sim = world.sim
    assert sim is not None
    world.press()
    world.run_until(S.HOLDING, 0.3)
    world.run(1.0)
    world.back_s = 0.5
    world.run(2.0)

    assert S.STARTING not in world.gates
    assert sim.emissions == ()


# ================================================================== arm and its refusals


def arm(world: World) -> commands.CommandAnswer:
    command_id = commands.send_command(world.store, commands.Arm())
    world.run(0.05)
    answer = commands.read_answer(world.config.run_dir, command_id)
    assert answer is not None
    return answer


def laser_on_not_fresh(world: World) -> None:
    world.switch_on()
    world.run_until(S.SPENT, 2.0)


def test_arm_with_no_job_ready_leaves_the_pedal_dead(tmp_path: Path) -> None:
    world = World(tmp_path)
    laser_on_not_fresh(world)

    answer = arm(world)

    assert answer.ok is False
    world.run(1.0)
    assert S.ARMED not in world.gates


def test_arm_for_an_order_with_passes_over_limit_leaves_the_pedal_dead(
    tmp_path: Path,
) -> None:
    """A spooled job whose custom passes exceed plan_limits is rejected at intake."""
    data = document(tmp_path)
    world = World(tmp_path, data=data)
    hot_passes = (
        {
            "name": "burn",
            "kind": "hatch",
            "power_pct": 100.0,
            "speed_mm_s": 10.0,
            "frequency_khz": 30.0,
            "line_spacing_mm": 0.01,
            "angle_deg": 45.0,
            "bidirectional": True,
        },
    )
    assert world.spool.write_job(replace(spool_job("j1"), passes=hot_passes))
    for _ in range(20):
        world.station.tick()
        time.sleep(0.02)
    laser_on_not_fresh(world)

    answer = arm(world)

    assert world.state("j1") is JobState.REJECTED
    assert answer.ok is False
    world.run(1.0)
    assert S.ARMED not in world.gates


def test_arm_for_a_plan_that_fails_check_plan_leaves_the_pedal_dead(tmp_path: Path) -> None:
    """The child process (untrusted) hands back a plan below the power floor, with bytes that
    match it. The trusted process must fail it before any offer."""

    def weak(job, artwork, profile, jig, field, settings, limits, **kwargs) -> Prepared:
        honest = prepare_here(job, artwork, profile, jig, field, settings, limits)
        params = LaserParams(power_pct=5.0, speed_mm_s=1200.0, frequency_khz=45.0)
        passes = tuple(PlanPass(p.name, params, p.paths) for p in honest.plan.passes)
        plan = replace(honest.plan, passes=passes, digest=plan_digest(passes, honest.plan.preview))
        return Prepared(
            plan=plan,
            mark=compile_mark(plan, field, settings),
            preview=compile_preview(plan, field, settings),
        )

    world = World(tmp_path, prepare=weak)
    world.add_local()
    wait_for(lambda: world.station.tick() or world.state() is not JobState.QUEUED, 30.0, "prepared")
    laser_on_not_fresh(world)

    answer = arm(world)

    assert world.state() is JobState.FAILED
    assert answer.ok is False
    world.run(1.0)
    assert S.ARMED not in world.gates


def child_returning(change: Callable[[Prepared], tuple[tuple, tuple]]) -> Callable[..., Prepared]:
    """A worker child (untrusted) that makes the honest plan, changes its passes and preview
    with ``change``, and hands back a plan and bytes that agree with each other."""

    def prepare(job, artwork, profile, jig, field, settings, limits, **kwargs) -> Prepared:
        honest = prepare_here(job, artwork, profile, jig, field, settings, limits)
        passes, preview = change(honest)
        plan = replace(
            honest.plan, passes=passes, preview=preview, digest=plan_digest(passes, preview)
        )
        return Prepared(
            plan=plan,
            mark=compile_mark(plan, field, settings),
            preview=compile_preview(plan, field, settings),
        )

    return prepare


def prepared_outcome(tmp_path: Path, prepare: Callable[..., Prepared]) -> Job:
    desk = Desk(tmp_path, prepare=prepare)
    assert desk.spool.write_job(spool_job("j1"))

    def settled() -> bool:
        desk.station.tick()
        job = desk.store.get_job("j1", 1)
        return job is not None and job.state is not JobState.QUEUED

    wait_for(settled, 30.0, "j1 prepared or failed")
    job = desk.store.get_job("j1", 1)
    assert job is not None
    return job


def test_an_honest_child_plan_is_made_ready(tmp_path: Path) -> None:
    """The control for the two tests below: the child's honest plan, passed through the same
    rebuilding, is made READY. If this fails, so does everything else, for another reason."""
    job = prepared_outcome(tmp_path, child_returning(lambda h: (h.plan.passes, h.plan.preview)))

    assert job.state is JobState.READY, job.detail


def test_a_red_dot_outline_away_from_the_marks_is_never_made_ready(tmp_path: Path) -> None:
    """The child (untrusted, it parses hostile artwork) hands back a plan whose preview
    outline is 30 mm to the side of its marks, with bytes that match that plan. The trusted
    checks hold the red dot's bytes to ``plan.preview`` (SafeLink) and the marks to the plan's
    passes, but nothing holds ``plan.preview`` to the marks: the operator lines the blank up
    with a red outline in one place and the laser marks another (model.py: "The plan the red
    dot previews is the plan that is engraved"; jobs.md: the preview is the engraving's
    bounding box)."""

    def shifted(honest: Prepared) -> tuple[tuple, tuple]:
        moved = tuple((x + 30.0, y) for x, y in honest.plan.preview)
        return honest.plan.passes, moved

    job = prepared_outcome(tmp_path, child_returning(shifted))

    assert job.state is JobState.FAILED, (
        f"a preview 30 mm away from the marks was made {job.state.value}"
    )


def test_the_laser_marks_inside_the_outline_the_red_dot_showed(tmp_path: Path) -> None:
    """The same hostile child, end to end on the simulator: tap, wait, hold. Every mark must
    lie inside the outline the red dot traced (1 mm of slack)."""

    def shifted(honest: Prepared) -> tuple[tuple, tuple]:
        moved = tuple((x + 30.0, y) for x, y in honest.plan.preview)
        return honest.plan.passes, moved

    world = World(tmp_path, prepare=child_returning(shifted))
    world.add_local()
    wait_for(lambda: world.station.tick() or world.state() is not JobState.QUEUED, 30.0, "prepared")
    if world.state() is not JobState.READY:
        return  # refused before any offer: nothing can be marked
    world.engraving()
    world.run(10.0, lambda: world.gate is S.SPENT)
    sim = world.sim
    assert sim is not None

    red_dot_lists = [
        list(iter_packet(record.data))
        for record in sim.records
        if record.kind == "list"
        and not any(opcode == op.listMarkTo for opcode, _ in iter_packet(record.data))
    ]
    traced = [
        (params[0], params[1])
        for commands_in_list in red_dot_lists
        for opcode, params in commands_in_list
        if opcode == op.listJumpTo and (params[0], params[1]) != (0x8000, 0x8000)
    ]
    assert traced, "the red dot traced nothing"
    marked = [point for e in sim.emissions for point in (e.start, e.end)]
    assert marked, "nothing was marked"
    slack = round(65536 / world.config.field.field_size_mm)  # 1 mm in galvo units
    low = (min(p[0] for p in traced) - slack, min(p[1] for p in traced) - slack)
    high = (max(p[0] for p in traced) + slack, max(p[1] for p in traced) + slack)
    outside = [p for p in marked if not (low[0] <= p[0] <= high[0] and low[1] <= p[1] <= high[1])]
    assert outside == [], (
        f"{len(outside)} of {len(marked)} mark ends lie outside the red outline "
        f"{low}..{high}; the first is {outside[0]}"
    )


def test_laser_settings_other_than_the_materials_are_never_made_ready(tmp_path: Path) -> None:
    """The child hands back a plan at 95 % power where the material says 50 %, inside every
    limit of check_plan. AGENTS.md rule 9: power, speed and frequency come only from the
    station's own configuration; the trusted process never compares them with it."""

    def hotter(honest: Prepared) -> tuple[tuple, tuple]:
        passes = tuple(
            PlanPass(p.name, replace(p.params, power_pct=95.0), p.paths) for p in honest.plan.passes
        )
        return passes, honest.plan.preview

    job = prepared_outcome(tmp_path, child_returning(hotter))

    assert job.state is JobState.FAILED, (
        f"95 % power where the material says 50 % was made {job.state.value}"
    )


def test_arm_with_lamps_that_may_be_lying_leaves_the_pedal_dead(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.add_local()
    world.wait_ready()
    laser_on_not_fresh(world)
    world.indicator.healthy = False

    answer = arm(world)

    assert answer.ok is False
    world.run(1.0)
    assert S.ARMED not in world.gates


def test_arm_during_a_pedal_fault_leaves_the_pedal_dead(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.add_local()
    world.wait_ready()
    laser_on_not_fresh(world)
    assert arm(world).ok is True
    world.run_until(S.ARMED, 1.0)
    world.run(0.6)
    world.press()  # held down: stuck
    world.run_until(S.FAULT, 12.0)
    world.gates.clear()

    answer = arm(world)

    assert answer.ok is False
    world.run(1.0)
    assert S.ARMED not in world.gates


def test_two_arms_at_once_offer_the_job_once(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.add_local()
    world.wait_ready()
    laser_on_not_fresh(world)
    first = commands.send_command(world.store, commands.Arm())
    second = commands.send_command(world.store, commands.Arm())

    world.run(0.5)

    answers = [commands.read_answer(world.config.run_dir, i) for i in (first, second)]
    assert [a.ok for a in answers if a is not None] == [True, False]
    entered = [
        later
        for earlier, later in itertools.pairwise(world.gates)
        if later is S.ARMED and earlier is not S.ARMED
    ]
    assert len(entered) == 1


def test_a_spooled_dark_trial_grid_is_rejected_and_never_armed(
    tmp_path: Path,
) -> None:
    """A dark-mark trial may only come from laserctl testgrid, never from the spool."""
    data = document(tmp_path)
    desk = Desk(tmp_path, data=data)
    dark_json = json.dumps(
        {
            "format": "laserstation-grid-1",
            "grid_id": "DARK",
            "rows": {"name": "power_pct", "values": [50.0]},
            "columns": {"name": "speed_mm_s", "values": [500.0]},
            "base": {
                "name": "fill",
                "kind": "hatch",
                "params": {
                    "power_pct": 50.0,
                    "speed_mm_s": 500.0,
                    "frequency_khz": 45.0,
                    "pulse_width_ns": None,
                },
                "line_spacing_mm": 0.04,
                "angle_deg": 45.0,
                "bidirectional": True,
            },
            "label": {
                "name": "label",
                "kind": "contour",
                "params": {
                    "power_pct": 50.0,
                    "speed_mm_s": 1000.0,
                    "frequency_khz": 45.0,
                    "pulse_width_ns": None,
                },
                "line_spacing_mm": 0.05,
                "angle_deg": 0.0,
                "bidirectional": True,
            },
            "cell_mm": 5.0,
            "gap_mm": 1.0,
            "origin_face_mm": [10.0, 12.0],
            "dark_trial": True,
        }
    )
    assert desk.spool.write_job(replace(spool_job("j1", kind="test"), test_spec=dark_json))
    wait_for(lambda: (desk.station.tick(), desk.store.get_job("j1", 1) is not None)[1], 10.0, "j1")

    desk.now += 1.0
    desk.gate("attached", S.OFFLINE, S.IDLE, fresh=True)

    assert desk.store.get_job("j1", 1).state is JobState.REJECTED
    assert desk.loop.offers == []


# ============================================================ what the operator is told


def test_a_journal_read_error_while_engraving_does_not_report_fault_and_laser_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the laser engraves, one read of the journal fails. The supervisor then builds a
    status of its own: mode FAULT, laser not connected, no job. status.json, the station block
    for the backend and the lamps say so while the laser is emitting: the LASER lamp shows a
    counted problem code with dark gaps instead of being lit (ui.md)."""
    desk = Desk(tmp_path)
    desk.loop.snapshot = snapshot(
        S.ENGRAVING,
        job_digest="ab" * 32,
        link_mode=LinkMode.ENGRAVING,
        heartbeat=desk.now,
        progress=0.3,
    )

    def unreadable(*_args: object, **_kwargs: object) -> list[Job]:
        raise StoreError("The job database could not be read.")

    monkeypatch.setattr(desk.store, "list_jobs", unreadable)
    desk.station.tick()

    status = desk.station.status
    assert status.laser_connected is True
    assert status.mode is StationMode.MARKING
    assert desk.indicator.frames[-1].laser is Blink.ON
    written = json.loads(desk.config.status_path.read_text(encoding="ascii"))
    assert written["mode"] == "marking"
    assert written["laser_connected"] is True


def test_after_the_laser_loop_stops_the_backend_is_not_told_the_pedal_is_live(
    tmp_path: Path,
) -> None:
    """The laser loop stops (SIGTERM, or its thread dying) while a job is armed. The gate's
    Shutdown leaves its state as it was, so the last status the station writes for the
    fetcher on its way out still says "armed" and "Tap the pedal", for the two minutes the
    fetcher keeps trusting it, while the pedal is dead and the service is gone."""
    world = World(tmp_path)
    world.armed()

    world.loop.request_stop()
    world.loop.step()
    world.station.finish()

    block = world.spool_station()
    assert block["mode"] not in LIVE_MODES, block
    assert world.sim is not None
    assert_left_safe(world.sim)


def test_a_restart_that_interrupted_a_job_does_not_show_its_problem_while_the_pedal_is_live(
    tmp_path: Path,
) -> None:
    """stationd restarted after a crash that interrupted an engraving, with the laser off.
    At the next power-on the waiting job is armed (the pedal is live) and at the same moment
    the station shows JOB_INTERRUPTED, whose sentence tells the operator to switch the laser
    off and look at the blank; ui.md says that problem clears by switching the laser off,
    which happened before this power-on. The status contradicts itself.

    (Corrected by the fixer. The attacker offered two rules and this test asserted one of
    them, an offer at that power-on. The documents are silent, and where they are silent the
    station does nothing and says why: the first power-on after such a restart arms nothing
    and shows JOB_INTERRUPTED with its sentence; the switch-off it asks for clears it, and the
    next power-on arms the waiting job with no problem shown. What the attacker's test
    guarded, the pedal never live while JOB_INTERRUPTED is shown, is asserted at both
    power-ons.)"""
    interrupted = replace(
        local_job("old"), state=JobState.INTERRUPTED, detail="The station restarted."
    )
    desk = Desk(tmp_path, recovered=(interrupted,))
    assert desk.spool.write_job(spool_job("j1"))
    desk.ready("j1")

    desk.now += 1.0
    desk.gate("attached", S.OFFLINE, S.IDLE, fresh=True)
    assert desk.loop.offers == []
    status = desk.station.status
    assert status.mode.value not in LIVE_MODES
    assert status.problem is Problem.JOB_INTERRUPTED
    assert "switch the laser off" in status.message.lower()

    desk.gate("detached", S.IDLE, S.OFFLINE)
    desk.now += 6.0
    desk.gate("attached", S.OFFLINE, S.IDLE, fresh=True)
    assert len(desk.loop.offers) == 1
    digest = desk.loop.offers[0][0].digest
    desk.gate("armed", S.IDLE, S.ARMED, digest=digest)

    status = desk.station.status
    assert status.mode is StationMode.ARMED
    assert status.problem is not Problem.JOB_INTERRUPTED, status.message


@pytest.mark.parametrize(
    "problem",
    [
        Problem.PEDAL,
        Problem.LASER_LINK,
        Problem.JOB_INTERRUPTED,
        Problem.NOT_COMMISSIONED,
        Problem.STATION_ERROR,
    ],
)
def test_every_problem_is_shown_the_same_way_by_every_view(
    tmp_path: Path, problem: Problem
) -> None:
    """status.json, laserctl status, the station block for the backend and the lamps name the
    same problem, with the same flash count, and none of them says the pedal is live."""
    data = document(tmp_path)
    recovered: tuple[Job, ...] = ()
    if problem is Problem.NEEDS_CALIBRATION:
        data["materials"]["gold"]["calibrated"] = False
    if problem is Problem.NOT_COMMISSIONED:
        data = hardware(data)
        data["commissioned"] = False
    if problem is Problem.JOB_INTERRUPTED:
        recovered = (replace(local_job("old"), state=JobState.INTERRUPTED),)
    desk = Desk(tmp_path, data=data, prepare=refuse_to_prepare, recovered=recovered)
    if problem is Problem.NEEDS_CALIBRATION:
        assert desk.spool.write_job(spool_job("j1"))
    state = {
        Problem.PEDAL: S.FAULT,
        Problem.LASER_LINK: S.FAULT,
        Problem.JOB_INTERRUPTED: S.SPENT,
    }.get(problem, S.OFFLINE)
    desk.loop.snapshot = snapshot(
        state,
        heartbeat=desk.now,
        fault_kind={Problem.PEDAL: "pedal", Problem.LASER_LINK: "link"}.get(problem),
    )
    if problem is Problem.STATION_ERROR:
        desk.indicator.healthy = False
        desk.now += 3.0  # past the lamps' grace at start
    if problem is Problem.NEEDS_CALIBRATION:
        # The new job's artwork is checked in a child process, and a pass waits for it at
        # most 0.2 s. Two passes were enough on the dev PC, where a child starts in about
        # 0.3 s; on the Pi it takes longer. So pass until the job is stored.
        def stored() -> bool:
            desk.station.tick()
            return desk.store.get_job("j1", 1) is not None

        wait_for(stored, 60.0, "j1 stored")
    desk.station.tick()
    desk.station.tick()

    written = json.loads(desk.config.status_path.read_text(encoding="ascii"))
    block = desk.spool.read_status()
    assert block is not None
    lines: list[str] = []
    with station_lock(desk.config.run_dir):
        cli.main(
            ["--config", str(desk.toml), "status"],
            env=cli.CliEnv(out=lines.append, err=lines.append),
        )
    flashes = {
        Problem.PEDAL: 1,
        Problem.LASER_LINK: 2,
        Problem.JOB_INTERRUPTED: 3,
        Problem.NEEDS_CALIBRATION: 4,
        Problem.NOT_COMMISSIONED: 5,
        Problem.STATION_ERROR: 6,
    }[problem]
    assert written["problem"] == problem.value
    assert block.station["problem"] == problem.value
    assert any(line.startswith(f"Problem {flashes}:") for line in lines), lines
    assert desk.indicator.frames[-1].laser_count == flashes
    assert written["mode"] not in LIVE_MODES
    assert block.station["mode"] == written["mode"]


@pytest.mark.parametrize("fault", ["pedal", "link"])
def test_a_fault_is_shown_the_same_way_everywhere(tmp_path: Path, fault: str) -> None:
    world = World(tmp_path)
    world.armed()
    world.run(0.6)
    if fault == "pedal":
        world.press()
        world.run_until(S.FAULT, 12.0)
        expected = Problem.PEDAL
    else:
        assert world.sim is not None
        world.sim.vanish()  # USB lost, the controller still listed (power stays on)
        world.run_until(S.FAULT, 1.0)
        expected = Problem.LASER_LINK
    world.run(0.05)

    flashes = {Problem.PEDAL: 1, Problem.LASER_LINK: 2}[expected]
    assert world.status_file()["problem"] == expected.value
    assert world.spool_station()["problem"] == expected.value
    assert world.indicator.frames[-1].laser_count == flashes
    with station_lock(world.config.run_dir):
        said = world.laserctl_status()
    assert any(line.startswith(f"Problem {flashes}:") for line in said), said
    assert world.status_file()["mode"] not in LIVE_MODES


# ================================================================ start-up and shutdown


class FailingUsb:
    """A USB module that records any use and refuses it."""

    def __init__(self) -> None:
        self.touched: list[str] = []

    def find(self, *args: object, **kwargs: object) -> object:
        self.touched.append("find")
        raise AssertionError("the controller must never be opened here")

    def __getattr__(self, name: str) -> object:
        self.touched.append(name)
        raise AssertionError(f"the USB module was used: {name}")


def sysfs_with_controller(tmp_path: Path) -> Path:
    root = tmp_path / "sysfs"
    device = root / "1-1"
    device.mkdir(parents=True)
    (device / "idVendor").write_text("9588\n", encoding="ascii")
    (device / "idProduct").write_text("9899\n", encoding="ascii")
    return root


class Recorder:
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


def run_for(config: StationConfig, seconds: float, **kwargs: Any) -> int:
    stop = threading.Event()
    result: dict[str, int] = {}
    kwargs.setdefault("notifier", Recorder())
    kwargs.setdefault("exit_now", lambda code: result.setdefault("exit_now", code))

    def target() -> None:
        result["code"] = stationd.run_station(config, stop=stop, **kwargs)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    time.sleep(seconds)
    stop.set()
    thread.join(15.0)
    assert not thread.is_alive()
    assert "exit_now" not in result
    return result["code"]


def test_hardware_mode_not_commissioned_never_opens_the_controller(tmp_path: Path) -> None:
    data = hardware(document(tmp_path))
    data["commissioned"] = False
    data["mark_button"] = "unknown"
    data["replays_by_itself"] = "unknown"
    config, _ = load(tmp_path, data)
    usb = FailingUsb()

    code = run_for(config, 2.5, usb_core=usb, sysfs_root=sysfs_with_controller(tmp_path))

    assert code == 0
    assert usb.touched == []


@pytest.mark.parametrize(
    "change",
    [
        {"replays_by_itself": "unknown"},
        {"replays_by_itself": "yes"},
        {"mark_button": "unknown"},
    ],
)
def test_a_configuration_file_that_is_not_safe_to_commission_never_starts(
    tmp_path: Path, change: dict[str, str]
) -> None:
    data = hardware(document(tmp_path))
    data.update(change)
    path = tmp_path / "station.toml"
    write_toml(path, data)

    assert stationd.main(["--config", str(path)]) == stationd.CONFIG_ERROR_EXIT


@pytest.mark.parametrize(
    "change",
    [
        {"replays_by_itself": "yes"},
        {"replays_by_itself": "unknown"},
        {"mark_button": "unknown"},
    ],
)
def test_the_service_itself_never_opens_a_controller_that_replays_or_has_a_live_button(
    tmp_path: Path, change: dict[str, str]
) -> None:
    """run_station takes a StationConfig and trusts that it came through the file loader.
    Built any other way (dataclasses.replace, a future caller), a commissioned hardware
    configuration whose controller replays lists by itself, or whose Mark button is
    undecided, opens the controller: build_laser looks only at ``commissioned``."""
    config, _ = load(tmp_path, hardware(document(tmp_path)))
    config = replace(config, **change)  # type: ignore[arg-type]
    usb = FailingUsb()

    run_for(config, 2.5, usb_core=usb, sysfs_root=sysfs_with_controller(tmp_path))

    assert usb.touched == []


def start_service(
    config: StationConfig,
) -> tuple[threading.Thread, threading.Event, dict[str, int], list[int]]:
    stop = threading.Event()
    result: dict[str, int] = {}
    exits: list[int] = []

    def target() -> None:
        result["code"] = stationd.run_station(
            config, stop=stop, notifier=Recorder(), exit_now=exits.append
        )

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, stop, result, exits


def test_one_hand_written_command_row_ends_the_station_service(tmp_path: Path) -> None:
    """The service-level effect of the command row that is not JSON: stationd stops with
    FAILED_EXIT (and an engraving under way would be interrupted)."""
    config, _ = load(tmp_path, document(tmp_path))
    thread, stop, result, exits = start_service(config)
    try:
        wait_for(config.status_path.exists, 20.0, "the service running")
        connection = sqlite3.connect(config.journal_path)
        with connection:
            connection.execute(
                "INSERT INTO commands (at, name, args) VALUES (?, ?, ?)",
                ("2026-11-16T00:00:00Z", "sim_tap", "{"),
            )
        connection.close()
        thread.join(3.0)
        still_running = thread.is_alive()
    finally:
        stop.set()
        thread.join(15.0)

    assert still_running, f"stationd stopped with exit code {result.get('code')}"
    assert exits == []


def test_a_flood_of_valid_jobs_from_the_fetcher_does_not_end_the_station_service(
    tmp_path: Path,
) -> None:
    """The service-level effect of the 20 heavy jobs: the supervisor's heartbeat is older
    than 5 s, the watchdog stops the laser and ends the process (exit code 1), which would
    interrupt an engraving under way."""
    config, _ = load(tmp_path, document(tmp_path))
    spool = Spool(config.spool_dir)
    for number in range(20):
        assert spool.write_job(spool_job(f"heavy{number}", artwork=HEAVY))
    thread, stop, result, exits = start_service(config)
    try:
        thread.join(14.0)
        still_running = thread.is_alive()
    finally:
        stop.set()
        thread.join(30.0)

    assert exits == [], f"the watchdog ended the station (exit code {exits})"
    assert still_running, f"stationd stopped with exit code {result.get('code')}"


def test_a_missing_journal_with_its_marker_runs_no_laser_and_makes_no_journal(
    tmp_path: Path,
) -> None:
    config, _ = load(tmp_path, document(tmp_path))
    config.journal_marker_path.write_text("2026-11-15T00:00:00Z station.db\n", encoding="ascii")
    built: list[object] = []

    def make_laser(*args: object, **kwargs: object) -> object:
        built.append(args)
        raise AssertionError("no laser side may be built")

    stop = threading.Event()
    result: dict[str, int] = {}
    thread = threading.Thread(
        target=lambda: result.setdefault(
            "code",
            stationd.run_station(config, stop=stop, notifier=Recorder(), make_laser=make_laser),
        ),
        daemon=True,
    )
    thread.start()
    wait_for(config.status_path.exists, 10.0, "status.json")
    shown = json.loads(config.status_path.read_text(encoding="ascii"))
    stop.set()
    thread.join(10.0)

    assert built == []
    assert not config.journal_path.exists()
    assert shown["problem"] == "station_error"
    assert shown["mode"] not in LIVE_MODES
    assert result["code"] == 0


def test_a_stale_lock_file_from_a_dead_process_does_not_stop_the_service(tmp_path: Path) -> None:
    config, _ = load(tmp_path, document(tmp_path))
    (config.run_dir / stationd.LOCK_NAME).write_text("12345 left behind\n", encoding="ascii")

    lock = stationd.take_lock(config.run_dir)

    assert lock is not None
    try:
        assert stationd.take_lock(config.run_dir) is None  # a second copy is refused
    finally:
        lock.release()


def test_a_lock_that_is_a_folder_stops_the_service_before_anything_is_built(
    tmp_path: Path,
) -> None:
    config, _ = load(tmp_path, document(tmp_path))
    (config.run_dir / stationd.LOCK_NAME).mkdir()

    def make_laser(*args: object, **kwargs: object) -> object:
        raise AssertionError("no laser side may be built")

    code = stationd.run_station(
        config, stop=threading.Event(), notifier=Recorder(), make_laser=make_laser
    )

    assert code == stationd.FAILED_EXIT


@pytest.mark.parametrize("stage", ["armed", "preview", "holding", "marking"])
def test_a_stop_at_each_stage_ends_with_the_exit_sequence_and_nothing_emits_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """stationd in simulated mode, worked through the journal as laserctl does. At each stage
    the stop signal is given. Afterwards the simulator's record ends with the exit sequence,
    the board holds nothing that can emit, and running it on for 3 s marks nothing more."""
    boards: list[SimLmc] = []

    class KeptSim(SimLmc):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            boards.append(self)

    monkeypatch.setattr(stationd, "SimLmc", KeptSim)
    data = document(tmp_path)
    data["gate"]["warmup_s"] = 0.0
    config, _ = load(tmp_path, data)
    store = JobStore(config.journal_path)
    store.add_job(local_job(), SMALL)
    exits: list[int] = []
    stop = threading.Event()
    result: dict[str, int] = {}

    def target() -> None:
        result["code"] = stationd.run_station(
            config, stop=stop, notifier=Recorder(), exit_now=exits.append
        )

    thread = threading.Thread(target=target, daemon=True)
    thread.start()

    def mode() -> str | None:
        try:
            return json.loads(config.status_path.read_text(encoding="ascii"))["mode"]
        except (OSError, ValueError, KeyError):
            return None

    def ask(command: commands.Command) -> commands.CommandAnswer:
        command_id = commands.send_command(store, command)
        answer = commands.wait_for_answer(config.run_dir, command_id, timeout_s=10.0)
        assert answer is not None
        return answer

    try:
        wait_for(lambda: store.get_job("local-1", 1).state is JobState.READY, 30.0, "ready")
        assert ask(commands.SimPower(on=True)).ok
        wait_for(lambda: mode() == "not_armed", 10.0, "laser on")
        assert ask(commands.Arm()).ok
        wait_for(lambda: mode() == "armed", 10.0, "armed")
        if stage != "armed":
            time.sleep(0.8)  # the pedal up for up_before_s since ARMED
            assert ask(commands.SimTap()).ok
            wait_for(lambda: mode() == "preview", 10.0, "preview")
        if stage in ("holding", "marking"):
            time.sleep(2.5)  # min_preview_s
            assert ask(commands.SimHold(seconds=4.0)).ok
            wait_for(lambda: mode() in ("holding", "marking"), 10.0, "hold")
        if stage == "marking":
            wait_for(lambda: mode() == "marking", 10.0, "marking")
            time.sleep(0.3)
    finally:
        stop.set()
        stopped_at = time.monotonic()
        thread.join(20.0)
        store.close()

    assert not thread.is_alive()
    assert result.get("code") == 0
    assert exits == []
    board = boards[-1]
    late = [e for e in board.emissions if e.start_time > stopped_at + 0.5]
    assert late == [], late[:3]
    singles = [r for r in board.records if r.kind == "single"]
    assert [(r.opcode, tuple(r.data)[:1]) for r in singles[-2:]] == [
        (op.Fiber_SetMo, (0,)),
        (op.WritePort, (0,)),
    ]
    count = len(board.emissions)
    board.clock.sleep(3.0)
    assert len(board.emissions) == count
    assert_left_safe(board)


@pytest.mark.parametrize("stage", ["armed", "preview", "holding", "marking"])
def test_the_laser_thread_dying_at_each_stage_leaves_the_board_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    world = World(tmp_path)
    {
        "armed": world.armed,
        "preview": world.previewing,
        "holding": world.holding,
        "marking": world.engraving,
    }[stage]()
    sim = world.sim
    assert sim is not None

    def dies() -> None:
        raise SystemExit("the laser thread dies")

    monkeypatch.setattr(world.loop, "step", dies)
    with pytest.raises(SystemExit):
        world.loop.run()
    died_at = world.clock.now()
    world.station.finish()
    count = len(sim.emissions)
    world.clock.sleep(3.0)

    assert len(sim.emissions) == count
    assert all(e.start_time <= died_at for e in sim.emissions)
    assert_left_safe(sim)
    if stage == "marking":
        assert world.state() is JobState.INTERRUPTED


# ==================================================================== safeoff and doctor


def test_safeoff_twice_with_and_without_a_controller_sends_nothing_that_can_emit(
    tmp_path: Path,
) -> None:
    config, _ = load(tmp_path, hardware(document(tmp_path)))
    clock = SimClock()
    board = SimLmc(clock, SimOptions(idle_inputs=IDLE_WORD))
    opened: list[str] = []

    def transport() -> SimLmc:
        opened.append("board")
        return board

    def never() -> SimLmc:
        raise AssertionError("no controller is there to open")

    assert safe_off(config, present=lambda: False, make_transport=never) == 0
    assert (
        safe_off(
            config,
            present=lambda: True,
            make_transport=transport,
            clock=clock.now,
            sleep=clock.sleep,
        )
        == 0
    )
    assert (
        safe_off(
            config,
            present=lambda: True,
            make_transport=transport,
            clock=clock.now,
            sleep=clock.sleep,
        )
        == 0
    )
    assert safe_off(config, present=lambda: False, make_transport=never) == 0

    assert opened == ["board", "board"]
    assert emission_capable(board) == []
    assert board.emissions == ()
    clock.sleep(3.0)
    assert board.emissions == ()
    assert_left_safe(board)


def test_safeoff_does_nothing_in_simulated_mode_or_before_commissioning(tmp_path: Path) -> None:
    def never() -> SimLmc:
        raise AssertionError("nothing may be opened")

    simulated, _ = load(tmp_path, document(tmp_path))
    data = hardware(document(tmp_path))
    data["commissioned"] = False
    path = tmp_path / "not-commissioned.toml"
    write_toml(path, data)
    not_commissioned = load_station_config(path)

    for config in (simulated, not_commissioned):
        assert safe_off(config, present=lambda: True, make_transport=never) == 0


def test_safeoff_does_not_open_the_controller_while_the_station_holds_its_lock(
    tmp_path: Path,
) -> None:
    """``python -m laserstation.safeoff`` (addendum section 1) looks at nothing but sysfs.
    Run while the station service or a doctor command holds the controller, it opens the
    controller again and sends the safe state, init and the harmless list into the middle of
    their session. ``laserctl safe-off`` refuses in that case; the module does not."""
    config, _ = load(tmp_path, hardware(document(tmp_path)))
    clock = SimClock()
    board = SimLmc(clock, SimOptions(idle_inputs=IDLE_WORD))
    opened: list[str] = []

    def transport() -> SimLmc:
        opened.append("board")
        return board

    with station_lock(config.run_dir):
        safe_off(
            config,
            present=lambda: True,
            make_transport=transport,
            clock=clock.now,
            sleep=clock.sleep,
        )

    assert opened == []


DOCTOR_COMMANDS = [
    ["connect"],
    ["inputs", "--seconds", "1"],
    ["pedal-learn", "--phase-seconds", "2"],
    ["redlight", "on", "--seconds", "1"],
    ["redlight", "off"],
    ["square", "--mm", "100", "--seconds", "1"],
    ["arrow", "--seconds", "1"],
    ["timing"],
    ["stop-test"],
    ["remark-test", "--seconds", "10"],
]


class Bench:
    """A simulated controller on virtual time for the doctor, with the pedal on the board's
    ReMark input as well, so a press replays whatever list the board holds."""

    def __init__(self, tmp_path: Path) -> None:
        self.clock = SimClock()
        self.sim = SimLmc(self.clock, SimOptions(idle_inputs=IDLE_WORD, remark_bit=PEDAL_BIT))
        self.lines: list[str] = []
        self.opened = 0
        self.env = doctor.DoctorEnv(
            open_transport=self._transport,
            clock=self.clock.now,
            sleep=self.clock.sleep,
            usb_root=tmp_path / "no-usb",
            make_indicator=lambda _config: RecordingIndicator(),
            out=self.lines.append,
            tap_timeout_s=20.0,
        )
        steps: list[tuple[float, int]] = []
        for at in (0.8, 1.6, 2.4, 3.2, 5.0, 7.0, 9.0, 11.0):
            steps += [(at, PRESSED), (at + 0.2, RELEASED)]
        self.sim.script_input(PEDAL_BIT, steps)

    def _transport(self, _settings: object) -> SimLmc:
        self.opened += 1
        return self.sim


def run_doctor(argv: list[str], config: StationConfig, bench: Bench) -> int:
    parser = argparse.ArgumentParser(prog="laserctl doctor")
    doctor.add_arguments(parser)
    return doctor.run(parser.parse_args(argv), lambda: config, bench.env)


@pytest.mark.parametrize("argv", DOCTOR_COMMANDS, ids=lambda argv: argv[0])
def test_no_doctor_command_sends_anything_that_can_emit(tmp_path: Path, argv: list[str]) -> None:
    config, _ = load(tmp_path, hardware(document(tmp_path)))
    bench = Bench(tmp_path)

    run_doctor(argv, config, bench)

    assert bench.sim.emissions == ()
    assert emission_capable(bench.sim) == []
    bench.clock.sleep(5.0)
    assert bench.sim.emissions == ()
    if bench.opened:  # a board never opened keeps its unknown power-on state
        assert_left_safe(bench.sim)


@pytest.mark.parametrize("argv", DOCTOR_COMMANDS, ids=lambda argv: argv[0])
def test_no_doctor_command_opens_the_controller_while_the_station_holds_its_lock(
    tmp_path: Path, argv: list[str]
) -> None:
    config, _ = load(tmp_path, hardware(document(tmp_path)))
    bench = Bench(tmp_path)

    with station_lock(config.run_dir):
        code = run_doctor(argv, config, bench)

    assert code == 1
    assert bench.opened == 0
    assert bench.sim.records == ()


@pytest.mark.parametrize("argv", DOCTOR_COMMANDS[3:], ids=lambda argv: argv[0])
def test_before_the_pedal_is_learned_no_doctor_command_that_moves_anything_opens(
    tmp_path: Path, argv: list[str]
) -> None:
    data = hardware(document(tmp_path))
    data["commissioned"] = False
    for key in ("pedal_bit", "pedal_pressed_level", "idle_input_word", "board_serial"):
        data["controller"][key] = "unknown"
    config, _ = load(tmp_path, data)
    bench = Bench(tmp_path)

    assert run_doctor(argv, config, bench) == 1
    assert bench.opened == 0


@pytest.mark.parametrize("argv", DOCTOR_COMMANDS, ids=lambda argv: argv[0])
def test_no_doctor_command_opens_anything_in_simulated_mode(
    tmp_path: Path, argv: list[str]
) -> None:
    config, _ = load(tmp_path, document(tmp_path))
    bench = Bench(tmp_path)

    assert run_doctor(argv, config, bench) == 1
    assert bench.opened == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["redlight", "on", "--seconds", "nan"],
        ["redlight", "on", "--seconds", "inf"],
        ["redlight", "on", "--seconds", "301"],
        ["redlight", "on", "--seconds", "-1"],
        ["redlight", "blink"],
        ["square", "--mm", "1e9"],
        ["square", "--mm", "4"],
        ["arrow", "--seconds", "0"],
        ["remark-test", "--seconds", "1e400"],
        ["inputs", "--seconds", "601"],
        ["pedal-learn", "--phase-seconds", "1"],
        ["fire"],
        ["mark"],
    ],
)
def test_hostile_doctor_arguments_are_refused_before_anything_opens(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="laserctl doctor")
    doctor.add_arguments(parser)
    with pytest.raises(SystemExit) as raised:
        parser.parse_args(argv)
    assert raised.value.code == 2


def test_the_doctor_square_must_fit_the_field_window(tmp_path: Path) -> None:
    config, _ = load(tmp_path, hardware(document(tmp_path)))
    bench = Bench(tmp_path)

    assert run_doctor(["square", "--mm", "100", "--seconds", "1"], config, bench) == 1
    assert bench.opened == 0


@pytest.mark.parametrize("which", [0, 1], ids=["the lead-in", "the loop list"])
def test_an_offer_with_a_tampered_preview_is_refused_by_the_link(
    tmp_path: Path, which: int
) -> None:
    """A Prepared whose preview job's packet was changed after compiling (a byte flipped in
    a jump) never arms: the link verifies again at prepare.

    Changed 2026-11-19: the preview is two lists, the lead-in and the loop list, and a byte
    flipped in either is refused. (The test used to rebuild the preview from its one
    chunk; it now keeps the other list as it was, so that the flipped byte is what is
    refused.)"""
    world = World(tmp_path)
    world.add_local()
    world.wait_ready()
    prepared = world.station._prepared
    assert prepared is not None
    assert len(prepared.preview.chunks) == 2
    chunk = prepared.preview.chunks[which]
    packet = bytearray(chunk.packets[0])
    packet[40] ^= 0x01
    chunks = list(prepared.preview.chunks)
    chunks[which] = replace(chunk, packets=(bytes(packet),))
    bad = replace(prepared, preview=replace(prepared.preview, chunks=tuple(chunks)))
    world.station._prepared = bad
    laser_on_not_fresh(world)

    arm(world)
    world.run(1.0)

    assert S.ARMED not in world.gates
    assert world.state() is JobState.FAILED


def test_a_local_offer_names_only_the_job_it_prepared(tmp_path: Path) -> None:
    """The permit binds the bytes the link prepared: a second, different job offered while
    the first is armed is refused by the loop, and engraving the first marks only its plan."""
    world = World(tmp_path)
    world.add_local("local-1", SMALL)
    world.wait_ready("local-1")
    laser_on_not_fresh(world)
    assert arm(world).ok
    world.run_until(S.ARMED, 1.0)
    other = prepare_here(
        local_job("local-2", OTHER),
        OTHER,
        world.config.materials["gold"],
        world.config.jig,
        world.config.field,
        world.config.controller,
        world.config.plan_limits,
    )
    world.loop.offer(
        ArmedJob(job=local_job("local-2", OTHER), prepared=other, limits=world.config.mark_limits),
        "local",
    )
    world.run(0.05)
    digest = world.digest
    assert digest != other.mark.digest
    world.run(0.6)
    world.tap()
    world.run(2.3)
    world.press()
    world.lift_to_engrave()  # the owner's decision of 2026-11-16: it fires on the release
    world.run(10.0, lambda: world.gate is S.SPENT)

    assert world.state("local-1") is JobState.DONE
    assert world.store.get_job("local-2", 1) is None
