"""laserstation.laserloop: the laser thread, on the simulated controller with a virtual clock.

The contract is station.md ("laserloop.py" and its Tests line) with station-addendum.md
section 2 (presence from sysfs). Every test drives ``LaserLoop.step`` by hand, ten virtual
milliseconds apart, against a ``SimLmc`` that shares the virtual clock, and works the pedal by
setting the simulator's input bit. Nothing here touches USB.
"""

from __future__ import annotations

import ast
import functools
import itertools
import queue
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

import laserstation.laserloop as laserloop_module
from laserstation.errors import (
    ConfigError,
    ControllerError,
    ControllerNotFound,
    ControllerTimeout,
)
from laserstation.interlock import (
    HOLD_BROKEN,
    GateConfig,
    GateState,
    Level,
    PedalConfig,
    PedalEvent,
    PedalMonitor,
)
from laserstation.jobs.worker import Prepared
from laserstation.laserloop import ArmedJob, LaserLoop, LoopReport, controller_in_sysfs
from laserstation.lmc import compiler
from laserstation.lmc import link as link_module
from laserstation.lmc import opcodes as op
from laserstation.lmc.link import LinkMode, SafeLink
from laserstation.lmc.packets import iter_packet
from laserstation.lmc.simlmc import SimClock, SimFaults, SimLmc, SimOptions
from laserstation.model import (
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    Job,
    JobState,
    LaserParams,
    MarkLimits,
    MarkPath,
    PlanPass,
)

PEDAL_BIT = 15
PRESSED, RELEASED = 0, 1
IDLE_WORD = 0xFFFA
PEDAL = PedalConfig(bit=PEDAL_BIT, pressed_level=PRESSED, idle_word=IDLE_WORD)
GATE = GateConfig(warmup_s=3.0)
FIELD = FieldCalibration()
STEP = 0.01

FILL = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=40.0)
SQUARE = ((-5.0, -5.0), (5.0, -5.0), (5.0, 5.0), (-5.0, 5.0))


def settings_with(**changes: object) -> ControllerSettings:
    values: dict[str, object] = {
        "pedal_bit": PEDAL_BIT,
        "pedal_pressed_level": PRESSED,
        "idle_input_word": IDLE_WORD,
    }
    values.update(changes)
    return ControllerSettings(**values)  # type: ignore[arg-type]


SETTINGS = settings_with()
SHORT_CHUNKS = settings_with(max_chunk_s=0.05)
"""Chunks of at most 50 ms: the long plan below becomes a job of many chunks."""


def rows(count: int, length_mm: float = 5.0) -> tuple[MarkPath, ...]:
    return tuple(MarkPath(((0.0, 0.2 * row), (length_mm, 0.2 * row))) for row in range(count))


def make_plan(paths: tuple[MarkPath, ...], digest: str) -> CompiledPlan:
    return CompiledPlan(
        job_id="job-1",
        attempt=1,
        material="gold",
        passes=(PlanPass("fill", FILL, paths),),
        preview=SQUARE,
        bounds_mm=(-10.0, -10.0, 10.0, 10.0),
        mark_length_mm=0.0,
        jump_length_mm=0.0,
        est_seconds=0.0,
        digest=digest,
    )


PLAN = make_plan(rows(12), "ab" * 32)
"""Twelve 5 mm lines at 500 mm/s: one chunk of about 0.15 s."""
LONG_PLAN = make_plan(rows(60, 10.0), "cd" * 32)
"""Sixty 10 mm lines: about 1.3 s of marking, in chunks of 50 ms with SHORT_CHUNKS."""

JOB = Job(
    id="job-1",
    attempt=1,
    source="backend",
    kind="order",
    label="TEST",
    order_ref="#1",
    material="gold",
    artwork_sha256="00" * 32,
    state=JobState.READY,
    created_at="2026-11-16T00:00:00Z",
)


@functools.cache
def compiled(settings: ControllerSettings, plan: CompiledPlan) -> Prepared:
    mark = compiler.compile_mark(plan, FIELD, settings)
    preview = compiler.compile_preview(plan, FIELD, settings)
    return Prepared(plan=plan, mark=mark, preview=preview)


class TrippingSim(SimLmc):
    """A simulator that injects a write failure when ``trip`` first says so; or, with
    ``vanish_at_trip`` (added after review, 2026-11-18), leaves USB at that write. It notes
    how many records and oscillator changes it had then (``tripped_index``, ``mo_at_trip``)."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.trip: Callable[[bytes], bool] | None = None
        self.tripped_at: float | None = None
        self.tripped_index = 0
        self.mo_at_trip = 0
        self.deliver = False
        self.vanish_at_trip = False

    def write(self, data: bytes) -> None:
        if self.trip is not None and self.trip(data):
            self.trip = None
            self.tripped_at = self.clock.now()
            self.tripped_index, self.mo_at_trip = len(self.records), len(self.mo_log)
            if self.vanish_at_trip:
                self.faults = replace(self.faults, vanish_at_write=self.write_count + 1)
            else:
                self.faults = replace(
                    self.faults, fail_write=self.write_count + 1, fail_write_delivered=self.deliver
                )
        super().write(data)

    def slow_transfers(self, seconds: float) -> None:
        """From now on every transfer takes ``seconds`` (a slow USB link). Added for the
        owner's ruling 9 of 2026-11-16."""
        self._options = replace(self._options, transfer_s=seconds)


class Rig:
    """A LaserLoop over simulated controllers that the test switches on and off."""

    def __init__(
        self,
        *,
        on_at_start: bool = False,
        settings: ControllerSettings = SETTINGS,
        gate: GateConfig = GATE,
        plan: CompiledPlan = PLAN,
        options: SimOptions | None = None,
    ) -> None:
        self.clock = SimClock()
        self.settings = settings
        self.options = options
        self.power = False
        self.sim: TrippingSim | None = None
        self.sims: list[TrippingSim] = []
        if on_at_start:
            self.switch_on()
        self.reports: queue.Queue[object] = queue.Queue()
        self.journal_requests: list[Job] = []
        self.request_numbers: list[int] = []
        self.states_at_request: list[GateState] = []
        self.seen: list[LoopReport] = []
        self.links: list[SafeLink] = []
        self.loop = LaserLoop(
            make_link=self.make_link,
            present=lambda: self.power,
            pedal=PEDAL,
            gate=gate,
            request_journal=self.request_journal,
            reports=self.reports,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )
        self.prepared = compiled(settings, plan)
        self.armed = ArmedJob(job=JOB, prepared=self.prepared, limits=MarkLimits())

    # the laser

    def switch_on(self) -> None:
        self.sim = TrippingSim(self.clock, self.options)
        self.sims.append(self.sim)
        self.power = True

    def switch_off(self) -> None:
        assert self.sim is not None
        self.sim.vanish()
        self.power = False

    def make_link(self, redeem: Callable[..., bool]) -> SafeLink:
        if self.sim is None or not self.power:
            raise ControllerNotFound("No laser controller is on USB.")
        link = SafeLink(
            self.sim,
            self.settings,
            FIELD,
            cor=None,
            redeem=redeem,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )
        self.links.append(link)
        return link

    # time

    def run(
        self, seconds: float, until: Callable[[], bool] | None = None, *, must: bool = False
    ) -> None:
        end = self.clock.now() + seconds
        while self.clock.now() < end - 1e-9:
            self.loop.step()
            self.collect()
            if until is not None and until():
                return
            self.clock.sleep(STEP)
        assert not must, "the awaited moment never came"

    def run_until(self, kind: str, seconds: float = 5.0) -> LoopReport:
        """Run until a new report of ``kind`` comes, and return it."""
        before = self.kinds().count(kind)
        self.run(seconds, lambda: self.kinds().count(kind) > before, must=True)
        report = self.last(kind)
        assert report is not None
        return report

    def collect(self) -> None:
        while True:
            try:
                item = self.reports.get_nowait()
            except queue.Empty:
                return
            assert isinstance(item, LoopReport)
            self.seen.append(item)

    def kinds(self) -> list[str]:
        return [report.kind for report in self.seen]

    def last(self, kind: str) -> LoopReport | None:
        found = [report for report in self.seen if report.kind == kind]
        return found[-1] if found else None

    @property
    def gate_state(self) -> GateState:
        return self.loop.snapshot.gate_state

    # the pedal

    def press(self) -> None:
        assert self.sim is not None
        self.sim.set_input(PEDAL_BIT, PRESSED)

    def release(self) -> None:
        assert self.sim is not None
        self.sim.set_input(PEDAL_BIT, RELEASED)

    def tap(self) -> None:
        self.press()
        self.run(0.15)
        self.release()
        self.run(0.5)

    def request_journal(self, job: Job, request: int) -> None:
        """The supervisor's side of a journal request: noted, answered by the test. What the
        loop's snapshot said when the request came is kept too (start attack D2, 2026-11-17)."""
        self.journal_requests.append(job)
        self.request_numbers.append(request)
        self.states_at_request.append(self.loop.snapshot.gate_state)

    def answer_journal(self, ok: bool = True) -> None:
        """The supervisor's answer to the latest journal request."""
        self.loop.journal_result(self.armed.digest, ok, self.request_numbers[-1])

    # whole stages

    def armed_after_power_on(self) -> None:
        """The laser switched on with a job waiting: the gate arms it."""
        self.run(6.0)
        self.switch_on()
        attached = self.run_until("attached", 2.0)
        assert attached.fresh is True
        self.loop.offer(self.armed, "power_on")
        self.run_until("armed", 1.0)
        assert self.gate_state is GateState.ARMED

    def previewing(self) -> None:
        self.armed_after_power_on()
        self.run(GATE.warmup_s)
        self.tap()
        assert self.last("preview_on") is not None
        assert self.gate_state is GateState.PREVIEW
        self.run(2.5)

    def holding(self) -> None:
        self.previewing()
        self.press()
        self.run_until("hold_started", 0.5)
        assert self.gate_state is GateState.HOLDING
        assert self.journal_requests == [JOB]

    def releasing(self) -> None:
        """The hold has completed: the gate asks for the foot to lift (the owner's decision
        of 2026-11-16: the laser fires on the release after a completed hold)."""
        self.holding()
        self.answer_journal(True)
        completed = self.run_until("hold_completed", 2.5)
        assert completed.detail == "Lift your foot to engrave."
        assert self.gate_state is GateState.RELEASING
        assert self.last("permit_issued") is None

    def engraving(self) -> None:
        # Changed for the owner's decision of 2026-11-16: the engraving starts at the
        # release after the completed hold. It started at the hold, with the foot still down,
        # and the foot was lifted 0.1 s into the engraving.
        self.releasing()
        self.release()
        self.run_until("engrave_started", 0.5)
        assert self.gate_state is GateState.ENGRAVING
        self.run(0.1)


