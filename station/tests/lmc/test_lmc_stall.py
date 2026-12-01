"""SafeLink's stall guard: no chunk, and no loop of the red dot, starts after the station
stalled (interlock D1, the part only the link can close).

Added after the confirmation of 2026-11-16. The laser loop gives the pedal gate its Tick
before it pumps the link, so the gate sees a stall that begins between two turns. It cannot
see one that begins inside a turn, after the Tick and before the next chunk's
``ExecuteList``: one more chunk used to start about 8 ms after the thread woke, with no new
gesture (the confirmation's probe ``c_stall_in_turn.py``, made into these tests).

SafeLink notes its clock at every transfer. Before it sends anything of the next chunk, or
of the next loop of the red dot, it checks that no two of its transfers since the job (or
the preview) began lie more than ``stall_limit_s`` apart, and that the last one is not
older than that. After a stall it starts nothing: it stops by its normal stop path (the
oscillator off first, the harmless list left in memory) and raises ``Stalled``. A chunk the
board is still running when the host wakes is stopped at the next pump.

Every test drives the link as the laser loop does (``poll``, ``drain_samples``, ``pump``,
once a turn) on the simulator's virtual clock. A stall is virtual time that jumps while the
board runs on by itself: right after one of the board's writes or reads (between two
transfers, or while the host waits for a reply), before a turn's poll, or between the poll
and the pump. No test touches USB.
"""

from __future__ import annotations

import dataclasses
import inspect
import itertools
import math
from itertools import pairwise

import pytest
from test_lmc_link import (
    BIG_PLAN,
    DIALECTS,
    FILL,
    IDLE_INPUTS,
    PEDAL,
    PLAN,
    Rig,
    assert_left_safe,
    bad_flags,
    emitting,
    expected_exit,
    make_plan,
    packet_counts,
    plan_lines,
    rows,
    wire,
)

from laserstation.errors import ConfigError, ControllerError, StationError
from laserstation.lmc import link
from laserstation.lmc import opcodes as op
from laserstation.lmc.link import PEDAL_STILL_PRESSED, LinkMode, SafeLink, Stalled, StartRefused
from laserstation.lmc.packets import COMMAND_BYTES, decode_command
from laserstation.lmc.simlmc import SimLmc, SimOptions
from laserstation.model import Activity, PlanPass, PumpResult

STALLS_S = (0.3, 0.6, 3.0, 30.0)
"""The stalls the confirmation asked for: just over the limit, over the gate's own limit,
and long ones."""

ENGRAVING_SENTENCE = "The station stalled while engraving."
PREVIEW_SENTENCE = "The station stalled while showing the red outline."
TURN_S = 0.01

EIGHT_CHUNKS = make_plan((PlanPass("fill", FILL, rows(22)),), digest="ee" * 32)
"""Twenty-two 5 mm lines: eight chunks of one packet each, at 50 ms a chunk."""

LONG_CHUNKS = make_plan((PlanPass("fill", FILL, rows(45, 10.0)),), digest="ff" * 32)
"""Forty-five 10 mm lines: three chunks of up to half a second each."""

JOBS = {
    "five chunks of one packet": (PLAN, 0.05),
    "a chunk of six packets": (BIG_PLAN, 1.0),
}
"""The plans the sweep runs, with their chunk length. Every chunk is shorter than the
shortest stall, so it ends while the host is stalled. In the second plan the six packets of
the second chunk go out over two pumps, so a stall can fall between two of them."""


class StallingBoard(SimLmc):
    """A simulated board whose host stalls once: just after the board's n-th write or read
    (``stall_at``), or when a test calls ``stall()``. Virtual time jumps by ``stall_s``
    while the board runs on by itself. After a write that awaits a reply, that is a host
    stalled while it waits for the reply (a USB call that hangs)."""

    def __init__(self, clock, options=None, faults=None) -> None:
        super().__init__(clock, options, faults)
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


def drive(
    rig: Rig,
    *,
    gaps: tuple[float, ...] = (TURN_S,),
    limit_s: float = 5.0,
    stall: tuple[int, str] | None = None,
    until_finished: bool = True,
) -> PumpResult | Stalled | None:
    """Turns of the laser loop, ``gaps`` apart (used in turn): ``poll``, ``drain_samples``,
    then ``pump`` while the link previews or engraves. Returns the result that says the
    mark job finished, the ``Stalled`` the link raised, or None when ``limit_s`` has passed
    without either (allowed only with ``until_finished=False``). ``stall``: (turn, "before
    the poll" or "before the pump"), where the host stalls. ``rig.turns`` counts the turns.
    A stall during these turns does not count against ``limit_s``."""
    start = rig.clock.now()
    rig.turns = 0
    for index in itertools.count():
        woke = getattr(rig.sim, "resumed_at", None)
        stalled = rig.sim.stall_s if woke is not None and woke > start else 0.0
        if rig.clock.now() >= start + limit_s + stalled:
            assert not until_finished, "the job neither finished nor stopped"
            return None
        rig.turns = index + 1
        if stall == (index, "before the poll"):
            rig.sim.stall()
        rig.link.poll()
        rig.link.drain_samples()
        if stall == (index, "before the pump"):
            rig.sim.stall()
        if rig.link.mode in (LinkMode.PREVIEW, LinkMode.ENGRAVING):
            try:
                result = rig.link.pump()
            except Stalled as stalled:
                return stalled
            if result.finished:
                return result
        rig.clock.sleep(gaps[index % len(gaps)])
    raise AssertionError("unreachable")


def list_starts(sim: SimLmc, packets: set[bytes]) -> list[float]:
    """When the board was told to run a list that holds one of ``packets``: every
    ``ExecuteList`` whose memory's last packet, since the last ``ResetList``, is one."""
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


def mark_packets(rig: Rig) -> set[bytes]:
    return {packet for chunk in rig.mark.chunks for packet in chunk.packets}


def preview_packets(rig: Rig) -> set[bytes]:
    return {packet for chunk in rig.preview.chunks for packet in chunk.packets}


def engraving(name: str, plan, chunk_s: float, stall_s: float = 0.0, **link_options) -> Rig:
    rig = Rig(
        name, plan=plan, board=StallingBoard, max_chunk_s=chunk_s, link_options=link_options
    ).ready()
    rig.sim.stall_s = stall_s
    rig.engrave()
    return rig


def previewing(name: str, stall_s: float = 0.0, **options) -> Rig:
    rig = Rig(name, board=StallingBoard, **options).ready()
    rig.sim.stall_s = stall_s
    rig.link.start_preview()
    return rig


def transfers_from(rig: Rig, writes: int, reads: int) -> list[tuple[str, int]]:
    """Every write and read the board took after the given counts."""
    return [("write", n) for n in range(writes + 1, rig.sim.write_count + 1)] + [
        ("read", n) for n in range(reads + 1, rig.sim.read_count + 1)
    ]


