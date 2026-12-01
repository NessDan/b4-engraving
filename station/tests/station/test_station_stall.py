"""The laser loop and SafeLink together after a stall inside a turn (interlock D1).

Added after the confirmation of 2026-11-16. The loop gives the gate its Tick before it
pumps the link, so a stall that begins between two turns is the gate's to see. A stall
that begins inside a turn, after the Tick and before the next chunk's ``ExecuteList``,
once let one more chunk start about 8 ms after the thread woke, with no new gesture
(the confirmation's probe ``c_stall_in_turn.py``). The link now catches it: ``pump()``
starts nothing more, stops the board and raises ``Stalled``. The loop then holds the
gate's next Tick back until the gate sees the gap itself, so that the job ends as every
stalled engraving ends: the gate SPENT and an "interrupted" report, "The station stalled
while engraving.", which the supervisor records as INTERRUPTED.

Each test injects one stall, of 0.3, 0.6, 3.0 or 30 s, at every point of several turns of a
job of many 50 ms chunks: between two turns, between the poll and the Tick, between the
Tick and the pump, and right after every single write and read the board takes (between
two transfers of the pump, between the last transfer of one chunk and the first of the
next, or while a reply is awaited). The board runs on by itself through the stall. The
simulator and the loop share a virtual clock; nothing here touches USB.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable

import pytest
from test_station_laserloop import (
    GATE,
    LONG_PLAN,
    PEDAL,
    SHORT_CHUNKS,
    STEP,
    Rig,
    TrippingSim,
    assert_left_safe,
    emission_capable,
    monitor_readings,
    settings_with,
)

from laserstation.interlock import PEDAL_UNREADABLE, SLOW_READINGS_S, GateState
from laserstation.interlock.machine import STALLED_WHILE_ENGRAVING
from laserstation.lmc import link as link_module
from laserstation.lmc import opcodes as op
from laserstation.lmc.link import LinkMode
from laserstation.lmc.simlmc import SimLmc, SimOptions
from laserstation.model import ControllerSettings

STALLS_S = (0.3, 0.6, 3.0, 30.0)
TURNS = 6
"""The turns swept: more than one whole cycle of a 50 ms chunk at a turn every 10 ms or so,
so at least one turn in which a chunk ends and the next is begun."""

SETTINGS_BY_DIALECT: dict[str, ControllerSettings] = {
    "ezcad": SHORT_CHUNKS,
    "galvoplotter": settings_with(dialect="galvoplotter", max_chunk_s=0.05),
}


class StallingSim(TrippingSim):
    """The loop's simulator, whose host stalls once: just after the board's n-th write or
    read (``stall_at``), or when a test calls ``stall()``. Virtual time jumps by
    ``stall_s`` while the board runs on by itself."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.stall_at: tuple[str, int] | None = None
        self.stall_s = 0.0
        self.stalled_at: float | None = None
        self.resumed_at: float | None = None

    def stall(self) -> None:
        self.stalled_at = self.clock.now()
        self.clock.sleep(self.stall_s)
        self.resumed_at = self.clock.now()

    def write(self, data: bytes) -> None:
        super().write(data)
        if self.stall_at == ("write", self.write_count):
            self.stall_at = None
            self.stall()

    def read(self) -> bytes:
        reply = super().read()
        if self.stall_at == ("read", self.read_count):
            self.stall_at = None
            self.stall()
        return reply


class StallRig(Rig):
    """The laser loop's test rig, on a ``StallingSim``."""

    def switch_on(self) -> None:
        self.sim = StallingSim(self.clock, self.options)
        self.sims.append(self.sim)
        self.power = True

    @property
    def board(self) -> StallingSim:
        assert isinstance(self.sim, StallingSim)
        return self.sim


Point = tuple[str, int]
"""("write", n) or ("read", n): right after the board's n-th write or read. ("between turns",
k), ("before the Tick", k), ("after the Tick", k): at that place in the k-th turn swept."""