# --------------------------------------------------------------------- the record


def received_commands(sim: SimLmc, since: float = -1.0):
    """Every command the board received at or after ``since``, single or in a packet."""
    for record in sim.records:
        if record.time < since:
            continue
        if record.kind == "single":
            yield record.opcode, record.data
        else:
            yield from iter_packet(record.data)


def emission_capable(sim: SimLmc, since: float = -1.0) -> list[str]:
    found = []
    for opcode, params in received_commands(sim, since):
        kind = op.classify(opcode, params)
        if kind.emission_capable or kind.never:
            found.append(kind.name)
    return found


def mark_packets_sent(sim: SimLmc, prepared: Prepared) -> int:
    mark = {packet for chunk in prepared.mark.chunks for packet in chunk.packets}
    return sum(1 for record in sim.records if record.kind == "list" and record.data in mark)


def assert_left_safe(sim: SimLmc) -> None:
    assert sim.mo_on is False
    assert sim.port_word == 0
    assert sim.memory_can_emit is False


# ------------------------------------------------------------------ the honest path


def test_the_whole_honest_path_engraves_the_job_once() -> None:
    rig = Rig()

    rig.engraving()
    rig.run_until("done", 3.0)

    assert rig.gate_state is GateState.SPENT
    kinds = rig.kinds()
    order = [
        "attached",
        "armed",
        "tap",
        "preview_on",
        "hold_started",
        "hold",
        "hold_completed",  # added for the owner's decision of 2026-11-16: lift to engrave
        "permit_issued",
        "engrave_started",
        "done",
    ]
    positions = [kinds.index(kind) for kind in order]
    assert positions == sorted(positions), kinds
    sim = rig.sim
    assert sim is not None
    marks = [emission for emission in sim.emissions if emission.kind == "mark"]
    assert len(marks) == sum(len(path.points) - 1 for path in PLAN.passes[0].paths)
    assert all(emission.mo_on for emission in marks)
    assert mark_packets_sent(sim, rig.prepared) == sum(
        len(chunk.packets) for chunk in rig.prepared.mark.chunks
    )
    assert_left_safe(sim)
    assert rig.loop.snapshot.link_mode is LinkMode.IDLE


def test_every_report_names_the_job_and_the_states_it_moved_between() -> None:
    rig = Rig()

    rig.engraving()
    rig.run_until("done", 3.0)

    started = rig.last("engrave_started")
    done = rig.last("done")
    assert started is not None
    assert done is not None
    assert started.job_digest == rig.armed.digest
    assert (started.from_state, started.gate_state) == (GateState.STARTING, GateState.ENGRAVING)
    assert done.job_digest == rig.armed.digest
    assert (done.from_state, done.gate_state) == (GateState.ENGRAVING, GateState.SPENT)
    attached = rig.last("attached")
    assert attached is not None
    assert attached.job_digest is None