def turn_points(turns: int) -> list[tuple[int, str]]:
    """Before the poll and before the pump of each of ``turns`` turns."""
    return [
        (turn, where) for turn in range(turns) for where in ("before the poll", "before the pump")
    ]


def records_before(sim: SimLmc, time: float) -> int:
    return len([record for record in sim.records if record.time < time])


def oscillator_off_after(sim: SimLmc, time: float) -> float:
    """The first single-command oscillator-off the board received at or after ``time``."""
    return min(c.time for c in sim.mo_log if c.source == "single" and c.time >= time)


def stopped_by_the_stall(rig: Rig, outcome: object, sentence: str) -> None:
    """What every stall that the guard caught leaves: ``Stalled`` with its sentence, the
    link IDLE (not in fault), the board stopped by the exit sequence (the oscillator off
    first) with the harmless list in its memory, and nothing that resumes."""
    assert isinstance(outcome, Stalled), outcome
    assert str(outcome) == sentence
    assert rig.link.mode is LinkMode.IDLE
    tail = expected_exit(rig.settings)
    assert wire(rig.sim)[-len(tail) :] == tail
    assert_left_safe(rig)
    assert bad_flags(rig.sim) == []
    result = rig.link.pump()
    assert (result.activity, result.finished) == (Activity.IDLE, False)
    count = len(rig.sim.emissions)
    rig.leave_alone(1.0, step=0.01)
    assert len(rig.sim.emissions) == count
    assert_left_safe(rig)


# ======================================================================== the setting