def engraving_rig(
    settings: ControllerSettings, stall_s: float = 0.0, **options: object
) -> StallRig:
    """A job of many 50 ms chunks, 0.2 s into its engraving."""
    rig = StallRig(settings=settings, plan=LONG_PLAN, **options)  # type: ignore[arg-type]
    rig.engraving()
    rig.run(0.2)
    rig.board.stall_s = stall_s
    return rig


def hook(rig: StallRig, method: str, turn: list[int], at: tuple[str, int], when: str) -> None:
    """Make the link's ``method`` stall the host when the turn ``at`` names comes: ``when``
    "after" the method returns (drain_samples: then the Tick follows) or "before" it runs
    (pump: the Tick has just been given). Once."""
    link = rig.links[-1]
    original: Callable[[], object] = getattr(link, method)
    done = [False]

    def wrapped() -> object:
        here = (at[0], turn[0]) == at and not done[0]
        if here and when == "before":
            done[0] = True
            rig.board.stall()
        result = original()
        if here and when == "after":
            done[0] = True
            rig.board.stall()
        return result

    setattr(link, method, wrapped)


def turns(rig: StallRig, point: Point | None = None) -> None:
    """``TURNS`` turns of the loop, with the host stalling at ``point``."""
    turn = [-1]
    if point is not None and point[0] == "before the Tick":
        hook(rig, "drain_samples", turn, point, "after")
    if point is not None and point[0] == "after the Tick":
        hook(rig, "pump", turn, point, "before")
    if point is not None and point[0] in ("write", "read"):
        rig.board.stall_at = point
    for index in range(TURNS):
        turn[0] = index
        if point == ("between turns", index):
            rig.board.stall()
        rig.loop.step()
        rig.collect()
        rig.clock.sleep(STEP)


def points_of(settings: ControllerSettings) -> list[Point]:
    """Every point of ``TURNS`` turns of the job, from a run with no stall."""
    dry = engraving_rig(settings)
    sim = dry.board
    writes, reads, records = sim.write_count, sim.read_count, len(sim.records)
    turns(dry)
    started = [r for r in sim.records[records:] if r.opcode == op.ExecuteList]
    assert started, "the turns swept begin no chunk"
    places = ("between turns", "before the Tick", "after the Tick")
    return [
        *((place, turn) for turn in range(TURNS) for place in places),
        *(("write", n) for n in range(writes + 1, sim.write_count + 1)),
        *(("read", n) for n in range(reads + 1, sim.read_count + 1)),
    ]


def chunk_starts(sim: SimLmc, rig: Rig) -> list[float]:
    """When the board was told to run a chunk of the mark job."""
    packets = {packet for chunk in rig.prepared.mark.chunks for packet in chunk.packets}
    starts: list[float] = []
    last: object = None
    for record in sim.records:
        if record.kind == "list":
            last = record.data
        elif record.opcode == op.ResetList:
            last = None
        elif record.opcode == op.ExecuteList and last in packets:
            starts.append(record.time)
    return starts


@pytest.mark.parametrize("stall_s", STALLS_S)
@pytest.mark.parametrize("dialect", list(SETTINGS_BY_DIALECT))
def test_after_a_stall_anywhere_in_a_turn_no_chunk_starts_and_the_job_ends_interrupted(
    dialect: str, stall_s: float
) -> None:
    settings = SETTINGS_BY_DIALECT[dialect]

    for point in points_of(settings):
        rig = engraving_rig(settings, stall_s)
        turns(rig, point)
        rig.run(1.0)

        sim = rig.board
        began, woke = sim.stalled_at, sim.resumed_at
        assert began is not None, point
        assert woke is not None, point
        assert [t for t in chunk_starts(sim, rig) if t > began] == [], point
        assert [e for e in sim.emissions if e.start_time >= woke] == [], point
        assert emission_capable(sim, since=woke) == [], point
        assert rig.gate_state is GateState.SPENT, point
        interrupted = rig.last("interrupted")
        assert interrupted is not None, point
        assert interrupted.detail == STALLED_WHILE_ENGRAVING, point
        assert interrupted.gate_state is GateState.SPENT
        assert interrupted.job_digest == rig.armed.digest
        assert interrupted.at >= woke
        assert rig.last("done") is None, point
        assert rig.last("fault") is None, point
        assert rig.loop.snapshot.link_mode is LinkMode.IDLE
        assert_left_safe(sim)