def monitor_readings(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The times of the readings the pedal monitor is given, as it is given them."""
    readings: list[float] = []
    original = PedalMonitor.sample

    def spy(self: PedalMonitor, level: Level, now: float) -> tuple[PedalEvent, ...]:
        readings.append(now)
        return original(self, level, now)

    monkeypatch.setattr(PedalMonitor, "sample", spy)
    return readings


@pytest.fixture
def monitor_readings_spy(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """``monitor_readings`` as a fixture."""
    return monitor_readings(monkeypatch)


@pytest.mark.parametrize("transfer_s", [0.0005, 0.002])
def test_from_the_release_to_the_first_mark_is_under_200_ms_with_the_pedal_sampled_throughout(
    monkeypatch: pytest.MonkeyPatch, transfer_s: float
) -> None:
    # Changed after review (interlock D5 and D7): this test counted the link's own ReadPort
    # records, which the pedal monitor never saw. It now counts the readings the monitor is
    # given, which since the fix are every reading the link takes (``drain_samples``).
    # Changed for the owner's decision of 2026-11-16: the laser starts at the release after
    # the completed hold. This was "from the hold to the first mark is under 150 ms", from
    # the HOLD, which is reported at the reading that completes it. The release is reported
    # only once the contact has stayed open for debounce_s (40 ms), so the start comes that
    # much later after the UP's own time (the permit's): the bound is 150 ms plus
    # debounce_s from it, and 200 ms plus a turn from the moment the foot lifted. Both are
    # far inside the link's first-light rule (half a second from the permit).
    readings = monitor_readings(monkeypatch)
    rig = Rig(options=SimOptions(transfer_s=transfer_s))

    rig.holding()
    hold_began = rig.clock.now()
    rig.answer_journal(True)
    rig.run_until("hold_completed", 2.5)
    rig.run(0.3)  # the foot stays down a little after the light says to lift it
    lifted_at = rig.clock.now()
    rig.release()
    rig.run_until("engrave_started", 0.5)
    rig.run(0.2)

    sim = rig.sim
    assert sim is not None
    first_mark = min(e.start_time for e in sim.emissions if e.kind == "mark")
    assert first_mark - lifted_at < 0.200 + STEP
    up_at = min(at for at in readings if at >= lifted_at)  # the first reading up: the permit's
    assert first_mark - up_at < 0.150 + PEDAL.debounce_s
    around = [at for at in readings if hold_began <= at <= first_mark + 0.05]
    gaps = [later - earlier for earlier, later in itertools.pairwise(around)]
    assert around
    assert max(gaps) < 0.03, gaps
    assert min(gaps) >= 0.0  # in order: the monitor refuses time that goes back


@pytest.mark.parametrize("transfer_s", [0.001, 0.002, 0.003])
def test_a_slow_usb_link_still_lets_a_tap_and_a_hold_work(
    monkeypatch: pytest.MonkeyPatch, transfer_s: float
) -> None:
    """Added after review (interlock D5; the reviewer's r3). Every USB transfer slowed to a
    few milliseconds: the loop once gave the monitor one reading a turn, a preview loop's
    upload left 43 to 112 ms between readings, and from 3 ms a transfer the gestures silently
    stopped working (and a held press became a "pedal stuck" fault). The monitor now gets
    every reading the link takes, in order."""
    readings = monitor_readings(monkeypatch)
    rig = Rig(options=SimOptions(transfer_s=transfer_s))
    rig.armed_after_power_on()
    rig.run(GATE.warmup_s)

    rig.tap()
    assert rig.gate_state is GateState.PREVIEW
    started = rig.clock.now()
    rig.run(2.5)
    in_preview = [at for at in readings if at >= started]
    gaps = [later - earlier for earlier, later in itertools.pairwise(in_preview)]
    assert max(gaps) <= PEDAL.debounce_s, max(gaps)

    rig.press()
    rig.run_until("hold_started", 0.5)
    rig.answer_journal(True)
    # Changed for the owner's decision of 2026-11-16: the hold completes, then the release
    # starts the laser (it started at the hold, and the foot was lifted afterwards).
    rig.run_until("hold_completed", 2.5)
    rig.release()
    rig.run_until("engrave_started", 0.5)
    rig.run_until("done", 5.0)
    assert rig.last("fault") is None
    assert rig.last("pedal_read_slowly") is None
    assert rig.loop.snapshot.pedal_reads_slow is False


@pytest.mark.parametrize("transfer_s", [0.004, 0.006])
def test_a_link_too_slow_for_the_gestures_says_the_pedal_cannot_be_read(transfer_s: float) -> None:
    """Added after review (interlock D5). From 4 ms a USB transfer, each re-upload of the red
    outline leaves more than debounce_s without a reading of the pedal (the upload itself
    reads no input word), so no press in the preview can be a hold (pedal rule 2). Nothing
    fires; the loop says once, in plain words, that the pedal cannot be read reliably, and
    the snapshot carries it for the screen."""
    rig = Rig(options=SimOptions(transfer_s=transfer_s))
    rig.armed_after_power_on()
    rig.run(GATE.warmup_s)
    rig.tap()
    assert rig.gate_state is GateState.PREVIEW
    rig.run(2.5)

    slow = [report for report in rig.seen if report.kind == "pedal_read_slowly"]
    assert len(slow) == 1
    assert "cannot be read reliably" in slow[0].detail
    assert rig.loop.snapshot.pedal_reads_slow is True
    rig.press()
    rig.run(3.0)
    assert rig.last("permit_issued") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_readings_too_far_apart_are_reported_as_a_pedal_that_cannot_be_read() -> None:
    """Added after review (interlock D5). A link so slow that every reading comes more than
    debounce_s after the one before cannot show a gesture. The loop says so, once, and it is
    not a pedal fault."""
    rig = Rig(options=SimOptions(transfer_s=0.03))
    rig.armed_after_power_on()
    rig.run(1.0)

    slow = [report for report in rig.seen if report.kind == "pedal_read_slowly"]
    assert len(slow) == 1
    assert rig.loop.snapshot.pedal_reads_slow is True
    assert rig.gate_state is GateState.ARMED
    assert rig.last("fault") is None


def test_the_snapshot_says_holding_before_the_journal_request_is_made() -> None:
    """Added for the verifiers' start attack D2 of 2026-11-17: the supervisor shows the hold on
    the lamps and the screen before it answers the request, and it reads the state from the
    loop's snapshot. The snapshot was published only at the end of the turn, so a supervisor
    thread that woke on the request could still read PREVIEW, show it, and answer."""
    rig = Rig()
    rig.holding()
    assert rig.states_at_request == [GateState.HOLDING]


def test_the_journal_request_is_made_once_at_the_start_of_the_hold() -> None:
    rig = Rig()

    rig.holding()

    assert rig.journal_requests == [JOB]
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


# -------------------------------------------------------------------- cancel paths


def test_a_tap_in_the_preview_switches_the_red_dot_off() -> None:
    rig = Rig()
    rig.previewing()

    rig.tap()

    assert rig.last("preview_off") is not None
    assert rig.gate_state is GateState.ARMED
    assert rig.loop.snapshot.link_mode is LinkMode.IDLE
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_letting_go_of_the_hold_early_fires_nothing_and_the_preview_carries_on() -> None:
    rig = Rig()
    rig.holding()
    rig.answer_journal(True)
    rig.run(1.0)

    rig.release()
    rig.run(0.2)

    cancelled = rig.last("hold_cancelled")
    assert cancelled is not None
    assert "released" in cancelled.detail
    assert rig.gate_state is GateState.PREVIEW
    assert rig.loop.snapshot.link_mode is LinkMode.PREVIEW
    rig.run(3.0)
    assert rig.last("permit_issued") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


@pytest.mark.parametrize("bounce_ms", [0, 8, 20])
def test_an_early_release_with_bounce_is_said_to_be_released_early(bounce_ms: int) -> None:
    """The honest early release keeps its own words after the verifiers' start attack D6 of
    2026-11-17: the release's bounce is not taken for a break in the hold."""
    rig = Rig()
    rig.holding()
    rig.answer_journal(True)
    rig.run(1.0)
    sim = rig.sim
    assert sim is not None
    now = rig.clock.now()
    steps = [(now + 0.0005 * k, RELEASED if k % 2 == 0 else PRESSED) for k in range(bounce_ms * 2)]
    sim.script_input(PEDAL_BIT, [*steps, (now + bounce_ms / 1000 + 0.0003, RELEASED)])
    rig.run(0.3)
    cancelled = rig.last("hold_cancelled")
    assert cancelled is not None
    assert cancelled.detail == "released early"


def test_a_stall_inside_the_hold_ends_it_at_once_not_at_the_stuck_pedal() -> None:
    """Added for the verifiers' start attack D6 of 2026-11-17 (probe_keep_holding.py): the
    laser loop stalls 60 ms, 0.5 s into the hold, under every stall guard. The press can no
    longer become a HOLD; the gate stayed in HOLDING, the station said "Keep holding: 1 s" and
    the buzzer ticked for 9.4 s, until the pedal faulted as stuck and the job was spent. Now
    the hold ends within a turn or two: the red outline carries on, and he is told to lift and
    hold again."""
    rig = Rig()
    rig.holding()
    rig.answer_journal(True)
    rig.run(0.5)
    rig.clock.sleep(0.06)
    stalled_at = rig.clock.now()
    rig.run(0.2)

    cancelled = rig.last("hold_cancelled")
    assert cancelled is not None
    assert cancelled.detail == HOLD_BROKEN
    assert cancelled.at - stalled_at < 0.1
    assert rig.gate_state is GateState.PREVIEW
    rig.run(10.0)  # the foot stays down past stuck_s: still a stuck pedal, as before
    assert rig.last("permit_issued") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]
    rig.release()
    rig.run(1.0)
    assert rig.last("permit_issued") is None


def test_the_preview_times_out_without_pedal_activity() -> None:
    rig = Rig(gate=replace(GATE, preview_timeout_s=5.0))
    rig.previewing()

    rig.run(3.0)

    off = rig.last("preview_off")
    assert off is not None
    assert off.detail == "timed out"
    assert rig.gate_state is GateState.ARMED
    assert rig.loop.snapshot.link_mode is LinkMode.IDLE


def test_an_armed_job_with_no_pedal_activity_expires() -> None:
    rig = Rig(gate=replace(GATE, arm_timeout_s=10.0))
    rig.armed_after_power_on()

    rig.run(11.0)

    assert rig.last("arm_expired") is not None
    assert rig.gate_state is GateState.SPENT
    rig.tap()
    assert rig.last("preview_on") is None


def test_a_job_offered_after_the_arm_window_is_refused() -> None:
    rig = Rig()
    rig.run(6.0)
    rig.switch_on()
    rig.run_until("attached", 2.0)

    rig.run(GATE.arm_window_s + 1.0)
    rig.loop.offer(rig.armed, "power_on")
    rig.run(0.1)

    assert rig.last("arm_window_closed") is not None
    refused = rig.last("offer_refused")
    assert refused is not None
    assert refused.job_digest == rig.armed.digest
    assert rig.gate_state is GateState.SPENT


def test_a_withdrawal_stops_the_preview_and_spends_the_job() -> None:
    rig = Rig()
    rig.previewing()

    rig.loop.withdraw("The job was cancelled.")
    rig.run(0.05)

    withdrawn = rig.last("withdrawn")
    assert withdrawn is not None
    assert withdrawn.job_digest == rig.armed.digest
    assert rig.gate_state is GateState.SPENT
    assert rig.loop.snapshot.link_mode is LinkMode.IDLE
    rig.tap()
    assert rig.kinds().count("preview_on") == 1


def test_a_press_during_the_engraving_stops_it() -> None:
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.engraving()
    rig.run(0.3)

    rig.press()
    stopped_at = rig.clock.now()
    rig.run(0.2)

    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.gate_state is GateState.SPENT
    assert rig.gate_state is GateState.SPENT
    assert rig.last("done") is None
    sim = rig.sim
    assert sim is not None
    assert max(e.end_time for e in sim.emissions) <= stopped_at + 0.1
    assert_left_safe(sim)


def test_holding_too_early_in_the_warm_up_is_ignored_and_says_why() -> None:
    rig = Rig(gate=GateConfig())
    rig.armed_after_power_on()
    rig.run(1.0)  # the pedal must rest 0.5 s after arming before a press counts
    rig.tap()
    assert rig.gate_state is GateState.PREVIEW
    rig.run(2.5)

    rig.press()
    rig.run(2.5)

    ignored = rig.last("hold_ignored")
    assert ignored is not None
    assert "warming up" in ignored.detail
    assert rig.journal_requests == []
    assert rig.loop.snapshot.warmup_left_s is not None
    assert rig.loop.snapshot.warmup_left_s > 50.0
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_after_a_refused_start_with_the_foot_still_down_the_next_tap_works() -> None:
    """Added after review (interlock D3; the reviewer's r4). The monitor was reset on every
    return to ARMED; reset with the foot still on the pedal it distrusted the pedal for the
    rest of the session, and every tap did nothing for up to 10 minutes. It is now reset only
    when a job is armed (from IDLE or SPENT), when the link opens and when FAULT is left.

    Changed for the owner's decision of 2026-11-16: the start comes at the release, so the
    foot is down at a refused start only when it went down again at once. He presses again
    just as the laser is about to start: the link's own reading shows the pedal pressed and
    it refuses the start (ruling 6). It was refused for a moved status line, with the foot
    still down from the hold."""
    rig = Rig()
    rig.releasing()
    link = rig.links[-1]
    original = link.start_engrave

    def pressed_again(permit: object) -> None:
        rig.press()  # the foot goes down again as the release is being acted on
        original(permit)  # type: ignore[arg-type]

    link.start_engrave = pressed_again  # type: ignore[method-assign]
    rig.release()
    refused = rig.run_until("start_refused", 0.5)
    assert refused.detail == link_module.PEDAL_STILL_PRESSED
    assert rig.gate_state is GateState.ARMED
    assert rig.last("engrave_started") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]
    rig.run(0.5)  # the foot is still down
    rig.release()
    rig.run(1.0)

    rig.tap()

    assert rig.kinds().count("preview_on") == 2
    assert rig.gate_state is GateState.PREVIEW
    assert rig.last("pedal_held_at_start") is None


def test_after_one_unreadable_word_during_the_hold_the_next_tap_works() -> None:
    """Added after review (interlock D3; the reviewer's r6a): one input word that cannot be
    believed during the hold ends the preview (LOST), and the job must not then be dead."""
    rig = Rig()
    rig.holding()
    rig.answer_journal(True)
    rig.run(0.5)
    sim = rig.sim
    assert sim is not None
    sim.set_input(6, 0)  # bit 6 is 1 at rest: for 10 ms the word cannot be believed
    rig.run(0.01)
    sim.set_input(6, 1)
    rig.run(0.3)
    off = rig.last("preview_off")
    assert off is not None
    assert off.detail == "The pedal reading was lost."
    assert rig.gate_state is GateState.ARMED
    rig.release()
    rig.run(1.0)

    rig.tap()

    assert rig.kinds().count("preview_on") == 2
    assert rig.gate_state is GateState.PREVIEW


def test_a_foot_on_the_pedal_when_the_job_arms_is_reported_and_never_fires() -> None:
    """Added after review (interlock D3; the reviewer's r6b). A pedal that reads pressed when
    the monitor starts is not believed until it starts again (pedal rule 6): that is safe,
    but it was silent, and the screen said to tap. It is now reported, and the snapshot says
    so for the screen."""
    rig = Rig()
    rig.run(6.0)
    rig.switch_on()
    rig.press()  # the foot rests on the pedal as he switches the laser on
    rig.run_until("attached", 2.0)
    rig.loop.offer(rig.armed, "power_on")
    rig.run_until("armed", 1.0)
    rig.run(0.5)

    assert rig.last("pedal_held_at_start") is not None
    assert rig.loop.snapshot.pedal_trusted is False
    rig.release()
    rig.run(GATE.warmup_s + 0.5)
    for _ in range(3):
        rig.tap()
        rig.run(1.0)
    assert rig.last("preview_on") is None
    assert rig.gate_state is GateState.ARMED
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_a_press_begun_before_the_job_armed_cannot_complete_as_a_tap() -> None:
    rig = Rig()
    rig.run(6.0)
    rig.switch_on()
    rig.run_until("attached", 2.0)
    rig.run(GATE.warmup_s)
    rig.press()
    rig.run(0.1)

    rig.loop.offer(rig.armed, "power_on")  # 0.2 s in all: a tap, had it begun armed
    rig.run(0.1)
    assert rig.gate_state is GateState.ARMED
    rig.release()
    rig.run(1.0)

    assert rig.last("preview_on") is None
    assert rig.last("tap") is None