def test_the_stall_limit_is_a_quarter_second_unless_the_link_is_told_otherwise():
    assert link.STALL_LIMIT_S == 0.25
    assert (link.STALL_LIMIT_MIN_S, link.STALL_LIMIT_MAX_S) == (0.05, 0.5)
    parameter = inspect.signature(SafeLink).parameters["stall_limit_s"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default == link.STALL_LIMIT_S


@pytest.mark.parametrize(
    "value", [0.049, 0.5001, 0.0, -0.25, 1.0, math.nan, math.inf, True, "0.25", None]
)
def test_a_stall_limit_outside_its_band_is_refused_when_the_link_is_made(value):
    sentence = r"^The stall limit of .* is not a number of seconds from 0\.05 to 0\.5\."
    with pytest.raises(ConfigError, match=sentence):
        Rig(link_options={"stall_limit_s": value})
    with pytest.raises(ConfigError, match=sentence):
        link.check_stall_limit(value)


@pytest.mark.parametrize("value", [0.05, 0.25, 0.5])
def test_a_stall_limit_inside_its_band_is_taken(value):
    assert link.check_stall_limit(value) == value
    rig = engraving("ezcad", PLAN, 0.05, stall_limit_s=value)
    outcome = drive(rig)
    assert isinstance(outcome, PumpResult)
    assert outcome.finished


def test_a_stall_is_neither_a_fault_nor_a_refused_start():
    assert issubclass(Stalled, StationError)
    assert not issubclass(Stalled, ControllerError)
    assert not issubclass(Stalled, StartRefused)


# ================================================================ the whole job, swept


@pytest.mark.parametrize("stall_s", STALLS_S)
@pytest.mark.parametrize("job", list(JOBS))
@pytest.mark.parametrize("name", DIALECTS)
def test_after_a_stall_at_any_point_of_a_job_no_chunk_starts(name, job, stall_s):
    """The confirmation's probe made exhaustive: the host stalls after every single write
    and read of the job's turns, before every turn's poll, and between every poll and pump.
    After it wakes no chunk starts, nothing is uploaded and nothing emits. If a chunk was
    still to start when the stall began, the link stops by its stop path and says the
    station stalled. It finishes the job only when every chunk had started before."""
    plan, chunk_s = JOBS[job]
    dry = engraving(name, plan, chunk_s)
    writes, reads = dry.sim.write_count, dry.sim.read_count
    finished = drive(dry)
    assert isinstance(finished, PumpResult)
    assert finished.finished
    points: list[tuple] = [*transfers_from(dry, writes, reads)]
    points += turn_points(dry.turns)

    for point in points:
        rig = engraving(name, plan, chunk_s, stall_s)
        if isinstance(point[0], str):
            rig.sim.stall_at = point
            outcome = drive(rig)
        else:
            outcome = drive(rig, stall=point)
        began, woke = rig.sim.stalled_at, rig.sim.resumed_at
        assert began is not None, point
        assert woke is not None, point
        starts = list_starts(rig.sim, mark_packets(rig))

        assert [time for time in starts if time > began] == [], point
        assert emitting(rig.sim, records_before(rig.sim, woke)) == [], point
        assert [e for e in rig.sim.emissions if e.start_time >= woke] == [], point
        if len(starts) < len(rig.mark.chunks):
            stopped_by_the_stall(rig, outcome, ENGRAVING_SENTENCE)
        elif isinstance(outcome, Stalled):
            # Added with the owner's ruling 7 of 2026-11-16: the link looks at its clock again
            # as soon as an ExecuteList's reply is in. A stall inside the last chunk's own
            # ExecuteList transfers (after the board took it, before the link looked at its
            # clock again) now stops that chunk at once, where it used to run on to its end;
            # it is the only place a stall may end so.
            last_write = [r for r in rig.sim.records if r.time <= began][-1]
            assert last_write.opcode == op.ExecuteList, point
            assert oscillator_off_after(rig.sim, woke) - woke < 0.002, point
            stopped_by_the_stall(rig, outcome, ENGRAVING_SENTENCE)
        else:
            assert isinstance(outcome, PumpResult), point
            assert outcome.finished, point
            assert set(packet_counts(rig).values()) == {1}, point
            assert_left_safe(rig)
        rig.release()  # a start follows a release since the owner's decision of 2026-11-16
        with pytest.raises(StartRefused):
            rig.link.start_engrave(rig.permit())  # nothing resumes, nothing starts again


@pytest.mark.parametrize(
    "where",
    ["before the poll", "before the pump", ("write", 1), ("read", 1), ("write", 2), ("read", 2)],
)
@pytest.mark.parametrize("name", DIALECTS)
def test_a_chunk_still_running_when_the_host_wakes_is_stopped_at_the_next_pump(name, where):
    """A stall that the board's chunk outlasts: the host stalls 0.3 s, 60 ms into the
    second of three half-second chunks, and wakes with it still marking. The link does not
    let it run to its end and start the third: it stops it at its next pump, the
    oscillator-off first, and no lit mark begins after that."""
    rig = engraving(name, LONG_CHUNKS, 0.5, stall_s=0.3)
    assert len(rig.mark.chunks) == 3
    assert drive(rig, until_finished=False, limit_s=0.55) is None
    _, second = list_starts(rig.sim, mark_packets(rig))
    assert rig.sim.running
    if isinstance(where, str):
        outcome = drive(rig, stall=(0, where))
    else:
        kind, offset = where
        count = rig.sim.write_count if kind == "write" else rig.sim.read_count
        rig.sim.stall_at = (kind, count + offset)
        outcome = drive(rig)

    stopped_by_the_stall(rig, outcome, ENGRAVING_SENTENCE)
    woke = rig.sim.resumed_at
    assert woke is not None
    assert len(list_starts(rig.sim, mark_packets(rig))) == 2  # never the third
    assert woke - second < 0.4  # the second chunk, half a second long, was still running
    lit = [e for e in rig.sim.emissions if e.mo_on]
    assert len(lit) < len(plan_lines(rig.plan))  # it was cut
    off = oscillator_off_after(rig.sim, woke)
    assert off - woke <= TURN_S + 1e-9  # at the next pump
    assert all(e.start_time <= off for e in lit)


# ======================================================================== the red dot


@pytest.mark.parametrize("stall_s", STALLS_S)
@pytest.mark.parametrize("name", DIALECTS)
def test_after_a_stall_at_any_point_of_a_preview_the_red_dot_does_not_come_back(name, stall_s):
    """The same guard before every loop of the red dot: after a stall at any transfer of
    a quarter second of preview, no preview list is started again. The prepared job is kept,
    so a new tap (a new gesture) can show it again."""
    dry = previewing(name)
    assert drive(dry, until_finished=False, limit_s=0.15) is None
    writes, reads, window = dry.sim.write_count, dry.sim.read_count, dry.clock.now()
    assert drive(dry, until_finished=False, limit_s=0.25) is None
    assert len([t for t in list_starts(dry.sim, preview_packets(dry)) if t > window]) >= 2
    points: list[tuple] = [*transfers_from(dry, writes, reads)]
    points += turn_points(dry.turns)

    for point in points:
        rig = previewing(name, stall_s)
        assert drive(rig, until_finished=False, limit_s=0.15) is None
        if isinstance(point[0], str):
            rig.sim.stall_at = point
            outcome = drive(rig, until_finished=False, limit_s=1.0)
        else:
            outcome = drive(rig, until_finished=False, limit_s=1.0, stall=point)

        began = rig.sim.stalled_at
        assert began is not None, point
        starts = list_starts(rig.sim, preview_packets(rig))
        assert [time for time in starts if time > began] == [], point
        stopped_by_the_stall(rig, outcome, PREVIEW_SENTENCE)
        assert emitting(rig.sim) == []
        rig.link.start_preview()  # the job is still prepared: a new tap shows it again
        assert drive(rig, until_finished=False, limit_s=0.3) is None
        assert len(list_starts(rig.sim, preview_packets(rig))) > len(starts)


# ============================================================ and no stall where none is


@pytest.mark.parametrize(
    "gaps", [(0.01,), (0.04,), (0.01, 0.025, 0.04, 0.015)], ids=["10ms", "40ms", "10-40ms"]
)
@pytest.mark.parametrize("transfer_s", [0.0, 0.001, 0.003, 0.006])
@pytest.mark.parametrize("name", DIALECTS)
def test_a_slow_bus_and_slow_turns_never_trip_the_guard_in_an_eight_chunk_job(
    name, transfer_s, gaps
):
    rig = Rig(name, plan=EIGHT_CHUNKS, options=SimOptions(transfer_s=transfer_s)).ready()
    assert len(rig.mark.chunks) == 8
    rig.engrave()

    outcome = drive(rig, gaps=gaps, limit_s=10.0)

    assert isinstance(outcome, PumpResult), outcome
    assert outcome.finished
    assert len(list_starts(rig.sim, mark_packets(rig))) == 8
    assert set(packet_counts(rig).values()) == {1}
    marks = [emission for emission in rig.sim.emissions if emission.kind == "mark"]
    assert len(marks) == len(plan_lines(rig.plan))
    assert all(emission.mo_on for emission in marks)
    assert_left_safe(rig)
    # With room to spare: no two writes came even half the limit apart.
    times = [record.time for record in rig.sim.records]
    assert max(later - earlier for earlier, later in pairwise(times)) < link.STALL_LIMIT_S / 2


@pytest.mark.parametrize("transfer_s", [0.0, 0.006])
@pytest.mark.parametrize("name", DIALECTS)
def test_a_slow_bus_and_slow_turns_never_trip_the_guard_in_a_preview(name, transfer_s):
    rig = previewing(name, options=SimOptions(transfer_s=transfer_s))

    outcome = drive(rig, gaps=(0.01, 0.025, 0.04), until_finished=False, limit_s=3.0)

    assert outcome is None
    assert rig.link.mode is LinkMode.PREVIEW
    assert len(list_starts(rig.sim, preview_packets(rig))) >= 10


@pytest.mark.parametrize(
    ("limit_s", "pause_s", "stalled"),
    [(0.25, 0.2, False), (0.25, 0.3, True), (0.5, 0.45, False), (0.5, 0.55, True)],
)
@pytest.mark.parametrize("name", DIALECTS)
def test_only_a_pause_longer_than_the_limit_is_a_stall(name, limit_s, pause_s, stalled):
    rig = engraving(name, PLAN, 0.05, pause_s, stall_limit_s=limit_s)

    outcome = drive(rig, stall=(3, "before the pump"))

    if stalled:
        stopped_by_the_stall(rig, outcome, ENGRAVING_SENTENCE)
    else:
        assert isinstance(outcome, PumpResult), outcome
        assert outcome.finished
        assert len(list_starts(rig.sim, mark_packets(rig))) == len(rig.mark.chunks)


# ============================================================================ the start
#
# Added for the owner's decision of 2026-11-16 (ruling 7): a stall at any moment from the
# press that began the hold to the first list's ExecuteList refuses the start: nothing fires,
# and the operator is told to tap and hold again. The gate's own tick rule covers the hold;
# the link covers the rest. Until now the link saw a stall that began in the preview or inside
# start_engrave, and forgot it when the job began: a stall of a quarter to four tenths of a
# second inside the start still started the job, and in the ezcad dialect engraved it whole
# (the confirmation's probe p_start.py).

STALLED_BEFORE_START = "The station stalled before the laser started: tap, then hold again."
START_STALLS_S = (0.26, 0.3, 0.33, 0.36, 0.4, 0.45, 1.0, 30.0)


def released_and_previewing(name: str, stall_s: float, turns: int = 5) -> Rig:
    """The red dot has run a few turns; the foot has just lifted after a completed hold."""
    rig = previewing(name, stall_s)
    assert drive(rig, until_finished=False, limit_s=turns * TURN_S) is None
    rig.release()
    return rig


def refused_for_the_stall(rig: Rig, refused: StartRefused) -> None:
    """A start refused for a stall: nothing ran that could emit. When the stall came during
    the upload, the first chunk's packets reached the board's memory; they were never run,
    and the stop wrote the harmless list over them before the refusal."""
    assert str(refused) == STALLED_BEFORE_START
    assert rig.sim.stalled_at is not None
    assert rig.link.mode is LinkMode.IDLE
    assert list_starts(rig.sim, mark_packets(rig)) == []
    singles = [r for r in rig.sim.records if r.kind == "single"]
    assert [r for r in singles if op.classify(r.opcode, r.data).emission_capable] == []
    assert rig.sim.emissions == ()
    assert_left_safe(rig)
    assert bad_flags(rig.sim) == []
    sent = rig.sim.write_count
    rig.leave_alone(1.0, step=0.01)
    assert rig.sim.emissions == ()
    assert rig.sim.write_count == sent  # nothing more was sent


@pytest.mark.parametrize("stall_s", START_STALLS_S)
@pytest.mark.parametrize("where", ["before the poll", "after the poll"])
@pytest.mark.parametrize("name", DIALECTS)
def test_a_stall_while_the_red_dot_ran_is_remembered_and_refuses_the_start(name, where, stall_s):
    """The host stalls between two turns of the preview (the hold, or the release) and the
    gate's permit comes after the wake. The link saw the gap, or sees it now, and refuses
    the start before it asks the gate, with nothing sent that could emit."""
    rig = released_and_previewing(name, stall_s)
    if where == "before the poll":
        rig.sim.stall()
        rig.link.poll()  # the turn after the wake reads the pedal first
        rig.link.drain_samples()
    else:
        rig.link.poll()
        rig.link.drain_samples()
        rig.sim.stall()  # between the pedal reading and the start

    with pytest.raises(StartRefused) as refused:
        rig.link.start_engrave(rig.permit())  # the release came after the wake: fresh

    refused_for_the_stall(rig, refused.value)
    assert rig.gate.calls == []


@pytest.mark.parametrize("name", DIALECTS)
def test_a_stall_that_stopped_the_red_dot_is_remembered_by_an_idle_link(name):
    """The link stopped the red dot for a stall (Stalled) and is IDLE; the gate, which has
    not yet seen the stall, issues a permit for a release just after it. The start is refused
    all the same: the stall is remembered until a new red dot begins."""
    rig = released_and_previewing(name, 0.3)
    rig.sim.stall()
    outcome = drive(rig, until_finished=False, limit_s=0.1)
    assert isinstance(outcome, Stalled)
    assert rig.link.mode is LinkMode.IDLE

    with pytest.raises(StartRefused) as refused:
        rig.link.start_engrave(rig.permit())
    refused_for_the_stall(rig, refused.value)

    # A new tap shows the red dot again, and a new hold and release then start the job.
    rig.link.start_preview()
    assert drive(rig, until_finished=False, limit_s=0.05) is None
    rig.link.start_engrave(rig.permit())
    assert rig.link.mode is LinkMode.ENGRAVING
    assert isinstance(drive(rig), PumpResult)


def start_transfers(name: str) -> tuple[list[tuple[str, int]], int]:
    """Every write and read of a start from the red dot, and the write number of the first
    chunk's ExecuteList, from a run with no stall."""
    dry = released_and_previewing(name, 0.0)
    writes, reads = dry.sim.write_count, dry.sim.read_count
    dry.link.start_engrave(dry.permit())
    (started,) = list_starts(dry.sim, mark_packets(dry))
    execute = next(
        n + 1
        for n, record in enumerate(dry.sim.records)
        if record.opcode == op.ExecuteList and record.time == started and n + 1 > writes
    )
    return transfers_from(dry, writes, reads), execute


def start_point_of_no_return(name: str) -> tuple[int, int]:
    """The write number of a start's first command that can emit, and the number of the
    read that answers it, from a run from the red dot with no stall. Added 2026-11-18 (the
    oscillator, EZCAD2's way): in the ezcad dialect that is the host's oscillator-on, the
    write just before the first chunk's ExecuteList; in galvoplotter it is that ExecuteList,
    as it was in both dialects until then.

    A stall that begins before the board takes this command refuses the start, with nothing
    sent that can emit; one that begins after it cannot be undone from the host and ends in
    ``Stalled``. Every single command of the link but WriteCorLine is answered by one read,
    in order, which is how the read is found."""
    dry = released_and_previewing(name, 0.0)
    writes, reads = dry.sim.write_count, dry.sim.read_count
    dry.link.start_engrave(dry.permit())
    packets = mark_packets(dry)
    loaded = False
    for number, record in enumerate(dry.sim.records[writes:], start=writes + 1):
        if record.kind == "list":
            loaded = record.data in packets
            continue
        reads += record.opcode != op.WriteCorLine
        emits = op.classify(record.opcode, record.data).emission_capable
        if emits or (record.opcode == op.ExecuteList and loaded):
            return number, reads
    raise AssertionError("the start sent nothing that can emit")


@pytest.mark.parametrize("stall_s", START_STALLS_S)
@pytest.mark.parametrize("name", DIALECTS)
def test_a_stall_at_any_transfer_of_the_start_refuses_it_or_stops_the_first_list_at_once(
    name, stall_s
):
    """The confirmation's sweep of start_engrave, from the red dot: the host stalls after
    every write and every read of the start. Before the first chunk's ExecuteList the start
    is refused and nothing runs. A stall inside that ExecuteList's own transfers (after the
    board took it, before the link looked at its clock again) cannot be closed from the host:
    the link looks at its clock again as soon as the reply is in, stops the list at once, the
    oscillator off first, and says the station stalled.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): the line between the two outcomes is
    the start's first command that can emit (``start_point_of_no_return``): in the ezcad
    dialect the host's oscillator-on, just before the ExecuteList. Every stall before the
    board takes it must be refused, with nothing sent that can emit, and every stall after
    it must end in ``Stalled``; that line is now pinned exactly, where only "refused" or
    "stopped" were told apart before. A stall inside the oscillator-on's own transfers runs
    no list at all: no ExecuteList goes out, the oscillator the host opened is closed at
    once, and nothing is marked. The galvoplotter half is as before: its line is the
    ExecuteList."""
    points, execute = start_transfers(name)
    opens, answer = start_point_of_no_return(name)
    assert (opens == execute) is (name == "galvoplotter")
    refused = stopped = 0
    for point in points:
        rig = released_and_previewing(name, stall_s)
        rig.sim.stall_at = point
        outcome: StartRefused | Stalled | None = None
        try:
            rig.link.start_engrave(rig.permit())
        except (StartRefused, Stalled) as caught:
            outcome = caught
        kind, number = point
        before = number < (opens if kind == "write" else answer)
        if isinstance(outcome, StartRefused):
            assert before, point
            refused += 1
            refused_for_the_stall(rig, outcome)
            continue
        if not isinstance(outcome, Stalled):
            raise AssertionError(f"the start went ahead after a stall at {point}")
        assert not before, point
        stopped += 1
        woke = rig.sim.resumed_at
        assert woke is not None, point
        starts = list_starts(rig.sim, mark_packets(rig))
        if point in (("write", opens), ("read", answer)) and opens != execute:
            # The ezcad dialect: inside the host's oscillator-on, before the ExecuteList.
            assert starts == [], point
            assert rig.sim.emissions == (), point
            ons = [change for change in rig.sim.mo_log if change.value == 1]
            assert [change.source for change in ons] == ["single"], point
            assert ons[0].time <= rig.sim.stalled_at, point  # the board took it before
        else:
            assert point == ("write", execute) or kind == "read", point
            assert len(starts) == 1, point
            assert starts[0] <= rig.sim.stalled_at, point  # the board took it before
        assert str(outcome) == ENGRAVING_SENTENCE
        assert rig.link.mode is LinkMode.IDLE
        off = oscillator_off_after(rig.sim, woke)
        assert off - woke < 0.002, point  # at once, not one turn later
        assert all(e.start_time <= off for e in rig.sim.emissions if e.mo_on), point
        assert_left_safe(rig)
    assert refused > 0
    assert stopped > 0


@pytest.mark.parametrize("pause_s", [0.1, 0.2, 0.23])
@pytest.mark.parametrize("name", DIALECTS)
def test_a_pause_under_the_limit_anywhere_in_the_start_is_neither_a_stall_nor_a_fault(
    name, pause_s
):
    """The other side, and the old nuisance fault: a pause of a fifth of a second while the
    start waited for the harmless list ended in "The laser controller stayed busy after it
    was stopped", because the wait was judged against a status read before the pause. The
    link now reads the status once more before it says so. Every such pause still starts the
    job, which runs to its end."""
    points, _ = start_transfers(name)
    for point in points:
        rig = released_and_previewing(name, pause_s)
        rig.sim.stall_at = point
        rig.link.start_engrave(rig.permit())
        assert rig.link.mode is LinkMode.ENGRAVING, point
        outcome = drive(rig)
        assert isinstance(outcome, PumpResult), (point, outcome)
        assert outcome.finished


@pytest.mark.parametrize("name", DIALECTS)
def test_a_stall_inside_a_later_chunks_execute_list_is_stopped_before_the_next_pump(name):
    """After a later chunk's ExecuteList the link looks at its clock again as soon as the
    reply is in: a stall inside that transfer stops the chunk then, not one turn later."""
    dry = engraving(name, LONG_CHUNKS, 0.5)
    writes = dry.sim.write_count
    assert isinstance(drive(dry), PumpResult)
    packets = mark_packets(dry)
    executes = []
    last: object = None
    for n, record in enumerate(dry.sim.records):
        if record.kind == "list":
            last = record.data
        elif record.opcode == op.ResetList:
            last = None
        elif record.opcode == op.ExecuteList and last in packets and n + 1 > writes:
            executes.append(n + 1)  # the write number of a later chunk's ExecuteList
    assert len(executes) == len(dry.mark.chunks) - 1
    for stall_s in (0.26, 0.3, 1.0):
        for number in executes:
            rig = engraving(name, LONG_CHUNKS, 0.5, stall_s)
            rig.sim.stall_at = ("write", number)
            outcome = drive(rig)
            woke = rig.sim.resumed_at
            assert woke is not None
            stopped_by_the_stall(rig, outcome, ENGRAVING_SENTENCE)
            assert oscillator_off_after(rig.sim, woke) - woke < 0.002  # not a turn later


@pytest.mark.parametrize("name", DIALECTS)
def test_a_stall_inside_a_red_dot_execute_list_is_stopped_before_the_next_pump(name):
    dry = previewing(name)
    assert drive(dry, until_finished=False, limit_s=0.1) is None
    records = len(dry.sim.records)
    assert drive(dry, until_finished=False, limit_s=0.1) is None
    number = next(
        n + 1 for n in range(records, len(dry.sim.records))
        if dry.sim.records[n].opcode == op.ExecuteList
    )  # fmt: skip
    rig = previewing(name, 0.3)
    assert drive(rig, until_finished=False, limit_s=0.1) is None
    rig.sim.stall_at = ("write", number)
    outcome = drive(rig, until_finished=False, limit_s=0.5)
    stopped_by_the_stall(rig, outcome, PREVIEW_SENTENCE)
    woke = rig.sim.resumed_at
    assert woke is not None
    stop = next(r.time for r in rig.sim.records if r.time >= woke and r.opcode == op.StopExecute)
    assert stop - woke < 0.002  # the red dot is stopped at once, not one turn later


@pytest.mark.parametrize("name", DIALECTS)
def test_a_start_refused_for_a_stall_after_its_upload_gives_the_job_back(name):
    """Added for the owner's ruling 7 of 2026-11-16: "nothing fires, and the operator is
    told to tap and hold again". A stall that comes while the first chunk is being uploaded
    refuses the start before its ExecuteList; nothing of the job ran, so the link gives the
    prepared job back, and a new red dot, hold and release start it, once.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): the writes taken are those before
    the start's first command that can emit, which in the ezcad dialect is the host's
    oscillator-on just before the ExecuteList; a stall after it is no refused start (the
    sweep above). The same six writes of the upload are tried, and demanded the same."""
    points, execute = start_transfers(name)
    opens, _ = start_point_of_no_return(name)
    assert opens <= execute
    begun = [p for p in points if p[0] == "write" and p[1] < opens]
    assert begun
    for point in begun[-6:]:  # the upload of the first chunk, up to its arming
        rig = released_and_previewing(name, 0.3)
        rig.sim.stall_at = point
        with pytest.raises(StartRefused) as refused:
            rig.link.start_engrave(rig.permit())
        refused_for_the_stall(rig, refused.value)

        rig.link.start_preview()  # the job is still prepared
        assert drive(rig, until_finished=False, limit_s=0.05) is None
        rig.link.start_engrave(rig.permit())
        assert isinstance(drive(rig), PumpResult), point
        assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan), point
        with pytest.raises(StartRefused):
            rig.link.start_engrave(rig.permit())  # and once only