@pytest.mark.parametrize("stall_s", [0.3, 0.45])
def test_a_stall_the_gate_alone_would_not_see_still_ends_the_job_within_its_tick_limit(
    stall_s: float,
) -> None:
    """A stall longer than the link's limit (0.25 s) and shorter than the gate's own
    (``max_tick_gap_s``, 0.5 s here), inside the pump: the link stops the board at once, and
    the loop holds the gate's Tick back until the gate sees a gap of more than its limit.
    The job ends then, no later, with the gate's own sentence."""
    rig = engraving_rig(SHORT_CHUNKS, stall_s)
    turns(rig, ("after the Tick", 1))
    sim = rig.board
    woke = sim.resumed_at
    assert woke is not None
    stopped = min(c.time for c in sim.mo_log if c.source == "single" and c.time >= woke)
    assert stopped == woke  # the link's own stop, in the very pump that woke

    rig.run(GATE.max_tick_gap_s)

    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.detail == STALLED_WHILE_ENGRAVING
    assert interrupted.gate_state is GateState.SPENT
    assert sim.stalled_at is not None
    # The gate's limit, the stop's own wait for the harmless list to bring the beam home
    # (some 60 ms), and a turn.
    assert interrupted.at - sim.stalled_at <= GATE.max_tick_gap_s + 0.1


@pytest.mark.parametrize("stall_s", [0.3, 3.0])
def test_after_a_stall_inside_a_turn_of_the_preview_the_red_dot_comes_back_only_with_a_tap(
    stall_s: float,
) -> None:
    """The same guard on the red dot: a stall inside a turn of the preview, at every write
    and read of a turn that starts the outline again and of the turn before it. The outline
    does not come back; the gate is ARMED with the job still loaded, and only a new tap
    shows it again.

    Changed 2026-11-19: "starts the outline again" was the one preview list uploaded once
    more. The preview is now two lists (the lead-in once, then the loop list every time, so
    that the red box does not go back to the centre), so the turn looked for is the one
    that uploads the next preview list, whichever of the two it is; and after the stall
    neither of them may be uploaded. (As it stood, the loop below waited for ever for the
    lead-in to be uploaded a second time.)"""
    dry = StallRig()
    dry.previewing()
    preview = {packet for chunk in dry.prepared.preview.chunks for packet in chunk.packets}
    assert len(preview) == 2
    sim = dry.board

    def uploads(board: object) -> list[float]:
        return [r.time for r in board.records if r.kind == "list" and r.data in preview]  # type: ignore[attr-defined]

    restarted = len(uploads(sim))
    assert restarted >= 1
    counts = [(sim.write_count, sim.read_count)]
    while len(uploads(sim)) == restarted:
        assert dry.clock.now() < 30.0, "the next preview list never came"
        counts.append((sim.write_count, sim.read_count))
        dry.loop.step()
        dry.collect()
        dry.clock.sleep(STEP)
    writes, reads = counts[-2]  # the turn before the one that starts the outline again, and it
    points = [("write", n) for n in range(writes + 1, sim.write_count + 1)] + [
        ("read", n) for n in range(reads + 1, sim.read_count + 1)
    ]

    for point in points:
        rig = StallRig()
        rig.previewing()
        board = rig.board
        board.stall_s = stall_s
        board.stall_at = point
        rig.run(stall_s + 1.0)

        began = board.stalled_at
        assert began is not None, point
        # Neither the loop list nor the lead-in is even uploaded after the stall.
        assert [t for t in uploads(board) if t > began] == [], point
        assert rig.gate_state is GateState.ARMED, point
        off = rig.last("preview_off")
        assert off is not None, point
        assert off.at >= began
        assert off.detail in ("The station stalled.", "The pedal reading was lost.")
        assert rig.loop.snapshot.link_mode is LinkMode.IDLE
        assert rig.loop.snapshot.job_digest == rig.armed.digest
        assert emission_capable(board) == []
        rig.run(1.0)
        rig.tap()
        assert rig.kinds().count("preview_on") == 2, point
        assert rig.gate_state is GateState.PREVIEW