# ---------------------------------------------------------------- the journal


def test_a_journal_that_answers_too_late_cancels_the_hold_and_nothing_can_emit() -> None:
    # Changed for the owner's decision of 2026-11-16: the journal is judged at the release,
    # so "too late" is after the release (it was after the completed hold).
    rig = Rig()
    rig.holding()
    rig.run_until("hold_completed", 2.5)
    rig.release()
    rig.run(0.2)
    rig.answer_journal(True)
    rig.run(0.5)

    cancelled = rig.last("hold_cancelled")
    assert cancelled is not None
    assert "not recorded" in cancelled.detail
    assert rig.last("permit_issued") is None
    assert rig.gate_state is GateState.PREVIEW
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_a_journal_that_answers_after_the_hold_completed_still_counts_at_the_release() -> None:
    # Added for the owner's decision of 2026-11-16: one hold runs from the press to the
    # release. An answer that comes once the hold has completed, before the foot lifts (a
    # slow card), is the answer to this hold's request and must not be dropped as an
    # earlier hold's.
    rig = Rig()
    rig.holding()
    rig.run_until("hold_completed", 2.5)
    assert rig.gate_state is GateState.RELEASING
    rig.run(0.5)
    rig.answer_journal(True)
    rig.run(0.1)
    rig.release()
    rig.run_until("engrave_started", 0.5)
    assert rig.gate_state is GateState.ENGRAVING
    assert rig.last("hold_cancelled") is None


def test_a_journal_that_fails_cancels_the_hold_and_nothing_can_emit() -> None:
    rig = Rig()
    rig.holding()

    rig.answer_journal(False)
    rig.run(2.5)

    cancelled = rig.last("hold_cancelled")
    assert cancelled is not None
    assert "could not be recorded" in cancelled.detail
    assert rig.last("permit_issued") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_an_answer_for_another_job_does_not_count() -> None:
    rig = Rig()
    rig.holding()

    rig.loop.journal_result("ef" * 32, True, rig.request_numbers[-1])
    rig.run(2.5)

    assert rig.last("permit_issued") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_an_answer_for_an_earlier_hold_does_not_count_for_a_later_one() -> None:
    """The journal answers the first hold only after it was let go and a second hold began
    (a slow disk). Each answer names the request it answers, so the late one is not taken for
    the second hold's, and the second hold engraves only once its own answer comes."""
    rig = Rig()
    rig.holding()
    rig.run(1.0)
    rig.release()
    rig.run(0.7)  # the pedal up for up_before_s: the next press is clean
    assert rig.gate_state is GateState.PREVIEW
    rig.press()
    rig.run_until("hold_started", 0.5)
    first, second = rig.request_numbers
    assert first != second

    rig.loop.journal_result(rig.armed.digest, True, first)
    rig.run(2.5)
    # Changed for the owner's decision of 2026-11-16: the journal is judged at the release.
    assert rig.gate_state is GateState.RELEASING
    rig.release()
    rig.run(0.2)

    assert rig.last("permit_issued") is None
    cancelled = rig.last("hold_cancelled")
    assert cancelled is not None
    assert "not recorded" in cancelled.detail
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_the_answer_to_the_current_hold_still_engraves_after_an_earlier_hold() -> None:
    """The control for the test above: the second hold's own answer lets it engrave."""
    rig = Rig()
    rig.holding()
    rig.run(1.0)
    rig.release()
    rig.run(0.7)
    rig.press()
    rig.run_until("hold_started", 0.5)
    first, second = rig.request_numbers

    rig.loop.journal_result(rig.armed.digest, True, first)  # late, for the first hold
    rig.loop.journal_result(rig.armed.digest, True, second)
    rig.run_until("hold_completed", 2.5)  # the owner's decision of 2026-11-16: then lift
    rig.release()
    rig.run_until("engrave_started", 0.5)

    assert rig.gate_state is GateState.ENGRAVING


# ------------------------------------------------------------------- link faults


def fault_on_next_read(rig: Rig) -> None:
    """The next reply makes no sense (all ones): the transport stays up for the exit."""
    sim = rig.sim
    assert sim is not None
    sim.faults = replace(sim.faults, all_ones_reply_at=sim.read_count + 1)


@pytest.mark.parametrize("stage", ["armed", "previewing", "holding", "engraving"])
def test_a_link_fault_at_each_stage_stops_everything_and_waits_for_a_power_cycle(
    stage: str,
) -> None:
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    {
        "armed": rig.armed_after_power_on,
        "previewing": rig.previewing,
        "holding": rig.holding,
        "engraving": rig.engraving,
    }[stage]()
    if stage == "holding":
        rig.answer_journal(True)
        rig.run(0.5)

    fault_on_next_read(rig)
    faulted_at = rig.clock.now()
    rig.run(0.5)

    assert rig.last("fault") is not None
    assert rig.gate_state is GateState.FAULT
    assert rig.loop.snapshot.fault_kind == "link"
    assert rig.loop.snapshot.link_mode is LinkMode.CLOSED
    assert (rig.last("interrupted") is not None) == (stage == "engraving")
    sim = rig.sim
    assert sim is not None
    if stage == "engraving":
        assert max(e.end_time for e in sim.emissions) <= faulted_at + 0.1
    else:
        assert emission_capable(sim) == []
    assert_left_safe(sim)
    # Added after review (2026-11-18): the transport lived, so the closed link sent its exit
    # sequence, the oscillator-off first, and the loop made no attempt of its own.
    assert len(rig.links) == 1
    assert not rig.links[0].oscillator_may_be_open
    links_before = len(rig.links)
    rig.run(3.0)
    assert len(rig.links) == links_before, "the link was opened again without a power cycle"


def test_a_link_fault_as_the_engraving_starts_reports_it_interrupted() -> None:
    rig = Rig()
    rig.holding()
    sim = rig.sim
    assert sim is not None
    mark = {packet for chunk in rig.prepared.mark.chunks for packet in chunk.packets}
    sim.trip = lambda data: data in mark

    rig.answer_journal(True)
    rig.run_until("hold_completed", 2.5)  # the owner's decision of 2026-11-16: then lift
    rig.release()
    rig.run(0.5)

    assert sim.tripped_at is not None
    assert rig.last("permit_issued") is not None
    assert rig.last("engrave_started") is None
    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.job_digest == rig.armed.digest
    assert rig.gate_state is GateState.FAULT
    assert sim.emissions == ()


EXECUTE_LIST = op.ExecuteList.to_bytes(2, "little")


def dead_in_a_chunk(dialect: str, *, vanish: bool = False) -> Rig:
    """A job of many chunks, engraving, whose link dies at a later chunk's ExecuteList: the
    write fails and still arrives (a timeout cannot tell), which closes the transport with
    the board still on USB; or, with ``vanish``, the board leaves USB at that write, which
    never arrives. In both the laser stays switched on: ``present()`` still says yes."""
    rig = Rig(settings=replace(SHORT_CHUNKS, dialect=dialect), plan=LONG_PLAN)
    rig.engraving()
    sim = rig.sim
    assert sim is not None
    sim.deliver = True
    sim.vanish_at_trip = vanish
    sim.trip = lambda data: data[:2] == EXECUTE_LIST
    return rig


def host_on_before_the_trip(sim: TrippingSim) -> None:
    """In ezcad the host's own oscillator-on, the write just before that ExecuteList, was
    in force when the link died: what makes the failed-transfer attempt needed."""
    assert sim.tripped_at is not None
    before = sim.mo_log[: sim.mo_at_trip]
    assert {change.source for change in before if change.value == 1} == {"single"}
    assert (before[-1].value, before[-1].source) == (1, "single")
    assert sim.records[sim.tripped_index - 1].kind == "single"
    last = sim.records[sim.tripped_index - 1]
    assert (last.opcode, last.data) == (op.Fiber_SetMo, (1, 0, 0, 0, 0))


def after_the_trip(sim: TrippingSim) -> list:
    """What the board received from the tripped write on, that write included if it
    arrived."""
    return list(sim.records[sim.tripped_index :])


@pytest.mark.parametrize("dialect", ["ezcad", "galvoplotter"])
def test_a_dead_link_in_the_middle_of_a_chunk_ends_emission_within_one_chunk(dialect: str) -> None:
    """Changed 2026-11-18 (the oscillator, EZCAD2's way): run in both dialects, where it ran
    in ezcad alone. The link dies as a later chunk's ExecuteList is delivered; emission ends
    within one chunk, and the job ends interrupted, in both, as before. The oscillator: in
    galvoplotter the chunk's own list closes it, so it must be off, as before, and the loop
    makes no attempt: the link never sent an oscillator-on.

    Changed again after review (2026-11-18). In ezcad the host opened it with the write just
    before that ExecuteList, and the failed write closed the transport, so the closed link
    could send nothing. This test accepted the oscillator on then. Now the board is still on
    USB, the link says its oscillator-on may be in force, and the loop makes its one attempt
    through safeoff's routine: exactly one new link, from the loop's own make_link, whose
    very first write is the oscillator-off; it leaves the board as safe as any exit
    sequence does, and is closed and never kept. The gate stays in FAULT, and nothing is
    opened again without a power cycle."""
    rig = dead_in_a_chunk(dialect)
    sim = rig.sim
    assert sim is not None

    rig.run(1.0)

    assert sim.tripped_at is not None
    assert rig.last("interrupted") is not None
    assert rig.gate_state is GateState.FAULT
    assert rig.loop.snapshot.fault_kind == "link"
    assert rig.loop.snapshot.link_mode is LinkMode.CLOSED
    assert max(e.end_time for e in sim.emissions) <= sim.tripped_at + 0.05 * 1.25 + 0.05
    assert not sim.running
    assert sim.mo_on is False
    assert all(e.mo_on for e in sim.emissions)
    if dialect == "galvoplotter":
        assert len(rig.links) == 1  # no attempt: the host sent no oscillator-on
        assert not rig.links[0].oscillator_may_be_open
        return
    host_on_before_the_trip(sim)
    assert len(rig.links) == 2, "not exactly one attempt"
    failed, attempt = rig.links
    assert failed.oscillator_may_be_open  # what the loop went by
    assert attempt.mode is LinkMode.CLOSED
    assert not attempt.oscillator_may_be_open
    after = after_the_trip(sim)
    assert after[0].kind == "single"
    assert (after[0].opcode, after[0].data) == (op.ExecuteList, (0, 0, 0, 0, 0))  # the trip
    assert after[1].kind == "single"  # the attempt's very first write: the oscillator-off
    assert (after[1].opcode, after[1].data) == (op.Fiber_SetMo, (0, 0, 0, 0, 0))
    assert sim.mo_log[sim.mo_at_trip :]
    assert all(change.value == 0 for change in sim.mo_log[sim.mo_at_trip :])
    assert_left_safe(sim)
    assert not sim.is_open

    rig.run(3.0)

    assert len(rig.links) == 2, "the link was opened again without a power cycle"
    assert rig.gate_state is GateState.FAULT
    assert sim.mo_on is False