@pytest.mark.parametrize("name", DIALECTS)
def test_the_link_says_whether_the_running_work_met_a_stall_without_any_transfer(name):
    """Added for the owner's ruling 7 of 2026-11-16: ``stalled`` lets the laser loop tell
    the gate of a stall before any pedal reading of the same turn. No I/O; False while no
    red dot or job runs."""
    rig = previewing(name, 0.3)
    assert rig.link.stalled is False
    assert drive(rig, until_finished=False, limit_s=0.05) is None
    assert rig.link.stalled is False
    rig.clock.sleep(0.2)
    assert rig.link.stalled is False  # under the limit
    writes, reads = rig.sim.write_count, rig.sim.read_count
    rig.clock.sleep(0.1)
    assert rig.link.stalled is True  # none for 0.3 s now
    assert (rig.sim.write_count, rig.sim.read_count) == (writes, reads)
    assert isinstance(drive(rig, until_finished=False, limit_s=0.05), Stalled)
    assert rig.link.mode is LinkMode.IDLE
    assert rig.link.stalled is False  # nothing runs


@pytest.mark.parametrize("value", [0.05, 0.1, 0.5])
def test_the_configured_stall_limit_can_be_given_before_the_link_is_opened(value):
    # Added for the owner's ruling 7 of 2026-11-16: the laser loop gives every link the
    # station's configured limit, whoever made the link.
    rig = Rig()
    rig.link.set_stall_limit(value)
    assert rig.link.stall_limit_s == value
    with pytest.raises(ConfigError):
        rig.link.set_stall_limit(0.6)
    assert rig.link.stall_limit_s == value
    rig.link.open()
    with pytest.raises(ControllerError):
        rig.link.set_stall_limit(0.25)  # not once it is open
    assert rig.link.stall_limit_s == value