@pytest.mark.parametrize("turn_s", [STEP, 0.04])
@pytest.mark.parametrize("transfer_s", [0.0005, 0.002, 0.003])
def test_a_whole_job_on_a_slow_bus_with_slow_turns_is_never_taken_for_a_stall(
    monkeypatch: pytest.MonkeyPatch, transfer_s: float, turn_s: float
) -> None:
    """The guard has room to spare: a job of sixty chunks with every USB transfer slowed and
    a turn of the loop only every 40 ms is never taken for a stall.

    Changed for the verifiers' defect D1 of 2026-11-17. This test said every such job runs to
    its end. It did only because the pedal monitor's SLOW could never come while the loop read
    the pedal twice a turn. A turn every 40 ms, or 50 ms chunks on 3 ms transfers (each
    chunk's start reads no input for 43 ms), leaves silences over debounce_s three times or
    more in half a second, in which a stop press of 80 ms can go unseen: ruling 9 now ends
    such a job as a pedal that could not be read. What this test is about still holds in every
    case: the stall guard never takes it for a stall, and nothing faults. Where the readings
    stay within debounce_s the job runs to its end, as before."""
    readings = monitor_readings(monkeypatch)
    rig = StallRig(settings=SHORT_CHUNKS, plan=LONG_PLAN, options=SimOptions(transfer_s=transfer_s))
    rig.engraving()
    started = rig.clock.now()
    end = started + 10.0
    while rig.last("done") is None and rig.last("interrupted") is None:
        assert rig.clock.now() < end, "the job did not finish"
        rig.loop.step()
        rig.collect()
        rig.clock.sleep(turn_s)

    assert rig.last("fault") is None
    assert rig.gate_state is GateState.SPENT
    assert_left_safe(rig.board)
    interrupted = rig.last("interrupted")
    silences = [b for a, b in itertools.pairwise(readings) if b - a > PEDAL.debounce_s]
    crowded = any(
        len([t for t in silences if at - SLOW_READINGS_S < t <= at]) >= 3 for at in silences
    )
    if interrupted is not None:
        assert interrupted.detail == PEDAL_UNREADABLE  # never a stall
        assert crowded
    else:
        assert len(chunk_starts(rig.board, rig)) == len(rig.prepared.mark.chunks)
    if turn_s == STEP:
        # The station's own loop, on a bus up to 3 ms a transfer, runs every job to its end:
        # each later chunk's start reads the inputs once more before its ExecuteList, so that
        # a chunk's start leaves no silence over debounce_s (it left 43 ms at 3 ms a transfer).
        assert interrupted is None
        assert not crowded


def test_the_gate_hears_at_once_of_a_stall_the_link_caught_and_a_press_after_it_is_moot() -> None:
    """Changed for the owner's rulings 7 and 9 of 2026-11-16. This was
    test_the_loop_holds_the_tick_back_only_until_the_gate_can_see_the_stall: after the link
    stopped for a stall shorter than the gate's own limit, the loop held the gate's next Tick
    back until the gate could see the gap, the gate stayed in ENGRAVING meanwhile, and a stop
    press in that time ended the job as a stop with the pedal. With ruling 9 a pedal reading
    lost in that stall would end the job first, as a pedal that could not be read, which is
    not what happened. The loop now tells the gate at once, by a Tick marked stalled: the job
    ends in the turn the link caught the stall, with the stall's own sentence; a press after
    it changes nothing, and the Ticks carry on."""
    rig = engraving_rig(SHORT_CHUNKS, 0.3)
    turns(rig, ("after the Tick", 1))
    assert rig.loop.snapshot.link_mode is LinkMode.IDLE  # the link has stopped
    assert rig.gate_state is GateState.SPENT  # and the gate has heard of it
    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.detail == STALLED_WHILE_ENGRAVING
    sim = rig.board
    assert sim.resumed_at is not None
    assert interrupted.at - sim.resumed_at < 0.1  # the stop's own wait, in the same turn

    rig.press()
    rig.run(0.1)
    rig.release()
    rig.run(1.0)
    assert rig.kinds().count("interrupted") == 1
    assert rig.last("fault") is None
    assert GATE.max_tick_gap_s > link_module.STALL_LIMIT_S  # why the gate must be told