def test_a_controller_gone_from_usb_in_the_middle_of_a_chunk_keeps_the_accepted_cost() -> None:
    """Added after review (2026-11-18): the case the failed-transfer attempt cannot help.
    The board leaves USB at a later chunk's ExecuteList, after the host's oscillator-on
    (ezcad), while sysfs still lists it. The loop makes its one attempt, which finds no
    controller and sends nothing; the oscillator stays on, with nothing running, opened by
    the host and by nothing else: the accepted trade-off. The gate stays in FAULT."""
    rig = dead_in_a_chunk("ezcad", vanish=True)
    sim = rig.sim
    assert sim is not None

    rig.run(1.0)

    host_on_before_the_trip(sim)
    assert sim.vanished
    assert rig.last("interrupted") is not None
    assert rig.gate_state is GateState.FAULT
    assert len(rig.links) == 2  # the attempt was made, and could not reach the board
    assert rig.links[1].mode is LinkMode.CLOSED
    assert after_the_trip(sim) == []  # not even the ExecuteList
    assert sim.mo_log[sim.mo_at_trip :] == ()
    assert not sim.running
    assert (sim.mo_on, sim.mo_source) == (True, "single")
    assert {change.source for change in sim.mo_log if change.value == 1} == {"single"}

    rig.run(3.0)

    assert len(rig.links) == 2
    assert rig.gate_state is GateState.FAULT


def test_a_failed_attempt_after_a_dead_link_leaves_the_fault_in_place() -> None:
    """Added after review (2026-11-18): the attempt is best effort. Here the controller is
    on USB but cannot be opened again, and finding that out takes two seconds of the loop's
    clock (as long as the loop waits at most); the attempt gives up, nothing more reaches
    the board, and the oscillator stays on. Nothing escapes the loop, the gate stays in
    FAULT for the link through the gap in its Ticks and after, no other attempt follows,
    and nothing is opened again without a power cycle."""
    rig = dead_in_a_chunk("ezcad")
    sim = rig.sim
    assert sim is not None
    opened: list[float] = []

    def cannot_open() -> None:
        opened.append(rig.clock.now())
        rig.clock.sleep(laserloop_module.SAFE_OFF_LIMIT_S)
        raise ControllerError("The laser controller is on USB but could not be opened.")

    sim.open = cannot_open  # type: ignore[method-assign]  # only the attempt opens it now

    rig.run(1.0)

    host_on_before_the_trip(sim)
    assert len(opened) == 1
    assert len(rig.links) == 2
    assert rig.links[1].mode is LinkMode.CLOSED
    assert len(after_the_trip(sim)) == 1  # the ExecuteList, and nothing after it
    assert (sim.mo_on, sim.mo_source) == (True, "single")
    assert rig.gate_state is GateState.FAULT
    assert rig.loop.snapshot.fault_kind == "link"
    assert rig.loop.snapshot.link_mode is LinkMode.CLOSED

    rig.run(3.0)

    assert len(opened) == 1
    assert len(rig.links) == 2
    assert rig.gate_state is GateState.FAULT
    assert rig.loop.snapshot.fault_kind == "link"


def test_an_attempt_that_outlasts_its_wait_is_left_running_and_the_fault_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Added after review (2026-11-18): the loop waits for its attempt at most
    SAFE_OFF_LIMIT_S (made short here) and then goes on, the gate in FAULT. The attempt
    runs on by itself on its own thread, and the loop opens nothing beside it."""
    monkeypatch.setattr(laserloop_module, "SAFE_OFF_LIMIT_S", 0.05)
    rig = dead_in_a_chunk("ezcad")
    sim = rig.sim
    assert sim is not None
    release = threading.Event()
    entered = threading.Event()

    def hung_open() -> None:
        entered.set()
        release.wait(30.0)
        raise ControllerTimeout("The laser controller did not answer in time.")

    sim.open = hung_open  # type: ignore[method-assign]  # only the attempt opens it now

    rig.run(1.0)

    assert entered.is_set()
    workers = [t for t in threading.enumerate() if t.name == "laserstation-safeoff"]
    assert len(workers) == 1
    assert workers[0].is_alive()
    assert rig.gate_state is GateState.FAULT
    assert rig.loop.snapshot.link_mode is LinkMode.CLOSED
    assert len(rig.links) == 2
    release.set()
    workers[0].join(5.0)
    assert not workers[0].is_alive()
    assert len(after_the_trip(sim)) == 1  # the ExecuteList, and nothing after it
    assert sim.mo_on is True

    rig.run(3.0)

    assert len(rig.links) == 2
    assert rig.gate_state is GateState.FAULT


# ----------------------------------------------------- the controller comes and goes


def test_the_controller_vanishing_takes_the_gate_offline_and_a_fresh_return_arms_again() -> None:
    rig = Rig()
    rig.previewing()

    rig.switch_off()
    rig.run(0.2)

    assert rig.last("detached") is not None
    assert rig.gate_state is GateState.OFFLINE
    assert rig.loop.snapshot.link_mode is LinkMode.CLOSED

    rig.run(6.0)
    rig.switch_on()
    attached = rig.run_until("attached", 2.0)
    assert attached.fresh is True
    rig.loop.offer(rig.armed, "power_on")
    rig.run(0.1)
    assert rig.gate_state is GateState.ARMED


def test_a_controller_that_returns_within_five_seconds_is_not_fresh() -> None:
    rig = Rig()
    rig.previewing()
    rig.switch_off()
    rig.run(2.0)
    first = len([r for r in rig.seen if r.kind == "attached"])

    rig.switch_on()
    rig.run(2.0, lambda: len([r for r in rig.seen if r.kind == "attached"]) > first)
    rig.loop.offer(rig.armed, "power_on")
    rig.run(0.1)

    attached = rig.last("attached")
    assert attached is not None
    assert attached.fresh is False
    assert rig.gate_state is GateState.SPENT
    assert rig.last("offer_refused") is not None


def test_a_controller_present_at_start_is_not_fresh_and_nothing_arms() -> None:
    rig = Rig(on_at_start=True)

    attached = rig.run_until("attached", 2.0)
    rig.loop.offer(rig.armed, "power_on")
    rig.run(GATE.warmup_s + 1.0)
    rig.tap()
    rig.press()
    rig.run(3.0)

    assert attached.fresh is False
    assert rig.gate_state is GateState.SPENT
    assert rig.last("armed") is None
    assert rig.last("preview_on") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_presence_is_asked_at_most_once_a_second_while_the_laser_is_off() -> None:
    asked: list[float] = []
    clock = SimClock()
    loop = LaserLoop(
        make_link=lambda redeem: pytest.fail("nothing is there to open"),
        present=lambda: asked.append(clock.now()) or False,
        pedal=PEDAL,
        gate=GATE,
        request_journal=lambda job, request: None,
        reports=queue.Queue(),
        clock=clock.now,
        sleep=clock.sleep,
    )

    for _ in range(500):
        loop.step()
        clock.sleep(STEP)

    assert 4 <= len(asked) <= 6
    assert loop.snapshot.gate_state is GateState.OFFLINE


def test_a_controller_that_cannot_be_opened_is_tried_again_after_five_seconds() -> None:
    rig = Rig()
    rig.run(6.0)
    rig.switch_on()
    sim = rig.sim
    assert sim is not None
    sim.faults = SimFaults(wrong_serial=True)
    rig.settings = settings_with(board_serial=(1, 2, 0, 0))

    rig.run(7.0)

    failures = [report for report in rig.seen if report.kind == "open_failed"]
    assert len(failures) == 2
    assert failures[1].at - failures[0].at >= 5.0
    assert rig.gate_state is GateState.OFFLINE
    assert emission_capable(sim) == []


# ------------------------------------------------------------- a stalled loop


def test_a_stalled_loop_stops_the_preview() -> None:
    rig = Rig()
    rig.previewing()
    heartbeat = rig.loop.snapshot.heartbeat

    rig.clock.sleep(1.0)  # the loop does not run for a second
    assert rig.loop.snapshot.heartbeat == heartbeat
    rig.run(0.05)

    assert rig.gate_state is GateState.ARMED
    assert rig.loop.snapshot.link_mode is LinkMode.IDLE
    assert rig.last("preview_off") is not None


@pytest.mark.parametrize("dialect", ["ezcad", "galvoplotter"])
def test_a_stalled_loop_while_engraving_lets_the_controller_end_the_chunk_by_itself(
    dialect: str,
) -> None:
    """Changed 2026-11-18 (the oscillator, EZCAD2's way): run in both dialects, where it ran
    in ezcad alone. The loop stalls in the middle of a job; the controller ends the chunk by
    itself within one chunk, in both, as before. The oscillator: in galvoplotter the list
    closes it, so it must be off, as before. In ezcad the host's on is in force and the host
    is frozen: it must be on, the accepted trade-off, with nothing running. New for ezcad:
    once the loop wakes, the stop it then makes closes the oscillator within a turn."""
    rig = Rig(settings=replace(SHORT_CHUNKS, dialect=dialect), plan=LONG_PLAN)
    rig.engraving()
    stalled_at = rig.clock.now()

    rig.clock.sleep(2.0)

    sim = rig.sim
    assert sim is not None
    assert max(e.end_time for e in sim.emissions) <= stalled_at + 0.05 * 1.25 + 0.05
    assert not sim.running
    if dialect == "galvoplotter":
        assert sim.mo_on is False
        return
    assert sim.mo_on is True
    assert sim.mo_source == "single"
    woke = rig.clock.now()
    rig.run(0.5)
    assert sim.mo_on is False
    off = min(c.time for c in sim.mo_log if c.value == 0 and c.time >= woke)
    assert off - woke <= 0.02
    assert [e for e in sim.emissions if e.start_time >= woke] == []


@pytest.mark.parametrize("stall_s", [0.6, 3.0, 4.9])
def test_after_a_stall_while_engraving_the_job_ends_and_nothing_resumes(stall_s: float) -> None:
    """Added after review (interlock D1, the designer's ruling 1; the reviewer's r1). The
    loop once pumped the link before it ticked the gate, so when it woke up from a stall the
    next chunk went out 9 ms later with nobody's say-so. The Tick now comes first."""
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.engraving()
    rig.run(0.2)
    sim = rig.sim
    assert sim is not None

    rig.clock.sleep(stall_s)  # the process is frozen: swap, a stalled log pipe, SIGSTOP
    resumed_at = rig.clock.now()
    rig.run(1.5)

    started_after = [e for e in sim.emissions if e.kind == "mark" and e.start_time >= resumed_at]
    assert started_after == []
    assert rig.gate_state is GateState.SPENT
    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.detail == "The station stalled while engraving."
    assert interrupted.at >= resumed_at
    assert rig.last("done") is None
    assert_left_safe(sim)
    assert emission_capable(sim, since=resumed_at) == []


def test_a_stop_press_made_while_the_loop_was_stalled_is_not_lost() -> None:
    """Added after review (interlock D1; the reviewer's r1b): the operator stamps on the pedal
    while the loop is frozen, and lets go before it wakes. Nobody read the press, but the job
    must not carry on as if nothing had happened."""
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.engraving()
    rig.run(0.2)
    sim = rig.sim
    assert sim is not None

    rig.clock.sleep(0.3)  # stalled; the board ends its chunk by itself
    rig.press()
    rig.clock.sleep(0.6)
    rig.release()
    rig.clock.sleep(1.1)  # still stalled
    resumed_at = rig.clock.now()
    rig.run(1.5)

    assert [e for e in sim.emissions if e.kind == "mark" and e.start_time >= resumed_at] == []
    assert emission_capable(sim, since=resumed_at) == []  # not even uploaded
    assert rig.gate_state is GateState.SPENT
    assert rig.last("interrupted") is not None
    assert rig.last("done") is None
    assert_left_safe(sim)


# ----------------------------------------------------------------- stopping


def test_a_stop_during_the_engraving_runs_the_exit_sequence_and_reports_it() -> None:
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.engraving()

    rig.loop.request_stop()
    stopped_at = rig.clock.now()
    rig.run(0.05)

    assert rig.last("interrupted") is not None
    snapshot = rig.loop.snapshot
    assert snapshot.stopped is True
    assert snapshot.link_mode is LinkMode.CLOSED
    sim = rig.sim
    assert sim is not None
    # A vector under way when StopExecute arrives is finished by the board: 10 mm at
    # 500 mm/s is 20 ms, plus the laser-off delay.
    assert max(e.end_time for e in sim.emissions) <= stopped_at + 0.03
    assert_left_safe(sim)


def test_run_returns_once_asked_to_stop() -> None:
    rig = Rig()
    rig.loop.request_stop()

    rig.loop.run()

    assert rig.loop.snapshot.stopped is True


# ------------------------------------------------------------ presence in sysfs


def device(root: Path, name: str, vendor: str, product: str) -> None:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "idVendor").write_text(f"{vendor}\n", encoding="ascii")
    (folder / "idProduct").write_text(f"{product}\n", encoding="ascii")