# ============================================ the start's own gap limit (2026-11-17)
#
# Added for the verifiers' defects of 2026-11-17 (start attack D1, D3, D4). The link refused a
# start only for a gap above stall_limit_s (0.25 s), while the pedal monitor calls any silence
# over max_sample_gap_s (0.1 s) LOST, and since ruling 9 that ends every job. So a stall of 0.10
# to 0.25 s between the release and the first ExecuteList started the job, the gate then cut it
# off after a mark or two, and the blank was lost: the outcome ruling 7 set out to close. The
# laser loop now gives the link the pedal's max_sample_gap_s as the start's own gap limit
# (``start_gap_limit_s``; never above the stall limit). From the release (the permit's
# issued_at) to the first chunk's ExecuteList, a gap above it between two transfers, or between
# two readings of the inputs, refuses the start (STALLED_BEFORE_START) and gives the job back.

PEDAL_GAP_S = 0.1
"""The pedal monitor's default max_sample_gap_s, which the laser loop gives the link."""


def test_the_start_gap_limit_is_the_stall_limit_unless_the_link_is_told_otherwise():
    rig = Rig()
    assert rig.link.start_gap_limit_s == link.STALL_LIMIT_S
    parameter = inspect.signature(SafeLink).parameters["start_gap_limit_s"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None
    narrow = Rig(link_options={"start_gap_limit_s": PEDAL_GAP_S})
    assert narrow.link.start_gap_limit_s == PEDAL_GAP_S
    # Never above the stall limit: the start is at least as strict as the run.
    wide = Rig(link_options={"start_gap_limit_s": 0.4})
    assert wide.link.start_gap_limit_s == link.STALL_LIMIT_S


@pytest.mark.parametrize("value", [0.0, -0.1, 0.5001, math.nan, math.inf, True, "0.1"])
def test_a_start_gap_limit_that_is_not_a_time_is_refused(value):
    with pytest.raises(ConfigError, match=r"^The start gap limit of .* is not"):
        Rig(link_options={"start_gap_limit_s": value})
    rig = Rig()
    with pytest.raises(ConfigError):
        rig.link.set_start_gap_limit(value)


def test_the_start_gap_limit_can_be_given_before_the_link_is_opened_only():
    rig = Rig()
    rig.link.set_start_gap_limit(PEDAL_GAP_S)
    assert rig.link.start_gap_limit_s == PEDAL_GAP_S
    rig.link.open()
    with pytest.raises(ControllerError):
        rig.link.set_start_gap_limit(0.2)
    assert rig.link.start_gap_limit_s == PEDAL_GAP_S


def released_with_the_pedal_gap(name: str, stall_s: float, turns: int = 5) -> Rig:
    """``released_and_previewing``, on a link given the pedal's gap limit for its start."""
    rig = Rig(name, board=StallingBoard, link_options={"start_gap_limit_s": PEDAL_GAP_S})
    rig.ready()
    rig.sim.stall_s = stall_s
    rig.link.start_preview()
    assert drive(rig, until_finished=False, limit_s=turns * TURN_S) is None
    rig.release()
    return rig


def given_back(rig: Rig) -> None:
    """The refused job is still prepared: a new red dot, hold and release start it, once."""
    rig.link.start_preview()
    assert drive(rig, until_finished=False, limit_s=0.05) is None
    rig.release()
    rig.link.start_engrave(rig.permit())
    assert isinstance(drive(rig), PumpResult)
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)