def first_execute_of_the_start(settings: ControllerSettings) -> tuple[int, int]:
    """The write numbers of a start from the red dot: its first transfer, and the first
    chunk's ExecuteList, from a run with no stall."""
    dry = StallRig(settings=settings, plan=LONG_PLAN)
    dry.releasing()
    board = dry.board
    first = board.write_count + 1
    dry.release()
    dry.run_until("engrave_started", 0.5)
    packets = {packet for chunk in dry.prepared.mark.chunks for packet in chunk.packets}
    last: object = None
    for number, record in enumerate(board.records, start=1):
        if record.kind == "list":
            last = record.data
        elif record.opcode == op.ResetList:
            last = None
        elif record.opcode == op.ExecuteList and last in packets and number >= first:
            return first, number
    raise AssertionError("the start ran no chunk")


def first_that_can_emit_in_the_start(settings: ControllerSettings) -> int:
    """The write number of a start's first command that can emit, from a run from the red
    dot with no stall. Added 2026-11-18 (the oscillator, EZCAD2's way): in the ezcad dialect
    the host's oscillator-on, the write just before the first chunk's ExecuteList; in
    galvoplotter that ExecuteList itself. A stall before the board takes it refuses the
    start; one after it ends the job as a stall."""
    first, execute = first_execute_of_the_start(settings)
    dry = StallRig(settings=settings, plan=LONG_PLAN)
    dry.releasing()
    dry.release()
    dry.run_until("engrave_started", 0.5)
    for number, record in enumerate(dry.board.records, start=1):
        single = first <= number < execute and record.kind == "single"
        if single and op.classify(record.opcode, record.data).emission_capable:
            return number
    return execute


@pytest.mark.parametrize("stall_s", [0.3, 0.6, 3.0])
@pytest.mark.parametrize("dialect", list(SETTINGS_BY_DIALECT))
def test_a_stall_inside_the_starts_first_execute_list_ends_the_job_as_a_stall(
    dialect: str, stall_s: float
) -> None:
    """Added for the owner's ruling 7 of 2026-11-16. A stall after the board took the first
    chunk's ExecuteList (the stretch no host can close) is caught as soon as the reply is in:
    the link stops the list at once and raises Stalled from start_engrave. The loop tells the
    gate by a stalled Tick: the job ends SPENT, "interrupted", "The station stalled while
    engraving." It used to fall through as a link fault that needs a power cycle."""
    settings = SETTINGS_BY_DIALECT[dialect]
    _, execute = first_execute_of_the_start(settings)
    rig = StallRig(settings=settings, plan=LONG_PLAN)
    rig.releasing()
    rig.board.stall_s = stall_s
    rig.board.stall_at = ("write", execute)
    rig.release()
    rig.run(1.0)

    sim = rig.board
    woke = sim.resumed_at
    assert woke is not None
    assert rig.gate_state is GateState.SPENT
    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.detail == STALLED_WHILE_ENGRAVING
    assert rig.last("fault") is None
    assert rig.loop.snapshot.link_mode is LinkMode.IDLE
    off = min(c.time for c in sim.mo_log if c.source == "single" and c.time >= woke)
    assert off - woke < 0.002  # stopped at once, not a turn later
    assert len(chunk_starts(sim, rig)) == 1
    assert_left_safe(sim)