def test_sysfs_shows_the_controller_by_its_vendor_and_product(tmp_path: Path) -> None:
    device(tmp_path, "usb1", "1d6b", "0002")
    (tmp_path / "1-1.3-interface").mkdir()  # an interface folder has no ids
    assert controller_in_sysfs(tmp_path) is False

    device(tmp_path, "1-1.3", "9588", "9899")

    assert controller_in_sysfs(tmp_path) is True


def test_another_product_of_the_same_vendor_is_not_the_controller(tmp_path: Path) -> None:
    device(tmp_path, "1-1.3", "9588", "9898")

    assert controller_in_sysfs(tmp_path) is False


def test_a_missing_sysfs_folder_means_no_controller(tmp_path: Path) -> None:
    assert controller_in_sysfs(tmp_path / "nothing") is False


# --------------------------------------- the release fires (added 2026-11-16)
#
# The owner's decision of 2026-11-16: the laser fires on the release after a completed
# two-second hold, not on the hold itself; a pedal that cannot be read while the laser may
# run stops the job (ruling 9, built on the designer's recommendation); a stall from the
# press that began the hold to the first list refuses the start (ruling 7).

HELD_TOO_LONG = (
    "The pedal was held too long, so nothing was engraved: lift your foot, then hold it again."
)
PEDAL_UNREADABLE = "The pedal could not be read while engraving."


def test_the_hold_alone_never_fires_and_a_foot_kept_down_is_told_it_held_too_long() -> None:
    rig = Rig()
    rig.releasing()
    hold = rig.last("hold")
    assert hold is not None
    assert rig.loop.snapshot.deadline == pytest.approx(
        rig.last("hold_completed").at + GATE.release_window_s,  # type: ignore[union-attr]
        abs=STEP,
    )

    rig.run(GATE.release_window_s + 0.2)  # the foot stays down past the window

    cancelled = rig.last("hold_cancelled")
    assert cancelled is not None
    assert cancelled.detail == HELD_TOO_LONG
    assert rig.gate_state is GateState.PREVIEW
    rig.release()  # the late release fires nothing
    rig.run(1.0)
    assert rig.last("permit_issued") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]
    # He lifts, and may hold again: this time the release engraves.
    rig.press()
    rig.run_until("hold_started", 0.5)
    rig.answer_journal(True)
    rig.run_until("hold_completed", 2.5)
    rig.release()
    rig.run_until("engrave_started", 0.5)
    rig.run_until("done", 3.0)


def test_a_lasting_short_after_a_tap_never_fires_through_the_loop() -> None:
    """The fault the owner's decision closes, through the loop, the link and the simulator:
    a brief contact (the tap) and then one that never opens. The hold completes and asks for
    the release, the window ends, the stuck-pedal rule faults at stuck_s, and nothing that
    can emit ever reaches the board."""
    rig = Rig()
    rig.holding()
    rig.answer_journal(True)
    rig.run(PEDAL.stuck_s + 2.0)

    assert rig.last("hold_completed") is not None
    assert rig.last("hold_cancelled") is not None
    assert rig.last("permit_issued") is None
    assert rig.gate_state is GateState.FAULT
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_a_stop_press_through_the_loop_is_not_lost_when_every_turn_is_slow() -> None:
    """The stall confirmation's p_deaf.py, now a test. Every turn of the loop slowed past
    max_sample_gap_s (0.15 s: a Pi that swaps), under the link's and the gate's stall limits.
    It used to run the job to its end with a stop press never seen. Now the first reading
    that comes too late is a LOST, and the job stops at once (ruling 9)."""
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.engraving()
    sim = rig.sim
    assert sim is not None
    slow_from = rig.clock.now()
    for _ in range(10):
        rig.clock.sleep(0.15)
        rig.loop.step()
        rig.collect()

    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.detail == PEDAL_UNREADABLE
    # The first slow turn: the oscillator-off is the stop's first transfer (the report
    # follows the stop, which waits for the beam to come home).
    stopped = min(c.time for c in sim.mo_log if c.source == "single" and c.time >= slow_from)
    assert stopped <= slow_from + 0.15 + STEP
    assert rig.gate_state is GateState.SPENT
    assert rig.last("done") is None
    assert rig.last("fault") is None
    assert [e for e in sim.emissions if e.start_time > stopped] == []
    assert_left_safe(sim)


def test_a_link_too_slow_to_read_the_pedal_while_engraving_stops_the_job() -> None:
    """The other half of ruling 9: every USB transfer slowed to 45 ms while a chunk of a
    second runs, so the readings (the loop's poll and the pump's, each turn) come 45 to 55
    ms apart: more than debounce_s, less than max_sample_gap_s, and the turns well under the
    gate's tick limit. A press shorter than a turn could come and go unseen. Within a little
    over half a second the pedal is said to be unreadable and the job stops."""
    rig = Rig(plan=LONG_PLAN)  # chunks of up to a second
    rig.engraving()
    sim = rig.sim
    assert sim is not None
    slow_from = rig.clock.now()
    sim.slow_transfers(0.045)
    rig.run(2.0, lambda: rig.last("interrupted") is not None)

    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.detail == PEDAL_UNREADABLE
    # Half a second of slow readings; the reading that shows it is fed to the monitor the
    # turn after it was taken (about 0.1 s a turn here), and the oscillator-off is the stop's
    # first transfer (45 ms). Measured: 0.66 s. The report comes later, once the slowed stop
    # has brought the beam home.
    stopped = min(c.time for c in sim.mo_log if c.source == "single" and c.time >= slow_from)
    assert stopped - slow_from < 0.5 + 0.3
    assert rig.gate_state is GateState.SPENT
    assert rig.last("done") is None
    assert rig.last("fault") is None


def engraving_no_more(rig: Rig) -> bool:
    return rig.gate_state is not GateState.ENGRAVING


def slow_turns(rig: Rig, turn_s: float, seconds: float, stop: Callable[[], bool] | None = None):
    """Turns of the loop ``turn_s`` apart for ``seconds``: a Pi whose laser thread is slowed."""
    end = rig.clock.now() + seconds
    while rig.clock.now() < end:
        rig.loop.step()
        rig.collect()
        if stop is not None and stop():
            return
        rig.clock.sleep(turn_s)