@pytest.mark.parametrize("stall_s", [0.11, 0.15, 0.2, 0.24])
@pytest.mark.parametrize("name", DIALECTS)
def test_with_the_pedal_gap_a_pause_anywhere_before_the_first_list_refuses_the_start(name, stall_s):
    """Start attack D1 of 2026-11-17: a pause of 0.1 to 0.25 s at any write or read of the
    start before the first chunk's ExecuteList refuses it, and nothing runs; the job is given
    back. A pause after the board took that ExecuteList cannot be prevented from the host; the
    link then stops that list at once, as a stall, and does not let it run on until the pedal
    reading is called lost.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): as in the sweep of the start, the
    line is the start's first command that can emit, in the ezcad dialect the host's
    oscillator-on just before the ExecuteList. Every pause before the board takes it is a
    refusal with the job given back, every pause after it is ``Stalled``, and a pause inside
    the oscillator-on's own transfers runs no list and closes the oscillator at once."""
    points, execute = start_transfers(name)
    opens, answer = start_point_of_no_return(name)
    refused = stopped = 0
    for point in points:
        rig = released_with_the_pedal_gap(name, stall_s)
        rig.sim.stall_at = point
        outcome: StartRefused | Stalled | None = None
        try:
            rig.link.start_engrave(rig.permit())
        except (StartRefused, Stalled) as caught:
            outcome = caught
        kind, number = point
        before = number < (opens if kind == "write" else answer)
        if isinstance(outcome, StartRefused):
            assert before, point
            refused += 1
            refused_for_the_stall(rig, outcome)
            given_back(rig)
            continue
        assert not before, point
        stalled_at, woke = rig.sim.stalled_at, rig.sim.resumed_at
        assert stalled_at is not None, point
        assert woke is not None, point
        starts = list_starts(rig.sim, mark_packets(rig))
        if point in (("write", opens), ("read", answer)) and opens != execute:
            # The ezcad dialect: inside the host's oscillator-on, before the ExecuteList.
            assert starts == [], point
            assert rig.sim.emissions == (), point
        else:
            assert len(starts) == 1, point
            assert starts[0] <= stalled_at, point  # the board had taken the list already
            assert point == ("write", execute) or kind == "read", point
        assert isinstance(outcome, Stalled), point
        stopped += 1
        assert str(outcome) == ENGRAVING_SENTENCE, point
        assert rig.link.mode is LinkMode.IDLE, point
        assert oscillator_off_after(rig.sim, woke) - woke < 0.002, point  # at once
        assert_left_safe(rig)
    assert refused >= len([p for p in points if p[0] == "write" and p[1] < opens])
    assert stopped > 0