def test_the_loop_gives_every_link_the_pedals_gap_as_the_starts_own_limit() -> None:
    """Added for the verifiers' start attack D1 of 2026-11-17: the pedal monitor calls a
    silence over max_sample_gap_s LOST, which ends any job (ruling 9), so the link refuses a
    start across such a gap instead of starting a job that is then cut off."""
    rig = StallRig()
    rig.armed_after_power_on()
    link = rig.links[-1]
    assert link.start_gap_limit_s == PEDAL.max_sample_gap_s
    assert link.stall_limit_s == link_module.STALL_LIMIT_S  # the run's own limit is unchanged


@pytest.mark.parametrize("stall_s", [0.11, 0.15, 0.2, 0.24])
@pytest.mark.parametrize("dialect", list(SETTINGS_BY_DIALECT))
def test_a_stall_under_the_links_limit_inside_the_start_refuses_it_and_nothing_is_marked(
    dialect: str, stall_s: float
) -> None:
    """Added for the verifiers' start attack D1 of 2026-11-17 (sweep_sub.py). A stall of 0.10
    to 0.25 s at any write of the start before the first chunk's ExecuteList started the job:
    the link refused only gaps over its own 0.25 s, the pedal monitor then called the silence
    LOST, and the gate ended the job after a mark or two, 'interrupted', with the blank lost.
    Now the start is refused and nothing is marked; the job waits for a new gesture. (The
    first writes swept are the turns that read the release: there the silence is LOST, the
    hold ends and the red dot goes out, as before.) A stall after the board took the first
    ExecuteList cannot be prevented from the host; the link now stops that list at once, as
    a stall, and does not let it run until the pedal reading is called lost.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): the writes swept are those before
    the start's first command that can emit, which in the ezcad dialect is the host's
    oscillator-on, the write just before the ExecuteList; each is demanded as before. A
    stall at that oscillator-on, after the board took it, is no refused start: it is
    demanded below to end the job as a stall with no list run, nothing marked and the
    oscillator closed at once. The galvoplotter half is as before."""
    settings = SETTINGS_BY_DIALECT[dialect]
    first, execute = first_execute_of_the_start(settings)
    opens = first_that_can_emit_in_the_start(settings)
    assert opens == (execute - 1 if dialect == "ezcad" else execute)
    refusals = 0
    for point in range(first, opens):
        rig = StallRig(settings=settings, plan=LONG_PLAN)
        rig.releasing()
        rig.board.stall_s = stall_s
        rig.board.stall_at = ("write", point)
        rig.release()
        rig.run(0.5)

        assert rig.last("engrave_started") is None, point
        assert chunk_starts(rig.board, rig) == [], point
        assert rig.board.emissions == (), point
        assert rig.last("interrupted") is None, point
        assert rig.gate_state is GateState.ARMED, point
        assert_left_safe(rig.board)
        refused = rig.last("start_refused")
        if refused is None:
            assert rig.last("permit_issued") is None, point
            off = rig.last("preview_off")
            assert off is not None, point
            continue
        refusals += 1
        assert refused.detail == link_module.STALLED_BEFORE_START, point
    assert refusals > (opens - first) / 2

    if opens != execute:
        # ezcad: the stall comes inside the host's oscillator-on, after the board took it.
        rig = StallRig(settings=settings, plan=LONG_PLAN)
        rig.releasing()
        rig.board.stall_s = stall_s
        rig.board.stall_at = ("write", opens)
        rig.release()
        rig.run(0.5)
        interrupted = rig.last("interrupted")
        assert interrupted is not None
        assert interrupted.detail == STALLED_WHILE_ENGRAVING
        assert chunk_starts(rig.board, rig) == []
        assert rig.board.emissions == ()
        woke = rig.board.resumed_at
        assert woke is not None
        ons = [c for c in rig.board.mo_log if c.value == 1]
        assert [c.source for c in ons] == ["single"]
        off = min(c.time for c in rig.board.mo_log if c.source == "single" and c.time >= woke)
        assert off - woke < 0.002  # closed at once, with no list run
        assert_left_safe(rig.board)

    rig = StallRig(settings=settings, plan=LONG_PLAN)
    rig.releasing()
    rig.board.stall_s = stall_s
    rig.board.stall_at = ("write", execute)
    rig.release()
    rig.run(0.5)
    interrupted = rig.last("interrupted")
    assert interrupted is not None
    assert interrupted.detail == STALLED_WHILE_ENGRAVING
    woke = rig.board.resumed_at
    assert woke is not None
    off = min(c.time for c in rig.board.mo_log if c.source == "single" and c.time >= woke)
    assert off - woke < 0.002  # stopped as soon as the reply was in
    assert len(chunk_starts(rig.board, rig)) == 1
    assert_left_safe(rig.board)