@pytest.mark.parametrize("turn_s", [0.045, 0.06, 0.08, 0.099])
def test_slow_turns_while_engraving_stop_the_job_although_each_turn_reads_twice(
    monitor_readings_spy: list[float], turn_s: float
) -> None:
    """Added for the verifiers' defect D1 of 2026-11-17 (loop_pairs.py). While the link
    engraves the loop reads the pedal twice a turn, its poll and the pump's, a millisecond
    apart. The monitor's SLOW used to need every reading more than debounce_s after the one
    before, so each pair ended the stretch: with turns of 45 to 99 ms nothing was ever said,
    an 80 ms stop press went unseen, and the job ran on. Now the job stops within about 0.6 s
    as a pedal that could not be read (ruling 9)."""
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.engraving()
    slow_from = rig.clock.now()
    slow_turns(rig, turn_s, 1.0, lambda: rig.gate_state is not GateState.ENGRAVING)

    after = [at for at in monitor_readings_spy if at > slow_from]
    gaps = [later - earlier for earlier, later in itertools.pairwise(after)]
    assert min(gaps) < 0.005  # the readings do come in pairs
    interrupted = rig.last("interrupted")
    assert interrupted is not None, rig.kinds()
    assert interrupted.detail == PEDAL_UNREADABLE
    assert interrupted.at - slow_from <= 0.6 + turn_s
    assert rig.gate_state is GateState.SPENT
    assert rig.last("done") is None
    assert_left_safe(rig.sim)  # type: ignore[arg-type]


def test_an_eighty_ms_stop_press_between_slow_turns_is_not_lost() -> None:
    """Added for the verifiers' defect D1 of 2026-11-17 (loop_stop_press.py): an 80 ms press
    made between two turns 95 ms apart was never seen, and the job kept engraving. However
    the press falls, the engraving now ends: by the press, or as a pedal that could not be
    read."""
    for offset in (0.0, 0.01, 0.03, 0.05):
        rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
        rig.engraving()
        sim = rig.sim
        assert sim is not None
        start = rig.clock.now() + 0.3 + offset
        sim.script_input(PEDAL_BIT, [(start, PRESSED), (start + 0.08, RELEASED)])
        slow_turns(rig, 0.095, 1.5, functools.partial(engraving_no_more, rig))
        assert rig.gate_state is GateState.SPENT, offset
        assert rig.last("interrupted") is not None, offset
        assert rig.last("done") is None, offset


@pytest.mark.parametrize("turn_s", [0.045, 0.06, 0.08, 0.099])
def test_slow_turns_after_the_hold_completed_fire_nothing(turn_s: float) -> None:
    """Added for the verifiers' defects D1 and D2 of 2026-11-17 (loop_pairs.py ... releasing,
    failing.py slow): the turns slow once the hold has completed, the foot stays down a
    second, then lifts. SLOW never came, or came once and was dropped in RELEASING, and the
    release fired. Now the hold ends: nothing is emitted, and the operator is told why."""
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.releasing()
    slow_turns(rig, turn_s, 1.0)
    rig.release()
    slow_turns(rig, turn_s, 1.5)
    assert rig.last("permit_issued") is None, rig.kinds()
    assert rig.last("engrave_started") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]
    assert rig.gate_state in (GateState.ARMED, GateState.PREVIEW)
    ended = [r for r in rig.seen if r.kind in ("preview_off", "hold_cancelled")]
    assert ended, rig.kinds()


@pytest.mark.parametrize("starts_at", [0.05, 0.3, 1.0])
def test_a_slow_stretch_that_begins_after_the_hold_fires_nothing(starts_at: float) -> None:
    """Added for the verifiers' defect D2 of 2026-11-17 (failing.py slow): readings 45 to 95
    ms apart begin some time after the HOLD, and the release comes at 1.6 s. As built, 120 of
    120 such runs fired and engraved to the end."""
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.releasing()
    rig.run(starts_at)
    end = rig.clock.now() + 2.5
    released = False
    turn = 0
    while rig.clock.now() < end:
        if not released and rig.clock.now() >= end - 2.5 + 1.6 - starts_at:
            rig.release()
            released = True
        rig.loop.step()
        rig.collect()
        rig.clock.sleep((0.045, 0.07, 0.095)[turn % 3])
        turn += 1
    assert rig.last("permit_issued") is None, rig.kinds()
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]


def test_ten_ms_turns_reading_twice_stop_nothing_and_say_nothing_slow(
    monitor_readings_spy: list[float],
) -> None:
    """The other side of the defect D1 fix: the station's own loop, a turn every 10 ms with
    two readings each, engraves a job of sixty chunks to its end, and the pedal is never said
    to be slow."""
    rig = Rig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
    rig.engraving()
    rig.run_until("done", 5.0)
    assert rig.last("interrupted") is None
    assert rig.last("pedal_read_slowly") is None
    assert rig.loop.snapshot.pedal_reads_slow is False


def test_a_stall_the_link_caught_while_the_foot_awaits_release_ends_the_red_dot() -> None:
    """Ruling 7 in RELEASING: the link's guard catches a stall (0.3 s, under the gate's own
    0.5 s), the loop tells the gate at once, and the release after it fires nothing. The
    operator is told to tap and hold again."""
    rig = Rig()
    rig.releasing()
    rig.clock.sleep(0.3)
    rig.release()
    rig.run(0.5)

    off = rig.last("preview_off")
    assert off is not None
    assert off.detail == (
        "The station stalled during the hold, so nothing was engraved: tap, then hold again."
    )
    assert rig.gate_state is GateState.ARMED
    assert rig.last("permit_issued") is None
    assert emission_capable(rig.sim) == []  # type: ignore[arg-type]
    rig.run(0.5)
    rig.tap()  # a new tap brings the red dot back
    assert rig.gate_state is GateState.PREVIEW


def test_a_link_that_counts_on_another_clock_is_never_opened() -> None:
    """Added for the owner's ruling 7 of 2026-11-16: the gate takes the pedal's times from
    the link's clock and its Ticks from the loop's, and the permit's age is judged on the
    link's, so the two must be one clock (CLOCK_BOOTTIME on the Pi)."""
    rig = Rig()
    other = SimClock()

    def make_link(redeem: Callable[..., bool]) -> SafeLink:
        assert rig.sim is not None
        link = SafeLink(
            rig.sim, SETTINGS, FIELD, cor=None, redeem=redeem, clock=other.now, sleep=other.sleep
        )
        rig.links.append(link)
        return link

    rig.loop = LaserLoop(
        make_link=make_link,
        present=lambda: rig.power,
        pedal=PEDAL,
        gate=GATE,
        request_journal=rig.request_journal,
        reports=rig.reports,
        clock=rig.clock.now,
        sleep=rig.clock.sleep,
    )
    rig.run(6.0)
    rig.switch_on()
    rig.run(2.0)

    failed = rig.last("open_failed")
    assert failed is not None
    assert failed.detail == laserloop_module.DIFFERENT_CLOCKS
    assert rig.gate_state is GateState.OFFLINE
    assert rig.links
    assert rig.links[-1].mode is LinkMode.CLOSED
    assert rig.sim is not None
    assert rig.sim.write_count == 0


def test_the_station_clock_is_the_boot_clock_by_default() -> None:
    # Added for the owner's ruling 7 of 2026-11-16: on Linux CLOCK_BOOTTIME, which counts a
    # suspend, so a suspended machine is a stall; elsewhere the monotonic clock.
    import inspect  # noqa: PLC0415
    import time  # noqa: PLC0415

    assert inspect.signature(LaserLoop).parameters["clock"].default is link_module.boot_clock
    assert inspect.signature(SafeLink).parameters["clock"].default is link_module.boot_clock
    before = link_module.boot_clock()
    assert link_module.boot_clock() >= before
    if hasattr(time, "CLOCK_BOOTTIME"):
        assert abs(link_module.boot_clock() - time.clock_gettime(time.CLOCK_BOOTTIME)) < 1.0
    else:
        assert abs(link_module.boot_clock() - time.monotonic()) < 1.0


@pytest.mark.parametrize("limit_s", [0.05, 0.1, 0.3])
def test_the_configured_stall_limit_is_given_to_every_link(limit_s: float) -> None:
    """Added for the owner's ruling 7 of 2026-11-16: the link always used its own 0.25 s,
    whatever the configuration said."""
    rig = Rig()
    rig.loop = LaserLoop(
        make_link=rig.make_link,
        present=lambda: rig.power,
        pedal=PEDAL,
        gate=GATE,
        request_journal=rig.request_journal,
        reports=rig.reports,
        clock=rig.clock.now,
        sleep=rig.clock.sleep,
        stall_limit_s=limit_s,
    )
    rig.armed_after_power_on()
    assert rig.links[-1].stall_limit_s == limit_s


@pytest.mark.parametrize("limit_s", [0.04, 0.03])
def test_a_stall_limit_not_above_the_debounce_time_is_refused(limit_s: float) -> None:
    with pytest.raises(ConfigError):
        LaserLoop(
            make_link=lambda redeem: pytest.fail("never made"),
            present=lambda: False,
            pedal=PEDAL,
            gate=GATE,
            request_journal=lambda job, request: None,
            reports=queue.Queue(),
            stall_limit_s=limit_s,
        )


def test_a_link_whose_own_stall_limit_is_not_above_the_debounce_time_is_never_opened() -> None:
    rig = Rig()
    slow_pedal = replace(PEDAL, debounce_s=0.06, tap_min_s=0.08)

    def make_link(redeem: Callable[..., bool]) -> SafeLink:
        assert rig.sim is not None
        link = SafeLink(
            rig.sim,
            SETTINGS,
            FIELD,
            cor=None,
            redeem=redeem,
            clock=rig.clock.now,
            sleep=rig.clock.sleep,
            stall_limit_s=0.05,
        )
        rig.links.append(link)
        return link

    rig.loop = LaserLoop(
        make_link=make_link,
        present=lambda: rig.power,
        pedal=slow_pedal,
        gate=GATE,
        request_journal=rig.request_journal,
        reports=rig.reports,
        clock=rig.clock.now,
        sleep=rig.clock.sleep,
    )
    rig.run(6.0)
    rig.switch_on()
    rig.run(2.0)
    failed = rig.last("open_failed")
    assert failed is not None
    assert failed.detail == laserloop_module.STALL_LIMIT_TOO_SHORT
    assert rig.gate_state is GateState.OFFLINE