@pytest.mark.parametrize("name", DIALECTS)
def test_with_the_pedal_gap_a_pause_after_the_release_and_before_the_start_refuses_it(name):
    """Start attack D1: the pause falls after the release (the permit's time) and before the
    start is called, between two turns of the red dot. The link saw it in its transfers and
    refuses. A pause that ended before the release does not count."""
    rig = released_with_the_pedal_gap(name, 0.15)
    permit = rig.permit()  # the release, before the pause
    rig.sim.stall()
    rig.link.poll()
    rig.link.drain_samples()
    with pytest.raises(StartRefused) as refused:
        rig.link.start_engrave(permit)
    refused_for_the_stall(rig, refused.value)

    rig = released_with_the_pedal_gap(name, 0.15)
    rig.sim.stall()
    rig.link.poll()
    rig.link.drain_samples()
    rig.clock.sleep(0.005)
    rig.link.poll()
    rig.link.start_engrave(rig.permit())  # the release came after the pause
    assert rig.link.mode is LinkMode.ENGRAVING
    assert isinstance(drive(rig), PumpResult)


@pytest.mark.parametrize("name", DIALECTS)
def test_with_the_pedal_gap_readings_too_far_apart_in_the_start_refuse_it(name):
    """Start attack D1: no single transfer of the start waits too long, but transfers of 30 ms
    leave more than the pedal's gap between two readings of the inputs (the upload reads
    none). The pedal monitor would call that LOST and end the job once started; the link
    refuses the start instead."""
    rig = released_with_the_pedal_gap(name, 0.0)
    rig.sim._options = dataclasses.replace(rig.sim._options, transfer_s=0.03)
    with pytest.raises(StartRefused) as refused:
        rig.link.start_engrave(rig.permit())
    assert str(refused.value) == STALLED_BEFORE_START
    assert list_starts(rig.sim, mark_packets(rig)) == []
    assert rig.sim.emissions == ()
    assert_left_safe(rig)


@pytest.mark.parametrize("pause_s", [0.03, 0.05, 0.08])
@pytest.mark.parametrize("name", DIALECTS)
def test_with_the_pedal_gap_a_short_pause_anywhere_in_the_start_still_starts_the_job(name, pause_s):
    """The other side: a pause under the pedal's gap anywhere in the start is no stall."""
    points, _ = start_transfers(name)
    for point in points:
        rig = released_with_the_pedal_gap(name, pause_s)
        rig.sim.stall_at = point
        rig.link.start_engrave(rig.permit())
        assert rig.link.mode is LinkMode.ENGRAVING, point
        outcome = drive(rig)
        assert isinstance(outcome, PumpResult), (point, outcome)


def start_times(name: str) -> tuple[float, float]:
    """When a start from the red dot begins (its first transfer) and when the first chunk's
    ExecuteList goes out, from a run with no stall."""
    dry = released_and_previewing(name, 0.0)
    begun = dry.clock.now()
    dry.link.start_engrave(dry.permit())
    (started,) = list_starts(dry.sim, mark_packets(dry))
    return begun, started


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("transfer_s", [0.0, 0.0005, 0.001])
def test_a_press_inside_the_start_refuses_it_before_the_first_list(name, transfer_s):
    """Start attack D3 of 2026-11-17: the link read the pedal once, 50 to 70 ms before the
    first ExecuteList. A press in that gap started the job, which the next turn then stopped,
    and the blank was scrapped. The link now reads the inputs once more as the last thing
    before that ExecuteList: a pedal down refuses the start, and the job is given back."""
    dry = Rig(name, options=SimOptions(transfer_s=transfer_s)).ready()
    dry.link.start_preview()
    assert drive(dry, until_finished=False, limit_s=5 * TURN_S) is None
    dry.release()
    begun = dry.clock.now()
    dry.link.start_engrave(dry.permit())
    (started,) = list_starts(dry.sim, mark_packets(dry))
    span = started - begun
    for fraction in (0.05, 0.25, 0.5, 0.75, 0.95):
        rig = Rig(name, options=SimOptions(transfer_s=transfer_s)).ready()
        rig.link.start_preview()
        assert drive(rig, until_finished=False, limit_s=5 * TURN_S) is None
        rig.release()
        rig.sim.script_input(PEDAL, [(rig.clock.now() + fraction * span, 0)])
        with pytest.raises(StartRefused) as refused:
            rig.link.start_engrave(rig.permit())
        assert str(refused.value) == PEDAL_STILL_PRESSED, fraction
        assert list_starts(rig.sim, mark_packets(rig)) == [], fraction
        assert rig.sim.emissions == ()
        assert_left_safe(rig)
        given_back(rig)


@pytest.mark.parametrize("name", DIALECTS)
def test_another_input_moving_inside_the_start_refuses_it_before_the_first_list(name):
    """Start attack D3 (probe_moved_bit.py): input bit 4, in the pedal check mask, leaving its
    rest value inside the start started the job, which then stopped as a pedal that could not
    be read. The last reading before the first ExecuteList now refuses it with its own
    sentence."""
    begun, started = start_times(name)
    rest4 = (IDLE_INPUTS >> 4) & 1
    rig = Rig(name).ready()
    rig.link.start_preview()
    assert drive(rig, until_finished=False, limit_s=5 * TURN_S) is None
    rig.release()
    rig.sim.script_input(4, [(rig.clock.now() + 0.9 * (started - begun), 1 - rest4)])
    with pytest.raises(StartRefused, match="Input bit 4 is not at its resting value"):
        rig.link.start_engrave(rig.permit())
    assert list_starts(rig.sim, mark_packets(rig)) == []
    assert rig.sim.emissions == ()