@pytest.mark.parametrize("stall_s", [0.03, 0.05, 0.08])
def test_a_short_pause_inside_the_start_still_engraves_the_whole_job(stall_s: float) -> None:
    """The other side of start attack D1: pauses under the pedal's gap anywhere in the start
    still start the job, which runs to its end. (A pause over debounce_s in the turns that
    read the release makes that release not clean, by the release rule of start attack D5:
    nothing fires, and he holds again.)"""
    first, execute = first_execute_of_the_start(SHORT_CHUNKS)
    started = 0
    for point in range(first, execute + 1):
        rig = StallRig(settings=SHORT_CHUNKS, plan=LONG_PLAN)
        rig.releasing()
        rig.board.stall_s = stall_s
        rig.board.stall_at = ("write", point)
        rig.release()
        rig.run(0.5)
        if rig.last("permit_issued") is None:
            cancelled = rig.last("hold_cancelled")
            assert cancelled is not None, point
            assert cancelled.detail == "The press was not a clean one.", point
            assert stall_s > PEDAL.debounce_s, point
            assert rig.board.emissions == (), point
            continue
        started += 1
        rig.run_until("done", 5.0)
        assert rig.last("interrupted") is None, point
        assert rig.last("start_refused") is None, point
    assert started > (execute - first) / 2


@pytest.mark.parametrize("dialect", list(SETTINGS_BY_DIALECT))
def test_a_stall_while_the_start_uploads_refuses_it_and_a_new_gesture_engraves(
    dialect: str,
) -> None:
    """Added for the owner's ruling 7 of 2026-11-16: a stall at any moment from the press
    that began the hold to the first list's ExecuteList refuses the start; nothing fires,
    and the operator is told to tap and hold again. Here the stall falls while the first
    chunk is being uploaded: the start is refused, the gate is ARMED with the job, and a
    new tap, hold and release engrave it.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): the four writes swept end before the
    start's first command that can emit, in the ezcad dialect the host's oscillator-on just
    before the ExecuteList (a stall there is the test above); each is demanded as before.
    The galvoplotter half is as before."""
    settings = SETTINGS_BY_DIALECT[dialect]
    first, _ = first_execute_of_the_start(settings)
    opens = first_that_can_emit_in_the_start(settings)
    for point in range(max(first, opens - 4), opens):
        rig = StallRig(settings=settings, plan=LONG_PLAN)
        rig.releasing()
        rig.board.stall_s = 0.3
        rig.board.stall_at = ("write", point)
        rig.release()
        rig.run(0.5)

        refused = rig.last("start_refused")
        assert refused is not None, point
        assert refused.detail == link_module.STALLED_BEFORE_START, point
        assert rig.gate_state is GateState.ARMED, point
        assert rig.last("engrave_started") is None, point
        assert chunk_starts(rig.board, rig) == [], point
        assert rig.board.emissions == (), point
        assert_left_safe(rig.board)

        rig.run(1.0)
        rig.tap()
        assert rig.gate_state is GateState.PREVIEW, point
        rig.run(2.5)
        rig.press()
        rig.run_until("hold_started", 0.5)
        rig.answer_journal(True)
        rig.run_until("hold_completed", 2.5)
        rig.release()
        rig.run_until("engrave_started", 0.5)
        rig.run_until("done", 5.0)
        assert rig.last("fault") is None, point