def test_the_gate_is_given_the_pedals_stuck_time_for_the_release_window() -> None:
    # Added for the owner's decision of 2026-11-16: the window must end before a foot kept
    # down could read as a stuck pedal (release_window_s < stuck_s - hold_s).
    short = replace(PEDAL, stuck_s=4.0)  # 4 - 2 = 2 s, under the 3 s window
    with pytest.raises(ConfigError, match="release_window_s"):
        LaserLoop(
            make_link=lambda redeem: pytest.fail("never made"),
            present=lambda: False,
            pedal=short,
            gate=GATE,
            request_journal=lambda job, request: None,
            reports=queue.Queue(),
        )
    LaserLoop(
        make_link=lambda redeem: pytest.fail("never made"),
        present=lambda: False,
        pedal=short,
        gate=replace(GATE, release_window_s=1.5),
        request_journal=lambda job, request: None,
        reports=queue.Queue(),
    )


# --------------------------------------------------------------- static checks


def test_the_station_layer_never_makes_a_permit_and_starts_emission_in_one_place() -> None:
    source = Path(laserloop_module.__file__).parent
    starts = 0
    for name in ("laserloop.py", "station.py", "stationd.py", "safeoff.py", "sdnotify.py"):
        tree = ast.parse((source / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                assert called != "Permit", f"{name} makes a Permit"
                assert called not in ("write", "read") or name != "laserloop.py", name
                if called == "start_engrave":
                    starts += 1
    assert starts == 1


# ------------------------------------------- the streamed preview (lmc.md, 2026-11-20)

STREAM = settings_with(preview_mode="stream", preview_speed_mm_s=1000.0)
WIDE_PLAN = replace(
    PLAN,
    preview=((-15.0, -10.0), (15.0, -10.0), (15.0, 10.0), (-15.0, 10.0)),
    bounds_mm=(-20.0, -20.0, 20.0, 20.0),
    digest="ef" * 32,
)
"""A 30 x 20 mm box, 100 mm round. At 1000 mm/s one loop takes 0.1 s, and the stream's first
packet (62 loops) about 6.2 s."""


@pytest.mark.parametrize("underrun", ["wait", "end", "replay"])
def test_a_hold_counts_after_one_loop_of_a_streamed_box_not_after_its_first_packet(
    underrun: str,
) -> None:
    # The gate wants one loop of the outline before a press may start a hold. A fed list
    # never ends, so the link says "once round" by its clock after the first loop; were it
    # to wait for the first packet, a hold in its first six seconds would be ignored.
    rig = Rig(settings=STREAM, plan=WIDE_PLAN, options=SimOptions(underrun=underrun))
    assert len(rig.prepared.preview.chunks) == 4
    rig.previewing()  # the tap, then 2.5 s: well inside the first packet

    fed = rig.links[-1].stream_fed
    assert fed is not None
    _, started_at, lead_in_s, _ = fed
    assert rig.clock.now() - started_at < lead_in_s - 2.0
    assert rig.sim is not None
    assert rig.sim.running

    rig.press()
    rig.run_until("hold_started", 0.5)
    assert rig.gate_state is GateState.HOLDING
    assert rig.last("hold_ignored") is None

    rig.answer_journal(True)
    rig.run_until("hold_completed", 2.5)
    rig.release()
    rig.run_until("engrave_started", 0.5)
    rig.run_until("done", 3.0)

    assert rig.gate_state is GateState.SPENT
    marks = [emission for emission in rig.sim.emissions if emission.kind == "mark"]
    assert len(marks) == sum(len(path.points) - 1 for path in WIDE_PLAN.passes[0].paths)
    # Every mark is the plan's: nothing was marked from the corner the red dot was on.
    assert all(emission.mo_on for emission in marks)
    assert_left_safe(rig.sim)


# The other side of the rule cannot arise at the gate: a box that streams goes once round in
# at most 20 s / 64 = 0.31 s, and the gate lets no hold begin in a preview's first second
# (``min_preview_s`` is at least 1.0). Before the first loop is over ``loops`` is 0: that is
# tested at the link (test_lmc_stream.py).


@pytest.mark.parametrize("origin", ["power_on", "local"])
def test_auto_preview_survives_slow_prepare_without_false_stall(origin: str) -> None:
    """Reproduces the real-Pi bug where link.prepare() takes >500 ms (max_tick_gap_s) in pure
    Python: entering PREVIEW via auto_preview must stay in PREVIEW on the next turn instead of
    immediately stopping as 'stalled'."""
    rig = Rig(gate=GateConfig(warmup_s=3.0, auto_arm=True, auto_preview=True, max_tick_gap_s=0.5))
    rig.run(6.0)
    rig.switch_on()
    rig.run_until("attached", 2.0)
    if origin == "local":
        # Move from IDLE to SPENT so local offer exercises SPENT -> PREVIEW too.
        rig.run(rig.loop._gate._cfg.arm_window_s + 0.2)
        assert rig.gate_state is GateState.SPENT
    link = rig.links[-1]
    real_prepare = link.prepare

    def slow_prepare(*args: object, **kwargs: object) -> None:
        real_prepare(*args, **kwargs)  # type: ignore[arg-type]
        rig.clock.sleep(0.65)  # slower than max_tick_gap_s (0.5 s), like Pi 4 verification

    link.prepare = slow_prepare  # type: ignore[method-assign]
    rig.loop.offer(rig.armed, origin)  # type: ignore[arg-type]
    rig.loop.step()
    rig.collect()
    assert rig.gate_state is GateState.PREVIEW
    assert rig.last("preview_on") is not None

    # Subsequent turns must keep previewing with zero false 'stalled' stop.
    rig.run(0.5)
    assert rig.gate_state is GateState.PREVIEW
    assert rig.last("preview_off") is None
    assert link.mode is LinkMode.PREVIEW


def test_reset_link_reconnects_fresh_when_idle_and_ignores_engraving() -> None:
    """``reset_link`` cleanly drops and re-opens the USB link when idle/armed/previewing so
    a new lens .cor table uploads fresh, and refuses to interrupt an active engraving."""
    rig = Rig()
    rig.run(6.0)
    rig.switch_on()
    rig.run_until("attached", 2.0)
    assert len(rig.links) == 1

    rig.loop.reset_link("lens switched")
    detached = rig.run_until("detached", 1.0)
    assert detached.gate_state is GateState.OFFLINE
    reattached = rig.run_until("attached", 2.0)
    assert reattached.fresh is False
    assert len(rig.links) == 2

    # Never drop the link while engraving: the mark finishes without detaching.
    eng_rig = Rig()
    eng_rig.engraving()
    links_before = len(eng_rig.links)
    eng_rig.loop.reset_link("lens switched")
    eng_rig.run_until("done", 3.0)
    assert eng_rig.last("detached") is None
    assert eng_rig.last("done") is not None
    assert len(eng_rig.links) == links_before


def test_multi_second_prepare_keeps_watchdog_heartbeat_alive_and_starts_preview() -> None:
    """A large job whose SafeLink.prepare() takes >5 s on a Pi must refresh the loop's
    heartbeat via on_progress so the 5 s watchdog never kills stationd, and request_stop()
    mid-prepare must abort promptly without arming."""
    rig = Rig(gate=GateConfig(warmup_s=3.0, auto_arm=True, auto_preview=True, max_tick_gap_s=0.5))
    rig.run(6.0)
    rig.switch_on()
    rig.run_until("attached", 2.0)
    link = rig.links[-1]
    real_prepare = link.prepare
    max_heartbeat_age = 0.0
    progress_calls = 0

    def slow_chunks_prepare(*args: object, **kwargs: object) -> None:
        nonlocal max_heartbeat_age, progress_calls
        cb = kwargs.get("on_progress")
        assert callable(cb)

        def wrapped_cb() -> None:
            nonlocal max_heartbeat_age, progress_calls
            progress_calls += 1
            rig.clock.sleep(3.2)  # 2+ calls = >6.4 s (> 5 s watchdog)
            cb()
            hb = rig.loop.snapshot.heartbeat
            assert hb is not None
            max_heartbeat_age = max(max_heartbeat_age, rig.clock.now() - hb)

        kwargs["on_progress"] = wrapped_cb
        real_prepare(*args, **kwargs)  # type: ignore[arg-type]

    link.prepare = slow_chunks_prepare  # type: ignore[method-assign]
    started = rig.clock.now()
    rig.loop.offer(rig.armed, "local")  # type: ignore[arg-type]
    rig.loop.step()
    rig.collect()

    assert progress_calls >= 2
    assert rig.clock.now() - started > 5.0
    assert max_heartbeat_age < 1.0
    assert rig.loop.snapshot.heartbeat is not None
    assert rig.clock.now() - rig.loop.snapshot.heartbeat < 1.0
    assert rig.gate_state is GateState.PREVIEW
    assert rig.last("preview_on") is not None
    assert rig.last("preview_off") is None

    # Aborting via request_stop() mid-prepare leaves the gate unarmed without raising.
    rig2 = Rig(gate=GateConfig(warmup_s=3.0, auto_arm=True, auto_preview=True))
    rig2.run(6.0)
    rig2.switch_on()
    rig2.run_until("attached", 2.0)
    link2 = rig2.links[-1]
    real_prepare2 = link2.prepare

    def aborting_prepare(*args: object, **kwargs: object) -> None:
        cb = kwargs.get("on_progress")
        assert callable(cb)

        def abort_cb() -> None:
            rig2.loop.request_stop()
            cb()

        kwargs["on_progress"] = abort_cb
        real_prepare2(*args, **kwargs)  # type: ignore[arg-type]

    link2.prepare = aborting_prepare  # type: ignore[method-assign]
    rig2.loop.offer(rig2.armed, "local")  # type: ignore[arg-type]
    rig2.loop.step()
    rig2.collect()
    assert rig2.gate_state is GateState.IDLE
    assert rig2.last("preview_on") is None