def pause_just_before(rig: Rig, pause_s: float, wanted) -> list[float]:
    """Make the link's own ``_write`` pause for ``pause_s`` just before the bytes of the first
    single command of the start that ``wanted(opcode, params)`` picks go out, in ENGRAVING.
    Returns the list the pause's time is put in."""
    original = rig.link._write
    paused: list[float] = []

    def write(data: bytes) -> None:
        if not paused and len(data) == COMMAND_BYTES and rig.link._starting:
            opcode, params = decode_command(data)
            if wanted(opcode, params) and rig.link.mode is LinkMode.ENGRAVING:
                paused.append(rig.clock.now())
                rig.clock.sleep(pause_s)
        original(data)

    rig.link._write = write
    return paused


def released_with_the_red_dot(name: str) -> Rig:
    rig = Rig(name, link_options={"start_gap_limit_s": PEDAL_GAP_S}).ready()
    rig.link.start_preview()
    assert drive(rig, until_finished=False, limit_s=5 * TURN_S) is None
    rig.release()
    return rig


def first_that_can_emit(name: str):
    """The start's first command that can emit, as ``pause_just_before`` wants it: the host's
    oscillator-on in the ezcad dialect, the ExecuteList in galvoplotter."""
    if name == "ezcad":
        return lambda opcode, params: (opcode, *params) == (op.Fiber_SetMo, 1, 0, 0, 0, 0)
    return lambda opcode, params: opcode == op.ExecuteList


@pytest.mark.parametrize("pause_s", [0.15, 0.3, 1.0, 10.0])
@pytest.mark.parametrize("name", DIALECTS)
def test_a_stall_just_before_the_first_execute_lists_bytes_refuses_the_start(name, pause_s):
    """Start attack D4 of 2026-11-17 (probe_exec_gap.py): the host stalls after the start's
    last stall check and before the first ExecuteList's bytes go out. The list was still sent,
    the oscillator opened, and the job ended 'interrupted' with the blank to be looked at. The
    link now looks at its clock as the bytes are about to go: the start is refused, nothing is
    sent, and the job is given back.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): the stall falls just before the bytes
    of the start's first command that can emit. In the ezcad dialect that is the host's
    oscillator-on, the write before the ExecuteList, and the last look moved there with it;
    the demands are the same: refused, no list run, the oscillator never opened, nothing
    marked, the job given back. (A stall between that oscillator-on and the ExecuteList is the
    next test.) The galvoplotter half is as it was."""
    rig = released_with_the_red_dot(name)
    paused = pause_just_before(rig, pause_s, first_that_can_emit(name))
    with pytest.raises(StartRefused) as refused:
        rig.link.start_engrave(rig.permit())
    assert paused
    assert str(refused.value) == STALLED_BEFORE_START
    assert list_starts(rig.sim, mark_packets(rig)) == []
    assert [c for c in rig.sim.mo_log if c.value != 0] == []
    assert rig.sim.emissions == ()
    assert_left_safe(rig)
    del rig.link._write
    given_back(rig)


@pytest.mark.parametrize("pause_s", [0.15, 0.3, 1.0, 10.0])
def test_a_stall_between_the_oscillator_on_and_the_first_execute_list_runs_no_list(pause_s):
    """Added 2026-11-18 (the oscillator, EZCAD2's way): in the ezcad dialect the host's
    oscillator-on is the write just before the first ExecuteList. The host stalls after it,
    as the ExecuteList's bytes are about to go. Something that can emit has gone out, so the
    start is no longer refused; but no list is run: the link looks at its clock as the bytes
    are about to go, sends no ExecuteList, closes the oscillator as the stop's very first
    transfer, and says the station stalled. Nothing is marked, and the job is not given back:
    the gate ends it as interrupted (``Stalled``)."""
    rig = released_with_the_red_dot("ezcad")
    paused = pause_just_before(rig, pause_s, lambda opcode, params: opcode == op.ExecuteList)
    sent = len(rig.sim.records)
    with pytest.raises(Stalled) as stalled:
        rig.link.start_engrave(rig.permit())
    assert paused
    assert str(stalled.value) == ENGRAVING_SENTENCE
    assert rig.link.mode is LinkMode.IDLE
    assert list_starts(rig.sim, mark_packets(rig)) == []
    assert rig.sim.emissions == ()
    singles = [(r.opcode, *r.data) for r in rig.sim.records[sent:] if r.kind == "single"]
    on = singles.index((op.Fiber_SetMo, 1, 0, 0, 0, 0))
    # The stop's first transfer, straight after the on: the oscillator-off, then StopExecute.
    assert singles[on + 1 : on + 3] == [
        (op.Fiber_SetMo, 0, 0, 0, 0, 0),
        (op.StopExecute,) + (0,) * 5,
    ]
    ons = [change for change in rig.sim.mo_log if change.value == 1]
    assert [change.source for change in ons] == ["single"]
    assert rig.sim.mo_log[-1].value == 0
    assert_left_safe(rig)
    del rig.link._write
    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())  # spent: nothing starts again


OSCILLATOR_ON = (op.Fiber_SetMo, 1, 0, 0, 0, 0)


def host_ons(sim: SimLmc) -> list[float]:
    """When the board received the host's oscillator-on."""
    return [
        record.time
        for record in sim.records
        if record.kind == "single" and (record.opcode, *record.data) == OSCILLATOR_ON
    ]


@pytest.mark.parametrize("pause_s", [0.3, 1.0, 10.0])
def test_a_stall_just_before_a_later_chunks_oscillator_on_sends_no_oscillator_on(pause_s):
    """Added after review (2026-11-18), finding 2: the stall guard's last look, as the bytes
    of an oscillator-on are about to go, covers every chunk's, not the first chunk's alone.
    The host stalls inside pump(), after every check before a later chunk, just as that
    chunk's oscillator-on is about to go: it does not go, no list is run, nothing more is
    marked, the stop leaves the board safe, and pump() raises Stalled."""
    rig = engraving("ezcad", LONG_CHUNKS, 0.5)
    first = host_ons(rig.sim)
    assert len(first) == 1  # the first chunk's, inside start_engrave
    assert len(rig.mark.chunks) >= 2
    original = rig.link._write
    paused: list[float] = []

    def write(data: bytes) -> None:
        if not paused and len(data) == COMMAND_BYTES and rig.link.mode is LinkMode.ENGRAVING:
            opcode, params = decode_command(data)
            if (opcode, *params) == OSCILLATOR_ON:
                paused.append(rig.clock.now())
                rig.clock.sleep(pause_s)
        original(data)

    rig.link._write = write
    outcome = drive(rig)
    assert paused
    stopped_by_the_stall(rig, outcome, ENGRAVING_SENTENCE)
    assert host_ons(rig.sim) == first  # the later chunk's oscillator-on never went out
    assert len(list_starts(rig.sim, mark_packets(rig))) == 1
    assert all(e.end_time <= paused[0] for e in rig.sim.emissions)
    del rig.link._write
