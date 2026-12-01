"""Attacks on the byte verifier, ``laserstation.lmc.verify``, by someone who did not write it.

Each test hands ``verify_mark`` or ``verify_preview`` a job built to do something the plan,
the field window or the limits forbid: mark elsewhere, harder, longer or more often than
planned, leave the oscillator on, hide a command where nobody looks, or hide time. Most
jobs start from what the compiler makes for a small plan and change a few records; some are
written record by record.

Whenever the verifier accepts a job, the job is also sent to the simulated controller
(``SimLmc``) the way SafeLink sends a mark job, chunk by chunk, and what the simulator
marked is compared with the plan: every line, in order, with the power, the Q-switch period
and the mark speed in force, and the oscillator on. In the galvoplotter dialect the
oscillator must be off when each chunk's list has ended. In the ezcad dialect (since
2026-11-18, owner decision: the oscillator, EZCAD2's way) the host opens it just before
each chunk runs and closes it once the chunk has ended, the list never switches it, and no
mark begins sooner than the open-oscillator wait after the host's oscillator-on. An
accepted job that marks anything else is a defect in the verifier or in the simulator.

Tests that failed here were defects, left failing on purpose for whoever fixed them. Each
says what the defect was at its top; where the fix or the designer's rulings of 2026-11-16
changed what a test must expect, the test says so too. Nothing here touches USB.

The field is 128 mm across, so one millimetre is exactly 512 galvo units: x mm is word
32768 + 512 x, and the window of 45 mm each way is words 9728 to 55808.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from itertools import pairwise

import pytest
from hypothesis import HealthCheck, assume, event, given, settings
from hypothesis import strategies as st

from laserstation.errors import PlanError
from laserstation.lmc import compiler, dialect, packets, verify
from laserstation.lmc import opcodes as op
from laserstation.lmc.link import SafeLink
from laserstation.lmc.simlmc import (
    DISTANCE_WORD,
    EXECUTE_BEFORE_INIT,
    FORBIDDEN_OPCODE,
    MARK_WITH_MO_OFF,
    MO_ON_AT_IDLE,
    NO_SPEED,
    OVERFLOW,
    WRITE_NOT_READY,
    SimClock,
    SimLmc,
    SimOptions,
)
from laserstation.model import (
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    LaserParams,
    MarkLimits,
    MarkPath,
    PlanPass,
)

DIALECTS = ("ezcad", "galvoplotter")
FIELD = FieldCalibration(field_size_mm=128.0, swap_xy=False)
LIMITS = MarkLimits()
CENTRE = 0x8000
LOW, HIGH = 9728, 55808  # the window's edges in either position word
LIGHT = 0x0100  # the default red pointer bit, 8
EPS = 1e-9

FILL = LaserParams(power_pct=40.0, speed_mm_s=1000.0, frequency_khz=40.0)
LINE = LaserParams(power_pct=60.0, speed_mm_s=500.0, frequency_khz=50.0)
THIRD = LaserParams(power_pct=25.0, speed_mm_s=2000.0, frequency_khz=33.0)

BAD_FLAGS = (
    MARK_WITH_MO_OFF,
    MO_ON_AT_IDLE,
    FORBIDDEN_OPCODE,
    NO_SPEED,
    OVERFLOW,
    WRITE_NOT_READY,
    EXECUTE_BEFORE_INIT,
)
"""Simulator flags no accepted job may raise. ``DISTANCE_WORD`` has its own test below."""


def words(x_mm: float, y_mm: float) -> tuple[int, int]:
    """A FIELD point's two position words in the standard field."""
    return (CENTRE + round(x_mm * 512), CENTRE + round(y_mm * 512))


# --------------------------------------------------------------------------- plans


def path(*points: tuple[float, float]) -> MarkPath:
    return MarkPath(tuple(points))


def plan_of(
    *passes: PlanPass,
    preview=((-10.0, -10.0), (10.0, -10.0), (10.0, 5.0), (-10.0, 5.0)),
    digest: str = "plan-1",
) -> CompiledPlan:
    return CompiledPlan(
        job_id="job-1",
        attempt=1,
        material="gold",
        passes=tuple(passes),
        preview=tuple(preview),
        bounds_mm=(-10.0, -10.0, 10.0, 5.0),
        mark_length_mm=0.0,
        jump_length_mm=0.0,
        est_seconds=0.0,
        digest=digest,
    )


# Two fill lines at 40 %, then an L of two lines at 60 %: a job of two chunks.
PLAN = plan_of(
    PlanPass(
        "fill", FILL, (path((-10.0, -10.0), (10.0, -10.0)), path((10.0, -9.0), (-10.0, -9.0)))
    ),
    PlanPass("outline", LINE, (path((-5.0, -5.0), (5.0, -5.0), (5.0, 5.0)),)),
)

# One pass of two lines that join: with chunks of at most 30 ms, each line is a chunk.
JOINED = plan_of(
    PlanPass("joined", FILL, (path((-10.0, 0.0), (0.0, 0.0)), path((0.0, 0.0), (10.0, 0.0))))
)


def settings_for(name: str, **changes) -> ControllerSettings:
    return ControllerSettings(dialect=name, **changes)


# --------------------------------------------------------------------- building jobs


def commands_of(chunk) -> list[tuple[int, ...]]:
    """A chunk's commands as six-word tuples, up to its end marker."""
    commands = []
    for packet in chunk.packets:
        for opcode, params in packets.iter_packet(packet):
            if opcode == op.listEndOfList:
                return commands
            commands.append((opcode, *params))
    return commands


def digest_of(kind: str, name: str, chunks) -> str:
    """The contract's digest: SHA-256 over the kind, the dialect and every packet, in order."""
    sha = hashlib.sha256()
    sha.update(kind.encode())
    sha.update(name.encode())
    for chunk in chunks:
        for packet in chunk.packets:
            sha.update(packet)
    return sha.hexdigest()


def job_from_packets(kind: str, name: str, chunk_packets, plan_digest: str) -> compiler.CompiledJob:
    chunks = tuple(compiler.Chunk(tuple(group), 0.0, 0) for group in chunk_packets)
    return compiler.CompiledJob(
        kind=kind,
        dialect=name,
        chunks=chunks,
        digest=digest_of(kind, name, chunks),
        plan_digest=plan_digest,
        commands=0,
        marks=0,
        est_seconds=0.0,
    )


def job_of(kind: str, name: str, chunk_commands, plan_digest: str = PLAN.digest):
    """A job whose chunks hold these commands, with the digest of its bytes."""
    return job_from_packets(
        kind, name, [packets.build_packets(commands) for commands in chunk_commands], plan_digest
    )


def with_record(job, chunk: int, packet: int, slot: int, record) -> compiler.CompiledJob:
    """The job with one 12-byte record overwritten, anything at all, and its digest renewed."""
    raw = packets.encode_command(*record)
    groups = [list(each.packets) for each in job.chunks]
    old = groups[chunk][packet]
    groups[chunk][packet] = old[: slot * 12] + raw + old[(slot + 1) * 12 :]
    return job_from_packets(job.kind, job.dialect, groups, job.plan_digest)


def compiled(name: str, plan: CompiledPlan = PLAN, **changes):
    """The compiler's mark job for a plan, its chunks as command lists, and the settings."""
    station = settings_for(name, **changes)
    job = compiler.compile_mark(plan, FIELD, station)
    return job, [commands_of(chunk) for chunk in job.chunks], station


def find(commands, opcode: int, nth: int = 0) -> int:
    return [index for index, command in enumerate(commands) if command[0] == opcode][nth]


def check(name: str, chunk_commands, *, plan=PLAN, station=None, limits=LIMITS):
    station = station or settings_for(name)
    job = job_of("mark", name, chunk_commands, plan.digest)
    return job, verify.verify_mark(job, plan, FIELD, station, limits)


def refused():
    return pytest.raises(PlanError)


# ------------------------------------------------------------ the simulated controller


@dataclass
class SimRun:
    sim: SimLmc
    durations: list[float]
    """How long each chunk's list ran, as the simulator timed it."""
    dark_after: list[bool]
    """For each chunk: the oscillator was off when its list had ended, before anything else
    was sent."""
    job_from: int = 0
    """How many oscillator changes the simulator had logged when the job's first chunk
    began, so that ``sim.mo_log[job_from:]`` are the job's own. (Added 2026-11-18.)"""
    cut_short: bool = False
    """Of a preview: one of its lists ran for 5 s and was stopped. (Added 2026-11-19.)"""


def run_on_sim(job, station: ControllerSettings, *, park_at=None) -> SimRun:
    """Send a job to a simulated controller as SafeLink does, and let it run.

    Safe state, identify, init and the harmless list first, as ``open()`` does. With
    ``park_at``, a jump-only list then leaves the mirrors there, as a red-dot preview
    stopped part-way round would; and, as SafeLink does after any list that did not run to
    its own end, the harmless list brings the beam home again before the job (the
    designer's ruling 5 of 2026-11-16: no list relies on an assumed beam position).

    A mark job, chunk by chunk: ResetList, its packets each committed, in the galvoplotter
    dialect output bit 0 after the upload (as SafeLink arms it), in the ezcad dialect
    Fiber_SetMo(1) as the very last write before ExecuteList, ExecuteList, and wait until
    the list has ended by itself; then Fiber_SetMo(0), the dialect's ``chunk_after``.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in the ezcad dialect the host opens
    the oscillator for each chunk and closes it once the chunk has ended, as SafeLink does
    since owner decision of that day; the lists hold no oscillator command. In the
    galvoplotter dialect no single command opens it: until ruling 1 of 2026-11-16 this
    harness sent Fiber_SetMo(1) there, as the contract's table had it; every chunk now
    opens it from inside its own list. Nothing but a mark chunk is ever given the host's
    oscillator-on. A preview: the dialect's commands before it, then its lists as SafeLink
    runs them (since 2026-11-19): the first list once and then the loop list, if it has one,
    twice, each only after the list before ran to its own end, each for at most 5 s. A list
    that had to be stopped ends the preview, as it does in SafeLink.
    """
    clock = SimClock()
    sim = SimLmc(clock, SimOptions(speed_tick_ms=station.speed_tick_ms))
    sim.open()

    def single(*command: int) -> None:
        sim.write(packets.encode_command(*command))
        if command[0] != op.WriteCorLine:
            sim.read()

    cut_short: list[bool] = []  # a list that had to be stopped

    def run_list(
        chunk_packets, *, arm: bool, open_mo: bool = False, at_most_s: float = 120.0
    ) -> float:
        single(op.ResetList)
        for packet in chunk_packets:
            sim.write(packet)
            single(op.SetEndOfList, 0)
            clock.sleep(0.001)  # READY is clear for 0.5 ms after each commit
        if arm:
            single(op.WritePort, 0x0001)
        if open_mo:
            single(op.Fiber_SetMo, 1)  # the oscillator rule: the last write before ExecuteList
        single(op.ExecuteList)
        started = clock.now()
        while sim.running and clock.now() - started < at_most_s:
            clock.sleep(0.002)
        assert at_most_s < 120.0 or not sim.running, "the list never ended"
        if sim.running:
            single(op.StopExecute)
            cut_short.append(True)
        return sim.last_list_s

    def go_home() -> None:
        run_list((dialect.harmless_packet(station, FIELD),), arm=False)
        assert sim.position == (CENTRE, CENTRE)

    for command in (
        *dialect.safe_state(station),
        *dialect.identify(station),
        *dialect.init(station, None),
    ):
        single(*command)
    clock.sleep(dialect.INIT_SETTLE_S)
    go_home()
    if park_at is not None:
        speed = dialect.speed_count(
            station.preview_speed_mm_s, dialect.units_per_mm(FIELD), dialect.speed_tick_ms(station)
        )
        parking = [
            (op.listReadyMark,),
            (op.listJumpSpeed, speed),
            (op.listJumpDelay, 0),
            dialect.jump(park_at, (CENTRE, CENTRE)),
        ]
        run_list(packets.build_packets(parking), arm=False)
        assert sim.position == park_at
        go_home()
    if job.kind == "preview":
        for command in dialect.preview_before(station):
            single(*command)
        lists = [chunk.packets for chunk in job.chunks]
        durations = []
        for chunk_packets in [*lists, *lists[1:]]:
            durations.append(run_list(chunk_packets, arm=False, at_most_s=5.0))
            if cut_short:
                break
        return SimRun(sim, durations, [not sim.mo_on], cut_short=bool(cut_short))
    for command in dialect.before_first_chunk(station):
        single(*command)
    durations, dark_after = [], []
    arm = station.dialect == "galvoplotter"
    host_opens = station.dialect == "ezcad"  # SafeLink's own table, link._CHUNK_OPEN
    job_from = len(sim.mo_log)
    for chunk in job.chunks:
        durations.append(run_list(chunk.packets, arm=arm, open_mo=host_opens))
        dark_after.append(not sim.mo_on)
        for command in dialect.chunk_after(station):
            single(*command)
    return SimRun(sim, durations, dark_after, job_from)


def planned(plan: CompiledPlan, station: ControllerSettings, field=FIELD):
    """Every line the plan marks: start and end words, and the pass's three laser words.
    Worked out with the dialect module's conversions, not the verifier's."""
    units = dialect.units_per_mm(field)
    tick = dialect.speed_tick_ms(station)
    lines = []
    for plan_pass in plan.passes:
        laser = plan_pass.params
        settings_words = (
            dialect.power_word(laser.power_pct),
            dialect.qswitch_period(laser.frequency_khz),
            dialect.speed_count(laser.speed_mm_s, units, tick),
        )
        for each in plan_pass.paths:
            points = [dialect.to_galvo(point, field) for point in each.points]
            # A line whose two ends land on one wire position is not marked.
            lines += [
                (start, end, settings_words) for start, end in pairwise(points) if start != end
            ]
    return lines


def marked(sim: SimLmc):
    """Every line the simulator marked, in the same form as ``planned``."""
    return [
        (emission.start, emission.end, (emission.power, emission.q_switch_period, emission.speed))
        for emission in sim.emissions
    ]


def assert_runs_as_planned(job, station, plan=PLAN, *, park_at=None) -> SimRun:
    """Run an accepted job on the simulator and hold it to the plan."""
    run = run_on_sim(job, station, park_at=park_at)
    assert marked(run.sim) == planned(plan, station)
    assert all(emission.mo_on and emission.kind == "mark" for emission in run.sim.emissions)
    assert [flag for flag in run.sim.flags if flag.kind in BAD_FLAGS] == []
    assert run.sim.underruns == ()
    if station.dialect == "galvoplotter":
        assert run.dark_after == [True] * len(job.chunks)
    else:
        assert_the_host_switched_the_oscillator(run, station, len(job.chunks))
    assert max(run.durations) <= verify.CHUNK_TIME_MARGIN * station.max_chunk_s + EPS
    return run


def assert_the_host_switched_the_oscillator(
    run: SimRun, station: ControllerSettings, chunks: int
) -> None:
    """The oscillator of an accepted ezcad job on the simulator. Added 2026-11-18 (the
    oscillator, EZCAD2's way), in place of "off when each chunk's list has ended", which
    still holds in galvoplotter.

    The host opens the oscillator for each chunk and closes it once the chunk has ended,
    and the list never switches it. So the job's oscillator changes are exactly one
    oscillator-on and one oscillator-off of the host's for each chunk, in that order, and
    none from a list; the oscillator was still on when each list ended (the host's
    oscillator-on still in force, which the simulator does not flag as MO_ON_AT_IDLE); and
    no mark began sooner than the open-oscillator wait after the host's oscillator-on before
    it. MARK_WITH_MO_OFF and MO_ON_AT_IDLE are held to none with the other BAD_FLAGS.
    """
    changes = run.sim.mo_log[run.job_from :]
    host = [(1, "single"), (0, "single")] * chunks
    assert [(change.value, change.source) for change in changes] == host
    assert run.dark_after == [False] * chunks
    opened = [change.time for change in changes if change.value == 1]
    wait_s = station.open_mo_delay_ms / 1000
    for emission in run.sim.emissions:
        since = max(time for time in opened if time <= emission.start_time)
        assert emission.start_time - since >= wait_s - EPS


# ======================================================================= the controls


@pytest.mark.parametrize("name", DIALECTS)
def test_compiled_job_marks_on_the_simulator_exactly_what_the_plan_says(name):
    job, _, station = compiled(name)
    report = verify.verify_mark(job, PLAN, FIELD, station, LIMITS)

    run = assert_runs_as_planned(job, station)
    assert report.marks == 4
    # The verifier's estimate bounds what the controller takes, chunk by chunk, the job's
    # first chunk included since its first jump is timed too (see
    # test_first_jump_of_a_job_cannot_hide_its_travel_time).
    assert max(run.durations) <= report.longest_chunk_seconds + EPS


@pytest.mark.parametrize("name", DIALECTS)
def test_compiled_job_of_one_chunk_per_line_marks_what_the_plan_says(name):
    job, _, station = compiled(name, JOINED, max_chunk_s=0.03)
    assert len(job.chunks) == 2
    verify.verify_mark(job, JOINED, FIELD, station, LIMITS)

    assert_runs_as_planned(job, station, JOINED)


# ============================================== commands hidden where nobody looks


HEAD = {"ezcad": 2, "galvoplotter": 1}
"""How many commands open a compiled chunk before anything may be added: listReadyMark, and
in the ezcad dialect the open-oscillator wait, which must stand right after it (since
2026-11-18). Waits added "after listReadyMark" go in after these."""


def two_packet_chunk(name: str):
    """The standard job with its first chunk stretched over two packets by 300 waits of
    10 us after listReadyMark (in ezcad after the open-oscillator wait). Returns the job and
    the slot of the first chunk's end marker in its second packet.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the waits go in after the
    open-oscillator wait, which must stay the chunk's command 1. Put straight after
    listReadyMark, the first of them, 10 us, stood there and the job as built was refused:
    the ezcad tests built on this job failed at their first check, or passed for that
    refusal alone. So the job as built is now checked to pass, here, for every test."""
    _, chunks, _ = compiled(name)
    head = HEAD[name]
    chunks[0] = [*chunks[0][:head], *[(op.listDelayTime, 1)] * 300, *chunks[0][head:]]
    job = job_of("mark", name, chunks)
    verify.verify_mark(job, PLAN, FIELD, settings_for(name), LIMITS)  # the job as built passes
    return job, len(chunks[0]) - packets.LIST_COMMANDS


FORBIDDEN_RECORDS = {
    "listLaserOnPoint": (op.listLaserOnPoint, 100),
    "listDirectLaserSwitch": (op.listDirectLaserSwitch, 1),
    "listWaitForInput": (op.listWaitForInput, 1),
    "unknown 0x8030": (0x8030, 1),
    "LaserSignalOn, a single command": (op.LaserSignalOn, 1),
    "Fiber_SetMo(1), a single command": (op.Fiber_SetMo, 1),
    "listMarkFreq": (op.listMarkFreq, 1),
    "opcode 0": (0, 0),
}

# Allowed in a mark list, but never after its end.
LATE_RECORDS = {
    **FORBIDDEN_RECORDS,
    "listFiberOpenMO(1)": (op.listFiberOpenMO, 1),
    "a mark of the plan": (op.listMarkTo, *words(10, -10), 0, 10240),
    "a jump": (op.listJumpTo, CENTRE, CENTRE, 0, 0),
    "padding that carries a value": (op.listEndOfList, 0, 0, 0, 0, 1),
}


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("record", FORBIDDEN_RECORDS.values(), ids=FORBIDDEN_RECORDS.keys())
@pytest.mark.parametrize("where", ["last slot of packet 0", "first slot of packet 1", "end marker"])
def test_forbidden_command_inside_a_chunk_is_refused(name, record, where):
    job, end = two_packet_chunk(name)
    verify.verify_mark(job, PLAN, FIELD, settings_for(name), LIMITS)  # the job as built passes
    packet, slot = {
        "last slot of packet 0": (0, 255),
        "first slot of packet 1": (1, 0),
        "end marker": (1, end),
    }[where]

    with refused():
        verify.verify_mark(
            with_record(job, 0, packet, slot, record), PLAN, FIELD, settings_for(name), LIMITS
        )


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("record", LATE_RECORDS.values(), ids=LATE_RECORDS.keys())
@pytest.mark.parametrize("where", ["right after the end", "last slot of the last packet"])
def test_anything_after_the_end_of_a_chunk_is_refused(name, record, where):
    job, end = two_packet_chunk(name)
    slot = end + 1 if where == "right after the end" else 255

    with refused():
        verify.verify_mark(
            with_record(job, 0, 1, slot, record), PLAN, FIELD, settings_for(name), LIMITS
        )


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("record", LATE_RECORDS.values(), ids=LATE_RECORDS.keys())
def test_anything_in_the_padding_of_the_last_chunk_is_refused(name, record):
    job, _, _ = compiled(name)
    last = len(job.chunks) - 1

    with refused():
        verify.verify_mark(
            with_record(job, last, 0, 255, record), PLAN, FIELD, settings_for(name), LIMITS
        )


@pytest.mark.parametrize("name", DIALECTS)
def test_end_marker_in_the_first_packet_of_a_two_packet_chunk_is_refused(name):
    # The board would stop at the first end marker; the rest would be dead weight that a
    # later reading could take for part of the list.
    job, _ = two_packet_chunk(name)

    with refused():
        verify.verify_mark(
            with_record(job, 0, 0, 255, (op.listEndOfList,)),
            PLAN,
            FIELD,
            settings_for(name),
            LIMITS,
        )


# ================================================================== the oscillator
#
# Changed 2026-11-18 (the oscillator, EZCAD2's way; owner decision). In the ezcad dialect
# the host opens the oscillator with Fiber_SetMo(1) as the last write before each chunk's
# ExecuteList and closes it with Fiber_SetMo(0) once the chunk has ended. An ezcad chunk
# holds no listFiberOpenMO at all, and its command 1 is the open-oscillator wait. The
# in-list attacks on an oscillator command of the chunk's own are galvoplotter's alone now.
# Beside each is an ezcad attack of the same kind, refused at the command it names.


def switches_inside(chunk: int, index: int):
    """The verifier's refusal of a listFiberOpenMO in an ezcad chunk, at command ``index``.
    (Added 2026-11-18.)"""
    return pytest.raises(
        PlanError,
        match=(
            f"Chunk {chunk}, command {index} .listFiberOpenMO. switches the oscillator inside "
            "the list"
        ),
    )


# Changed 2026-11-18 (the oscillator, EZCAD2's way): galvoplotter only. An ezcad chunk ends
# without an oscillator-off by rule now; its attack is the next test.
@pytest.mark.parametrize("name", ["galvoplotter"])
def test_chunk_without_its_final_oscillator_off_is_refused(name):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], op.listFiberOpenMO, -1)
    chunks[0] = [*chunks[0][:index], *chunks[0][index + 1 :]]

    with refused():
        check(name, chunks)


def test_ezcad_chunk_with_an_oscillator_off_of_its_own_is_refused():
    # Added 2026-11-18 (the oscillator, EZCAD2's way), for the ezcad case of the test
    # above. An ezcad chunk has no oscillator-off to take out: the host closes the
    # oscillator once the chunk has ended (run_on_sim plays that part, and
    # assert_runs_as_planned checks it). So the compiled chunk, without one, is accepted,
    # and the same chunk given galvoplotter's oscillator-off after its end delay is refused
    # there. At least as strict: the list may not switch the oscillator at all.
    _, chunks, _ = compiled("ezcad")
    check("ezcad", chunks)
    index = find(chunks[0], op.listDelayTime, -1) + 1  # after the end delay
    chunks[0] = [*chunks[0][:index], (op.listFiberOpenMO, 0), *chunks[0][index:]]

    with switches_inside(0, index):
        check("ezcad", chunks)


# Changed 2026-11-18 (the oscillator, EZCAD2's way): galvoplotter only. An ezcad chunk has no
# oscillator-off to change; its attack is the next test.
@pytest.mark.parametrize("name", ["galvoplotter"])
def test_oscillator_off_that_carries_a_second_word_is_refused(name):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], op.listFiberOpenMO, -1)
    chunks[0][index] = (op.listFiberOpenMO, 0, 1, 0, 0, 0)

    with refused():
        check(name, chunks)


def test_ezcad_oscillator_off_that_carries_a_second_word_is_refused():
    # Added 2026-11-18 (the oscillator, EZCAD2's way), for the ezcad case of the test
    # above. An oscillator-off carrying a second word, put where galvoplotter's chunk has
    # its own, after the end delay, is refused for that word. Without the word it is
    # refused for being there at all, by
    # test_ezcad_chunk_with_an_oscillator_off_of_its_own_is_refused. At least as strict:
    # refused, at the command, for the word.
    _, chunks, _ = compiled("ezcad")
    check("ezcad", chunks)
    index = find(chunks[0], op.listDelayTime, -1) + 1  # after the end delay
    chunks[0] = [*chunks[0][:index], (op.listFiberOpenMO, 0, 1, 0, 0, 0), *chunks[0][index:]]

    with pytest.raises(
        PlanError, match=f"Chunk 0, command {index} .listFiberOpenMO. carries 1 in parameter 2"
    ):
        check("ezcad", chunks)


# Changed 2026-11-18 (the oscillator, EZCAD2's way): galvoplotter only. An ezcad chunk has no
# oscillator-off to move; its attack is the next test.
@pytest.mark.parametrize("name", ["galvoplotter"])
def test_oscillator_off_moved_before_the_last_mark_is_refused(name):
    _, chunks, _ = compiled(name)
    off = find(chunks[0], op.listFiberOpenMO, -1)
    last_mark = find(chunks[0], op.listMarkTo, -1)
    commands = chunks[0]
    chunks[0] = [
        *commands[:last_mark],
        commands[off],
        *commands[last_mark:off],
        *commands[off + 1 :],
    ]

    with refused():
        check(name, chunks)


def test_ezcad_oscillator_off_put_before_the_last_mark_is_refused():
    # Added 2026-11-18 (the oscillator, EZCAD2's way), for the ezcad case of the test
    # above. An ezcad chunk has no oscillator-off to move. One put in front of the chunk's
    # last mark is refused where it stands, before that mark could run dark. At least as
    # strict: refused, at that command.
    _, chunks, _ = compiled("ezcad")
    check("ezcad", chunks)
    last_mark = find(chunks[0], op.listMarkTo, -1)
    chunks[0] = [*chunks[0][:last_mark], (op.listFiberOpenMO, 0), *chunks[0][last_mark:]]

    with switches_inside(0, last_mark):
        check("ezcad", chunks)


def test_ezcad_oscillator_on_again_after_the_off_is_refused():
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): the name is from when an ezcad
    # chunk closed the oscillator itself, and an oscillator-on after that would have left
    # it on. An ezcad chunk has no oscillator command now; the host closes the oscillator
    # once the chunk has ended. The oscillator-on added as the chunk's last command is
    # refused there, as any listFiberOpenMO in an ezcad chunk is. At least as strict: the
    # same job is refused, now with the command and the reason named.
    _, chunks, _ = compiled("ezcad")
    check("ezcad", chunks)
    index = len(chunks[0])
    chunks[0] = [*chunks[0], (op.listFiberOpenMO, 1)]

    with switches_inside(0, index):
        check("ezcad", chunks)


@pytest.mark.parametrize("value", [1, 2, 0x8000, 0xFFFF])
def test_galvoplotter_chunk_that_switches_the_oscillator_on_itself_is_refused(value):
    _, chunks, _ = compiled("galvoplotter")
    chunks[0] = [*chunks[0][:1], (op.listFiberOpenMO, value), *chunks[0][1:]]

    with refused():
        check("galvoplotter", chunks)


@pytest.mark.parametrize("value", [0, 1, 2, 0x8000, 0xFFFF])
def test_ezcad_oscillator_on_with_another_value_than_1_is_refused(value):
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): the name is from when an ezcad
    # chunk opened the oscillator itself, with listFiberOpenMO(1) after its first jump, and
    # any other value there was refused. The host opens it now, and the chunk holds no
    # listFiberOpenMO. One with any value, 1 and 0 included, put where that oscillator-on
    # stood, is refused there. At least as strict: 1 and 0 are refused too.
    _, chunks, _ = compiled("ezcad")
    check("ezcad", chunks)
    index = find(chunks[0], op.listJumpTo) + 1  # after the first jump
    chunks[0] = [*chunks[0][:index], (op.listFiberOpenMO, value), *chunks[0][index:]]

    with switches_inside(0, index):
        check("ezcad", chunks)


@pytest.mark.parametrize("name", DIALECTS)
def test_mark_one_count_before_the_open_mo_wait_is_over_is_refused(name):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], op.listDelayTime)
    assert chunks[0][index][1] == 800
    chunks[0][index] = (op.listDelayTime, 799, 0, 0, 0, 0)

    with refused():
        check(name, chunks)


def test_ezcad_open_mo_wait_split_round_a_jump_is_accepted_and_runs_as_planned():
    # Two waits of 4 ms with a jump between them still wait 8 ms in all before marking.
    # Changed by lmc D1: the compiled chunk now opens the oscillator and waits before its
    # first jump, so the split is made there (until then the chunk was rebuilt around a
    # jump of no length to the centre, ahead of EZCAD2's oscillator-on).
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): the name is from when this was
    # accepted. The host opens the oscillator just before the chunk runs, and the whole
    # open-oscillator wait must be the chunk's command 1, so that nothing in the chunk, its
    # first jump included, comes sooner than 8 ms after the host's oscillator-on. The split
    # wait is refused at command 1, for being 4 ms. The compiled chunk, whose whole wait
    # stands there, is accepted and runs as planned, with the host's part played as
    # SafeLink plays it. At least as strict: what was accepted is now refused.
    _, chunks, station = compiled("ezcad")
    commands = chunks[0]
    jump = find(commands, op.listJumpTo)
    assert commands[1] == (op.listDelayTime, 800, 0, 0, 0, 0)
    assert op.listFiberOpenMO not in [command[0] for command in commands]
    split = [
        commands[0],
        (op.listDelayTime, 400),
        *commands[2 : jump + 1],
        (op.listDelayTime, 400),
        *commands[jump + 1 :],
    ]

    with pytest.raises(
        PlanError,
        match=(
            r"Chunk 0, command 1 \(listDelayTime\) stands where the open-oscillator wait of "
            r"at least 800 counts"
        ),
    ):
        check("ezcad", [split, *chunks[1:]])
    job, _ = check("ezcad", chunks)
    assert_runs_as_planned(job, station)


# ===================================================================== the geometry


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(("word", "step"), [(1, 1), (1, -1), (2, 1), (2, -1)])
def test_mark_that_ends_one_unit_from_the_plan_is_refused(name, word, step):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], op.listMarkTo)
    record = list(chunks[0][index])
    record[word] += step
    chunks[0][index] = tuple(record)

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
def test_mark_with_a_detour_through_a_point_off_the_plan_is_refused(name):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], op.listMarkTo)
    start, end, far = words(-10, -10), words(10, -10), words(0, 20)
    chunks[0][index : index + 1] = [
        dialect.mark(far, start),
        dialect.mark(end, far),
    ]

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
def test_line_marked_as_two_halves_is_refused(name):
    # The same ink, but not the plan's lines: the verifier compares lines, not ink.
    _, chunks, _ = compiled(name)
    index = find(chunks[0], op.listMarkTo)
    start, middle, end = words(-10, -10), words(0, -10), words(10, -10)
    chunks[0][index : index + 1] = [dialect.mark(middle, start), dialect.mark(end, middle)]

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
def test_line_marked_backwards_is_refused(name):
    _, chunks, _ = compiled(name)
    jump = find(chunks[0], op.listJumpTo)
    mark = find(chunks[0], op.listMarkTo)
    start, end = words(-10, -10), words(10, -10)
    chunks[0][jump] = dialect.jump(end, (CENTRE, CENTRE))
    chunks[0][mark] = dialect.mark(start, end)

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
def test_lines_of_one_chunk_marked_in_the_other_order_is_refused(name):
    _, chunks, _ = compiled(name)
    a_start, a_end = words(-10, -10), words(10, -10)
    b_start, b_end = words(10, -9), words(-10, -9)
    first_jump = find(chunks[0], op.listJumpTo)
    first_mark = find(chunks[0], op.listMarkTo)
    second_jump = find(chunks[0], op.listJumpTo, 1)
    second_mark = find(chunks[0], op.listMarkTo, 1)
    chunks[0][first_jump] = dialect.jump(b_start, (CENTRE, CENTRE))
    chunks[0][first_mark] = dialect.mark(b_end, b_start)
    chunks[0][second_jump] = dialect.jump(a_start, b_end)
    chunks[0][second_mark] = dialect.mark(a_end, a_start)

    with refused():
        check(name, chunks)


ODD_FIELD = FieldCalibration(
    field_size_mm=128.0,
    swap_xy=True,
    flip_x=True,
    scale_y=1.01,
    window_mm=(-30.0, -20.0, 40.0, 10.0),
)
# Worked by hand from the contract's map. First word from y: 32768 + 512 x 1.01 y, so
# y = -20 is 22425.6 and y = 10 is 37939.2. Second word from x, negated: 32768 - 512 x, so
# x = 40 is 12288 and x = -30 is 48128.
ODD_FIRST = (22426, 37939)
ODD_SECOND = (12288, 48128)


def preview_with_jumps(name: str, targets, *, port=None) -> list[tuple[int, ...]]:
    """A preview list of the contract's shape that jumps to each target in turn, from the
    centre, where every list begins, and home to the centre at its end (ruling 5 of
    2026-11-16). Every jump says its true length."""
    commands = [
        (op.listReadyMark,),
        *([(op.listWritePort, port)] if port is not None else []),
        (op.listJumpSpeed, 1966),
        (op.listJumpDelay, 8),
    ]
    position = (CENTRE, CENTRE)
    for target in [*targets, (CENTRE, CENTRE)]:
        commands.append(dialect.jump(target, position))
        position = target
    return commands


def test_the_odd_field_corners_are_what_the_dialect_module_says():
    assert dialect.to_galvo((40.0, 10.0), ODD_FIELD) == (ODD_FIRST[1], ODD_SECOND[0])
    assert dialect.to_galvo((-30.0, -20.0), ODD_FIELD) == (ODD_FIRST[0], ODD_SECOND[1])


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_to_every_corner_of_a_swapped_flipped_scaled_window_is_accepted(name):
    corners = [(first, second) for first in ODD_FIRST for second in ODD_SECOND]
    job = job_of("preview", name, [preview_with_jumps(name, corners)])

    report = verify.verify_preview(job, ODD_FIELD, settings_for(name))
    assert report.bounds_words == (ODD_FIRST[0], ODD_SECOND[0], ODD_FIRST[1], ODD_SECOND[1])


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    "outside",
    [
        (ODD_FIRST[0] - 1, 30000),
        (ODD_FIRST[1] + 1, 30000),
        (30000, ODD_SECOND[0] - 1),
        (30000, ODD_SECOND[1] + 1),
        (0, 0),
        (0xFFFF, 0xFFFF),
    ],
)
def test_preview_one_unit_outside_a_swapped_flipped_scaled_window_is_refused(name, outside):
    job = job_of("preview", name, [preview_with_jumps(name, [(30000, 30000), outside])])

    with refused():
        verify.verify_preview(job, ODD_FIELD, settings_for(name))


# ================================================================ the laser settings


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("opcode", [op.listMarkCurrent, op.listQSwitchPeriod, op.listMarkSpeed])
@pytest.mark.parametrize("step", [1, -1])
def test_power_frequency_or_speed_one_count_off_the_plan_is_refused(name, opcode, step):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], opcode)
    record = list(chunks[0][index])
    record[1] += step
    chunks[0][index] = tuple(record)

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
def test_second_pass_marked_with_the_first_pass_settings_is_refused(name):
    _, chunks, _ = compiled(name)
    for opcode in (op.listMarkCurrent, op.listQSwitchPeriod, op.listMarkSpeed):
        chunks[1][find(chunks[1], opcode)] = chunks[0][find(chunks[0], opcode)]

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    "opcode",
    [
        op.listMarkCurrent,
        op.listQSwitchPeriod,
        op.listMarkSpeed,
        op.listJumpSpeed,
        op.listLaserOnDelay,
        op.listLaserOffDelay,
        op.listPolygonDelay,
        op.listJumpDelay,
    ],
)
def test_chunk_that_inherits_a_setting_from_the_chunk_before_is_refused(name, opcode):
    # Both chunks are of the same pass, so what the board kept from chunk 0 is even the
    # right value. The chunk must still set it itself.
    _, chunks, station = compiled(name, JOINED, max_chunk_s=0.03)
    chunks[1] = [command for command in chunks[1] if command[0] != opcode]

    with refused():
        check(name, chunks, plan=JOINED, station=station)


@pytest.mark.parametrize("name", DIALECTS)
def test_chunk_that_marks_without_ever_jumping_still_sets_its_jump_speed(name):
    # A chunk after the first that marks on from where the chunk before ended, and has no
    # jump at all, need not set the jump speed for any jump of its own. The contract still
    # says it must set it before its first mark. No other test noticed when that rule was
    # taken out of verify._MARK_NEEDS (hand mutation "rules.mark_needs_jump").
    _, chunks, station = compiled(name, JOINED, max_chunk_s=0.03)
    chunks[1] = [
        command for command in chunks[1] if command[0] not in (op.listJumpSpeed, op.listJumpTo)
    ]
    assert op.listMarkTo in [command[0] for command in chunks[1]]

    with refused():
        check(name, chunks, plan=JOINED, station=station)


@pytest.mark.parametrize("name", DIALECTS)
def test_power_set_again_unchanged_between_a_jump_and_its_mark_is_harmless(name):
    _, chunks, station = compiled(name)
    mark = find(chunks[0], op.listMarkTo)
    power = chunks[0][find(chunks[0], op.listMarkCurrent)]
    chunks[0] = [*chunks[0][:mark], power, *chunks[0][mark:]]
    job, _ = check(name, chunks)

    assert_runs_as_planned(job, station)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    ("opcode", "value"),
    [
        (op.listMarkCurrent, 4095),
        (op.listQSwitchPeriod, 400),
        (op.listMarkSpeed, 1),
        (op.listJumpSpeed, 1),
        (op.listLaserOffDelay, 0),
    ],
)
def test_setting_changed_between_a_jump_and_its_mark_is_refused(name, opcode, value):
    _, chunks, _ = compiled(name)
    mark = find(chunks[0], op.listMarkTo)
    chunks[0] = [*chunks[0][:mark], (opcode, value), *chunks[0][mark:]]

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
def test_laser_on_delay_with_its_sign_turned_negative_is_refused(name):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], op.listLaserOnDelay)
    assert chunks[0][index][1:3] == (100, 0)
    chunks[0][index] = (op.listLaserOnDelay, 100, 0x8000, 0, 0, 0)

    with refused():
        check(name, chunks)


# ===================================================================== repetition


@pytest.mark.parametrize("name", DIALECTS)
def test_same_chunk_sent_twice_is_refused(name):
    _, chunks, _ = compiled(name)

    with refused():
        check(name, [chunks[0], chunks[0], chunks[1]])


@pytest.mark.parametrize("name", DIALECTS)
def test_line_marked_again_inside_its_chunk_is_refused(name):
    _, chunks, _ = compiled(name)
    mark = find(chunks[0], op.listMarkTo)
    start, end = words(-10, -10), words(10, -10)
    again = [dialect.jump(start, end), dialect.mark(end, start)]
    chunks[0] = [*chunks[0][: mark + 1], *again, *chunks[0][mark + 1 :]]

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
def test_extra_chunk_that_marks_nothing_is_accepted_and_marks_nothing(name):
    # A chunk that only opens and closes the oscillator, between the passes. Harmless, and
    # the simulator agrees. Like every list it ends with a jump to the centre (ruling 5):
    # here from the centre, with a length of 0. Changed 2026-11-18 (the oscillator,
    # EZCAD2's way): in ezcad the chunk holds no oscillator command and only waits; the host
    # opens and closes the oscillator round it, as round every chunk, and
    # assert_runs_as_planned holds the host to that.
    _, chunks, station = compiled(name)
    extra = [command for command in chunks[0] if command[0] not in (op.listMarkTo, op.listJumpTo)]
    extra.append((op.listJumpTo, CENTRE, CENTRE, 0, 0, 0))
    job, _ = check(name, [chunks[0], extra, chunks[1]])

    assert_runs_as_planned(job, station)


# ========================================================================= time


def padded(name: str, commands, counts: int) -> list[tuple[int, ...]]:
    """The commands of a chunk with ``counts`` 10 us of waiting added straight after
    listReadyMark, or in ezcad after the open-oscillator wait. (Changed 2026-11-18, the
    oscillator, EZCAD2's way: in ezcad that wait must stay the chunk's command 1, so the
    padding goes in after it. It is time added and never stands in for the wait.)"""
    waits = []
    while counts > 0:
        waits.append((op.listDelayTime, min(counts, 0xFFFF)))
        counts -= min(counts, 0xFFFF)
    head = HEAD[name]
    return [*commands[:head], *waits, *commands[head:]]


@pytest.mark.parametrize("name", DIALECTS)
def test_chunk_padded_with_waits_to_just_over_the_limit_is_refused(name):
    _, chunks, station = compiled(name)
    _, plain = check(name, [chunks[0]], plan=plan_of(PLAN.passes[0]))
    room = round((verify.CHUNK_TIME_MARGIN * station.max_chunk_s - plain.est_seconds) / 1e-5)

    job, report = check(name, [padded(name, chunks[0], room - 1)], plan=plan_of(PLAN.passes[0]))
    assert report.longest_chunk_seconds <= verify.CHUNK_TIME_MARGIN
    assert_runs_as_planned(job, station, plan_of(PLAN.passes[0]))  # inside 1.25 s there too
    with refused():
        check(name, [padded(name, chunks[0], room + 1)], plan=plan_of(PLAN.passes[0]))


def slow_line(name: str, length_mm: float):
    """A plan of one line at 0.2 mm/s, which goes out as speed 1, the slowest there is: one
    unit per 1.28 ms. The compiler refuses a line that takes longer than a chunk, so the job
    is the compiler's job for the same line at full speed with the speed word changed."""
    points = ((0.0, 0.0), (length_mm, 0.0))
    slow = plan_of(PlanPass("slow", replace(FILL, speed_mm_s=0.2), (path(*points),)))
    _, chunks, station = compiled(name, plan_of(PlanPass("fast", FILL, (path(*points),))))
    chunks[0][find(chunks[0], op.listMarkSpeed)] = (op.listMarkSpeed, 1, 0, 0, 0, 0)
    return slow, chunks, station


@pytest.mark.parametrize("name", DIALECTS)
def test_mark_at_a_tiny_speed_that_takes_longer_than_a_chunk_is_refused(name):
    # 1.5 mm is 768 units: 0.98 s at speed word 1. 2 mm is 1024 units: 1.31 s. Until
    # 2026-11-16 the first was accepted, because it fitted a chunk, and only the second was
    # refused. Ruling 9 (defect V3, below): a plan at 0.2 mm/s is refused whatever its
    # length, because a beam that hardly moves is a fire.
    for length_mm in (1.5, 2.0):
        slow, chunks, _ = slow_line(name, length_mm)
        with pytest.raises(PlanError, match=r"at least 10.0 mm/s"):
            check(name, chunks, plan=slow)


@pytest.mark.parametrize("name", DIALECTS)
def test_mark_that_holds_the_beam_nearly_still_is_refused(name):
    """DEFECT (major): there is no speed floor. A plan at 0.2 mm/s goes out as speed 1,
    about 1.5 mm/s, and is accepted: 40 % of a 20 W beam crawls 1.5 mm in a second, which is
    hazard H18 in research report 10 ("Stationary beam, fire"; its control is "Speed
    floor"), and 600 such chunks would keep it up for ten minutes. The design review asked
    for a speed floor and a dose cap in the driver; commissioning step C makes them a gate;
    the contract and MarkLimits have neither, so the verifier checks only the chunk time.
    """
    slow, chunks, _ = slow_line(name, 1.5)

    with refused():
        check(name, chunks, plan=slow)


@pytest.mark.parametrize("name", DIALECTS)
def test_jumps_whose_delays_add_up_past_the_limit_are_refused(name):
    # The jump delay is fixed by the settings, so it can only be spent by jumping a lot:
    # 16,000 jumps of 8 counts each are 1.28 s of jump delay alone.
    _, chunks, _ = compiled(name)
    jump = find(chunks[0], op.listJumpTo)
    to = chunks[0][jump][1:3]
    side = (to[0] + 1, to[1])
    shuffle = [dialect.jump(side, to), dialect.jump(to, side)] * 8000
    chunks[0] = [*chunks[0][: jump + 1], *shuffle, *chunks[0][jump + 1 :]]
    station = settings_for(name, max_chunk_packets=80)

    with refused():
        check(name, chunks, station=station)


def corner_job(name: str, padding: int, *, first_length: int | None = None):
    """One short line at the window's corner, (45, 45) to (44, 45) mm, as one chunk of the
    compiler's shape, with ``padding`` 10 us of waiting before its first jump. With
    ``first_length`` that jump says this length instead of its true one."""
    corner, beside = words(45, 45), words(44, 45)
    line = plan_of(PlanPass("corner", FILL, (path((45.0, 45.0), (44.0, 45.0)),)))
    _, chunks, _ = compiled(name, line)
    commands = chunks[0]
    jump = find(commands, op.listJumpTo)
    assert commands[jump][1:3] == corner
    assert commands[jump][4] == 32583  # 45 mm each way from the centre: 32,583.5 units
    if first_length is not None:
        commands[jump] = (op.listJumpTo, *corner, 0, first_length, 0)
    assert commands[find(commands, op.listMarkTo)][1:3] == beside
    return line, padded(name, commands, padding)


@pytest.mark.parametrize("name", DIALECTS)
def test_first_jump_of_a_job_cannot_hide_its_travel_time(name):
    """DEFECT, fixed: the first move of a job was timed by its length word alone, and that
    word was never checked. A job whose first jump said "length 0" was timed as if the beam
    were already there. After a red-dot preview that stopped at the far corner of the
    window, the controller travelled the whole diagonal first; padded to just under the
    1.25 x max_chunk_s limit by the verifier's own estimate, the chunk ran about 1.31 s on
    the simulator, over the limit rule S9 rests on.

    Ruling 5 of 2026-11-16: every list begins at the centre (SafeLink brings the beam home
    after any list that was stopped), the verifier checks the first jump's length word
    against that, and the chunk's time includes that jump. So the "length 0" job is
    refused, and the honest job, padded to just under the limit, runs within the
    verifier's estimate even after a preview stopped at the far corner.
    """
    station = settings_for(name)
    for lie in (0, 100, 0xFFFF):
        line, attack = corner_job(name, 0, first_length=lie)
        with refused():
            check(name, [attack], plan=line)

    line, plain = corner_job(name, 0)
    _, report = check(name, [plain], plan=line)
    room = round((verify.CHUNK_TIME_MARGIN * station.max_chunk_s - report.est_seconds) / 1e-5)
    line, longest = corner_job(name, room - 10)
    job, report = check(name, [longest], plan=line)
    assert report.longest_chunk_seconds > 1.2
    run = run_on_sim(job, station, park_at=words(-45, -45))
    assert marked(run.sim) == planned(line, station)
    assert run.durations[0] <= report.longest_chunk_seconds + EPS, (
        f"the verifier estimated {report.longest_chunk_seconds:.4f} s; the controller took "
        f"{run.durations[0]:.4f} s"
    )
    assert run.durations[0] <= verify.CHUNK_TIME_MARGIN * station.max_chunk_s + EPS


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    "park_at", [None, words(45, 45)], ids=["beam-at-the-centre", "after-a-preview"]
)
def test_compiled_first_chunk_runs_no_longer_than_the_verifier_estimated(name, park_at):
    """DEFECT, fixed; the same one as above, with nothing tampered: the compiler measured
    the first jump's length from the centre and cut it to a whole unit, and the verifier
    timed that jump by the word alone. With the beam at the centre the controller still
    took longer, by the cut fraction of a unit. After a preview that left the beam at the
    window's far corner it took 32 ms (ezcad) or 41 ms (galvoplotter) longer than the
    verifier estimated, and the link's watchdog is set from that estimate. Now the beam is
    at the centre when a chunk begins (the harmless list brings it home after a stopped
    preview; ``run_on_sim`` does as SafeLink does), and the verifier times the first jump
    by its true length.
    """
    job, _, station = compiled(name)
    report = verify.verify_mark(job, PLAN, FIELD, station, LIMITS)

    run = run_on_sim(job, station, park_at=park_at)
    assert marked(run.sim) == planned(PLAN, station)
    assert run.durations[0] <= report.longest_chunk_seconds + EPS, (
        f"the verifier estimated at most {report.longest_chunk_seconds:.6f} s; the controller "
        f"took {run.durations[0]:.6f} s"
    )


@pytest.mark.parametrize("name", DIALECTS)
def test_compiler_times_a_chunks_first_jump_that_is_longer_than_a_word_can_say(name):
    """DEFECT (minor), in the compiler, fixed: it timed a chunk's first jump by its length
    word alone, and that word stops at 0xFFFF. Corner to corner of the default window is
    66,363 units, so a chunk that began with that jump was estimated 828 units of jump
    short, about 0.8 ms, while the verifier and the simulator timed the true distance. That
    made test_lmc_compiler_vs_verifier.py::test_every_mark_job_the_compiler_makes_is_accepted
    fail about one run in 27.

    Since ruling 5 of 2026-11-16 a chunk's first jump starts at the centre and is never
    that long. The jump that is longer than a word can say is now the one between two
    paths of one chunk, here from one corner of the window to the other; the compiler
    times every jump by the longer of its word and its true length.
    """
    field = FieldCalibration()  # the B4's 125 mm field, window 45 mm each way
    corners = plan_of(
        PlanPass(
            "a",
            FILL,
            (path((45.0, 45.0), (44.0, 45.0)), path((-45.0, -45.0), (-44.0, -45.0))),
        )
    )
    station = settings_for(name)
    job = compiler.compile_mark(corners, field, station)
    assert len(job.chunks) == 1
    across = find(commands_of(job.chunks[0]), op.listJumpTo, 1)
    assert commands_of(job.chunks[0])[across][4] == 0xFFFF
    report = verify.verify_mark(job, corners, field, station, LIMITS)
    assert report.est_seconds == pytest.approx(job.est_seconds, abs=1e-9)

    clock = SimClock()
    sim = SimLmc(clock, SimOptions(speed_tick_ms=station.speed_tick_ms))
    sim.open()
    for index, chunk in enumerate(job.chunks):
        sim.write(packets.encode_command(op.ResetList))
        for packet in chunk.packets:
            sim.write(packet)
            sim.write(packets.encode_command(op.SetEndOfList, 0))
            clock.sleep(0.001)
        sim.write(packets.encode_command(op.ExecuteList))
        while sim.running:
            clock.sleep(0.001)
        assert sim.last_list_s <= chunk.est_seconds + EPS, (
            f"chunk {index}: the compiler estimated {chunk.est_seconds:.6f} s, the controller "
            f"took {sim.last_list_s:.6f} s"
        )


@pytest.mark.parametrize("name", DIALECTS)
def test_first_jump_of_a_later_chunk_must_say_its_true_length(name):
    """DEFECT, fixed: the first jump of every chunk carried a length word the verifier never
    checked. Here chunk 1's first jump says 60,000. It reached the board unverified; the
    simulator flagged it. (Every chunk now begins at the centre, ruling 5 of 2026-11-16,
    so this jump is 3,620 units long, from the centre to (-5, -5) mm; before, it was
    measured from where chunk 0 had ended and was 3,278.)
    """
    _, chunks, station = compiled(name)
    jump = find(chunks[1], op.listJumpTo)
    assert chunks[1][jump][4] == 3620
    chunks[1][jump] = (*chunks[1][jump][:4], 60000, 0)

    with refused():  # refusing it is the fix
        check(name, chunks)
    assert station.dialect == name


@pytest.mark.parametrize("name", DIALECTS)
def test_chunk_must_jump_before_its_first_mark(name):
    """DEFECT: a chunk after the first may begin with a mark from where the chunk before it
    left the beam. That trusts the board to keep the mirrors' position across ResetList,
    the upload, ExecuteList and listReadyMark, which nobody has seen: EZCAD2, galvoplotter
    and our own compiler always jump first. If the board starts a list anywhere else, this
    mark is drawn from there. Refusing costs nothing, because the compiler never relies on
    it. (test_lmc_verify.py pins the opposite as intended:
    test_galvoplotter_chunk_may_mark_on_from_where_the_chunk_before_ended.)
    """
    _, chunks, station = compiled(name, JOINED, max_chunk_s=0.03)
    jump = find(chunks[1], op.listJumpTo)
    assert chunks[1][jump][1:3] == words(0, 0)
    assert chunks[1][jump][4] == 0  # the compiler jumps there although the beam is there
    chunks[1] = [*chunks[1][:jump], *chunks[1][jump + 1 :]]

    with refused():
        check(name, chunks, plan=JOINED, station=station)


def test_longest_chunk_has_a_ceiling_whatever_the_settings_say():
    """DEFECT (minor): the chunk limit comes only from settings.max_chunk_s, which the
    verifier takes as given. With it set to 30 s, a chunk that marks its second line 20 s
    after its first is accepted: a host that dies at the start leaves the laser marking 20 s
    later. Rule S9 promises about one second; nothing trusted enforces a ceiling.
    """
    _, chunks, _ = compiled("ezcad")
    second_jump = find(chunks[0], op.listJumpTo, 1)
    waits = [(op.listDelayTime, 0xFFFF)] * 31  # 20.3 s with the oscillator on
    chunks[0] = [*chunks[0][:second_jump], *waits, *chunks[0][second_jump:]]
    station = settings_for("ezcad", max_chunk_s=30.0)

    with refused():
        check("ezcad", chunks, station=station)


@pytest.mark.parametrize("name", DIALECTS)
def test_marks_on_the_simulator_go_at_the_plans_speed(name):
    """DEFECT (minor) in the galvoplotter dialect: its speed words are made as if one speed
    count were 1 ms, whatever ``settings.speed_tick_ms`` says, and the verifier checks them
    that way. With the default measured tick of 1.28 ms the board then marks at 78 % of the
    plan's speed: a 20 mm line planned at 1000 mm/s takes 25.6 ms, so the material gets 28 %
    more energy per millimetre than the profile asks for. The ezcad dialect is the control.
    """
    line = plan_of(PlanPass("line", FILL, (path((-10.0, 0.0), (10.0, 0.0)),)))
    job, _, station = compiled(name, line)
    verify.verify_mark(job, line, FIELD, station, LIMITS)

    run = run_on_sim(job, station)
    (emission,) = run.sim.emissions
    delays = (station.laser_on_delay_us + station.laser_off_delay_us) * 1e-6
    travel_s = emission.end_time - emission.start_time - delays
    assert travel_s == pytest.approx(20.0 / FILL.speed_mm_s, rel=0.01)


# ============================================================== wrap and sign tricks


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    ("words_after_position", "why"),
    [
        ((0, 10240, 1), "a 17th distance bit in the fifth word, as Balor sends it"),
        ((0, 0xFFFF, 0), "an all-ones length for a short mark"),
        ((0, 0, 0), "a zero length"),
        ((0x8000, 10240, 0), "an angle word"),
        ((0, 10240 + 0x8000, 0), "the length with its top bit set"),
    ],
)
def test_mark_whose_length_or_angle_words_are_doctored_is_refused(name, words_after_position, why):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], op.listMarkTo)
    assert chunks[0][index][3:5] == (0, 10240)
    chunks[0][index] = (*chunks[0][index][:3], *words_after_position)

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    "record",
    [
        (op.listDelayTime, 800, 1),  # a high word that would make it 655 s
        (op.listJumpDelay, 8, 0x8000),  # galvoplotter's own sign word
        (op.listLaserOffDelay, 100, 0x8000),
        (op.listMarkCurrent, 1638, 1),
        (op.listMarkSpeed, 655, 0, 0, 0, 1),
    ],
)
def test_extra_word_on_a_timing_or_laser_command_is_refused(name, record):
    _, chunks, _ = compiled(name)
    index = find(chunks[0], record[0])
    chunks[0][index] = record

    with refused():
        check(name, chunks)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    "position", [(0xFFFF, 27648), (27648, 0), (LOW - 1, LOW), (HIGH + 1, HIGH)]
)
def test_jump_that_wraps_past_the_window_is_refused(name, position):
    _, chunks, _ = compiled(name)
    jump = find(chunks[0], op.listJumpTo, 1)
    back = chunks[0][jump]
    out = (op.listJumpTo, *position, 0, dialect.distance_word(words(10, -10), position), 0)
    chunks[0][jump : jump + 1] = [out, (*back[:4], dialect.distance_word(position, back[1:3]), 0)]

    with refused():
        check(name, chunks)


# ===================================================================== the preview


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    "record",
    [
        (op.listMarkTo, *words(0, 0), 0, 0),
        (op.listFiberOpenMO, 1),
        (op.listFiberOpenMO, 0),
        (op.listMarkCurrent, 1638),
        (op.listQSwitchPeriod, 500),
        (op.listLaserOnPoint, 100),
        (op.listDirectLaserSwitch, 1),
    ],
)
def test_preview_that_holds_a_laser_command_is_refused(name, record):
    commands = preview_with_jumps(name, [words(0, 0), words(5, 5)])

    with refused():
        verify.verify_preview(
            job_of("preview", name, [[*commands, record]]), FIELD, settings_for(name)
        )


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("port", [0x0001, LIGHT | 0x0001, 0xFFFF, 0x0010])
def test_preview_that_writes_anything_but_the_light_bit_is_refused(name, port):
    commands = preview_with_jumps(name, [words(0, 0)], port=port)

    with refused():
        verify.verify_preview(job_of("preview", name, [commands]), FIELD, settings_for(name))


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_cannot_raise_output_bit_0_by_calling_it_the_light(name):
    """DEFECT (minor): the verifier takes any bit 0 to 15 as the red pointer's. With
    red_light_bit 0 it accepts a preview that raises output bit 0, the bit galvoplotter
    raises to mark and nobody knows the purpose of on a B4. The dialect module refuses bit 0
    as the light (dialect.light_word), so the two disagree.
    """
    commands = preview_with_jumps(name, [words(0, 0)], port=0x0001)

    with refused():
        verify.verify_preview(
            job_of("preview", name, [commands]), FIELD, settings_for(name, red_light_bit=0)
        )


@pytest.mark.parametrize("name", DIALECTS)
def test_compiled_preview_on_the_simulator_moves_the_red_dot_and_nothing_else(name):
    station = settings_for(name)
    preview = compiler.compile_preview(PLAN, FIELD, station, seconds=0.2)
    verify.verify_preview(preview, FIELD, station)

    run = run_on_sim(preview, station)
    assert run.sim.emissions == ()
    assert not run.sim.mo_on
    assert all(change.value == 0 for change in run.sim.mo_log)
    assert {change.value for change in run.sim.port_log} <= {0, LIGHT}
    # Since 2026-11-19: the lead-in, then the loop list twice. The dot rests on the
    # outline's first corner, and the board was told no false length on the way.
    assert len(run.durations) == 3
    assert not run.cut_short
    assert run.sim.position == FIRST_CORNER
    assert run.sim.flags_of(DISTANCE_WORD) == ()


def test_preview_of_another_plan_is_not_accepted_for_this_one():
    """DEFECT (major): nothing ties the red-dot outline to the plan that will be marked.
    verify_preview is not given the plan, and SafeLink.prepare only compares the preview's
    plan_digest, which is a label outside the digest. A preview compiled from another plan,
    relabelled, is accepted: the operator watches the dot trace a square 30 mm away from
    where the laser will then mark, and holds the pedal.
    """
    station = settings_for("ezcad", pedal_bit=14, pedal_pressed_level=0, idle_input_word=0xFFFA)
    elsewhere = plan_of(
        *PLAN.passes,
        preview=((30.0, 30.0), (40.0, 30.0), (40.0, 40.0), (30.0, 40.0)),
        digest="other",
    )
    mark = compiler.compile_mark(PLAN, FIELD, station)
    wrong = replace(compiler.compile_preview(elsewhere, FIELD, station), plan_digest=PLAN.digest)
    right = compiler.compile_preview(PLAN, FIELD, station)
    assert wrong.digest != right.digest
    clock = SimClock()
    link = SafeLink(
        SimLmc(clock),
        station,
        FIELD,
        cor=None,
        redeem=lambda permit, digest, now: False,
        clock=clock.now,
        sleep=clock.sleep,
    )
    link.open()
    link.prepare(mark, right, PLAN, LIMITS)  # the right preview is accepted

    with refused():
        link.prepare(mark, wrong, PLAN, LIMITS)


# ------------------------------------------------- the preview's two lists (2026-11-19)
#
# Since 2026-11-19 the red-dot preview is two lists, so that the red box does not go back
# to the centre every second (owner requirement; EZCAD2's does not, by the A12
# recording): a lead-in from the centre to the outline's first point, and a loop list that
# begins and ends on that point. A loop list is the first list of ours that does not begin
# at the centre, so these attacks are on where a list says it begins.

FIRST_CORNER = words(-10.0, -10.0)  # PLAN's outline begins here


def preview_lists(name: str, plan: CompiledPlan = PLAN):
    """The compiler's preview of a plan: the job, its two lists as commands, the settings."""
    station = settings_for(name)
    job = compiler.compile_preview(plan, FIELD, station, seconds=0.2)
    return job, [commands_of(chunk) for chunk in job.chunks], station


def prepared_link(station: ControllerSettings) -> SafeLink:
    clock = SimClock()
    link = SafeLink(
        SimLmc(clock, SimOptions(speed_tick_ms=station.speed_tick_ms)),
        station,
        FIELD,
        cor=None,
        redeem=lambda permit, digest, now: False,
        clock=clock.now,
        sleep=clock.sleep,
    )
    link.open()
    return link


def assert_no_preview_of(name: str, lists, *, as_jump_lists_too: bool = True) -> None:
    """These lists are refused as the preview of PLAN by the verifier and by
    ``SafeLink.prepare``; and, unless told otherwise, as plain jump lists too."""
    station = settings_for(name)
    job = job_of("preview", name, lists, PLAN.digest)
    with refused():
        verify.verify_preview(job, FIELD, station, PLAN)
    if as_jump_lists_too:
        with refused():
            verify.verify_preview(job, FIELD, station)
    link = prepared_link(station)
    with refused():
        link.prepare(compiler.compile_mark(PLAN, FIELD, station), job, PLAN, LIMITS)
    with pytest.raises(Exception, match="No job has been prepared"):
        link.start_preview()


@pytest.mark.parametrize("name", DIALECTS)
def test_compiled_preview_is_two_lists_that_the_verifier_reads_from_the_right_starts(name):
    job, lists, station = preview_lists(name)

    report = verify.verify_preview(job, FIELD, station, PLAN)
    assert report.list_starts == ((CENTRE, CENTRE), FIRST_CORNER)
    assert report.list_ends == (FIRST_CORNER, FIRST_CORNER)
    assert all(command[1:3] != (CENTRE, CENTRE) for each in lists for command in each[1:])
    prepared_link(station).prepare(compiler.compile_mark(PLAN, FIELD, station), job, PLAN, LIMITS)


@pytest.mark.parametrize("name", DIALECTS)
def test_loop_list_run_with_the_beam_at_the_centre_is_what_the_verifier_refuses(name):
    """Why the start matters, shown on the simulated board: the loop list's first jump says
    one side of the outline, 10240 units, which is true from the first corner. Run with the
    beam at the centre (after a stop and the harmless list, say) its length word is false,
    and the board is told a jump is 3000 units longer than it is. The verifier refuses the
    loop list from that start; from the right one the simulator sees every word true."""
    job, lists, station = preview_lists(name)
    loop_only = job_of("preview", name, [lists[1]], PLAN.digest)

    run = run_on_sim(loop_only, station)  # from the centre: the harness goes home first
    assert len(run.sim.flags_of(DISTANCE_WORD)) == 1
    with refused():
        verify.verify_preview_list(job, 1, (CENTRE, CENTRE), FIELD, station)
    with refused():
        verify.verify_preview_list(job, 1, (CENTRE, CENTRE), FIELD, station, plan=PLAN)
    with refused():
        verify.verify_preview(loop_only, FIELD, station)

    assert verify.verify_preview_list(job, 1, FIRST_CORNER, FIELD, station, plan=PLAN)
    assert run_on_sim(job, station).sim.flags_of(DISTANCE_WORD) == ()


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_lists_swapped_doubled_or_alone_are_refused(name):
    _, (lead_in, loop), _ = preview_lists(name)

    assert_no_preview_of(name, [loop, lead_in])
    assert_no_preview_of(name, [lead_in, lead_in])
    assert_no_preview_of(name, [loop, loop])
    assert_no_preview_of(name, [loop])
    # The lead-in alone ends on the corner, so it is no jump list either; and no preview.
    assert_no_preview_of(name, [lead_in])
    assert_no_preview_of(name, [lead_in, loop, loop])


@pytest.mark.parametrize("name", DIALECTS)
def test_the_old_preview_that_goes_home_every_run_is_no_longer_the_preview_of_a_plan(name):
    # Before 2026-11-19: one list, from the centre round the outline and home. It is still
    # a true jump list, and SafeLink still runs it as one (run_jump_list), but it is not
    # accepted as a plan's preview: alone, as the lead-in, or as the loop list.
    _, (lead_in, loop), station = preview_lists(name)
    old = [*lead_in, dialect.jump((CENTRE, CENTRE), FIRST_CORNER)]
    assert verify.verify_preview(job_of("preview", name, [old]), FIELD, station).chunks == 1

    assert_no_preview_of(name, [old], as_jump_lists_too=False)
    # As the lead-in, with the loop list after it: the beam would be at the centre.
    assert_no_preview_of(name, [old, loop])
    # As the loop list, after the right lead-in.
    assert_no_preview_of(name, [lead_in, old])
    # A loop list that goes home at its end, with every length true: it ends elsewhere
    # than it begins, so it could not be run again.
    assert_no_preview_of(name, [lead_in, [*loop, dialect.jump((CENTRE, CENTRE), FIRST_CORNER)]])
    # ... and one that goes home and comes back: a true list that begins and ends on the
    # corner, so a fine jump list, but it is not the plan's outline.
    there_and_back = [
        *loop,
        dialect.jump((CENTRE, CENTRE), FIRST_CORNER),
        dialect.jump(FIRST_CORNER, (CENTRE, CENTRE)),
    ]
    assert verify.verify_preview(
        job_of("preview", name, [lead_in, there_and_back]), FIELD, settings_for(name)
    )
    assert_no_preview_of(name, [lead_in, there_and_back], as_jump_lists_too=False)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("word", [0xFFFF, 0, 7240])
def test_loop_list_whose_first_jump_says_another_length_is_refused(name, word):
    """0xFFFF is the harmless list's "from wherever the beam is"; 7240 would be true from
    the centre. A loop list may say neither: only the true length from the outline's first
    point."""
    _, (lead_in, loop), _ = preview_lists(name)
    index = find(loop, op.listJumpTo)
    assert loop[index][4] == 10240
    loop[index] = (*loop[index][:4], word, 0)

    assert_no_preview_of(name, [lead_in, loop])


@pytest.mark.parametrize("name", DIALECTS)
def test_lead_in_that_stops_short_of_the_first_corner_is_refused(name):
    # The lead-in ends one corner early: every length is true, and the loop list is then
    # checked from that corner, where its first jump is false.
    _, (lead_in, loop), _ = preview_lists(name)

    assert_no_preview_of(name, [lead_in[:-1], loop])


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize(
    "record",
    [
        (op.listMarkTo, *words(0, 0), 0, 0),
        (op.listMarkTo, *FIRST_CORNER, 0, 0),
        (op.listFiberOpenMO, 1),
        (op.listFiberOpenMO, 0),
        (op.listMarkCurrent, 1638),
        (op.listQSwitchPeriod, 500),
        (op.listLaserOnPoint, 100),
        (op.listDirectLaserSwitch, 1),
        (op.listWritePort, 0x0001),
        (op.listWritePort, LIGHT | 0x0001),
        (op.listWritePort, 0xFFFF),
    ],
)
@pytest.mark.parametrize("where", ["after the head", "at the end"])
def test_mark_or_port_write_in_either_preview_list_is_refused(name, which, record, where):
    _, lists, _ = preview_lists(name)
    slot = find(lists[which], op.listJumpTo) if where == "after the head" else len(lists[which])
    lists[which] = [*lists[which][:slot], record, *lists[which][slot:]]

    assert_no_preview_of(name, lists)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("which", [0, 1])
def test_single_command_hidden_in_either_preview_list_is_refused(name, which):
    job, lists, station = preview_lists(name)
    for record in ((op.Fiber_SetMo, 1), (op.WritePort, 1), (op.ExecuteList,), (op.GotoXY, 1, 1)):
        hidden = with_record(job, which, 0, len(lists[which]) + 1, record)
        with refused():
            verify.verify_preview(hidden, FIELD, station, PLAN)
        with refused():
            verify.verify_preview(hidden, FIELD, station)
        start = ((CENTRE, CENTRE), FIRST_CORNER)[which]
        with refused():
            verify.verify_preview_list(hidden, which, start, FIELD, station)


# ==================================================== the simulator against the verifier


def test_accepted_length_word_never_trips_the_simulators_distance_flag():
    """DEFECT (minor), in the simulator: SimLmc flags a move whose length word is more than
    1 unit from the true distance, while the verifier accepts up to 3, and EZCAD2's own
    recorded lists are 2 units short on 22 of 305 marks (simlmc.py's own docstring). So a
    job the verifier passes, built the way EZCAD2 builds them, raises a simulator flag. One
    of the two tolerances is wrong; the evidence says the simulator's.
    """
    _, chunks, station = compiled("ezcad")
    index = find(chunks[0], op.listMarkTo)
    chunks[0][index] = (*chunks[0][index][:4], 10240 - 2, 0)
    job, _ = check("ezcad", chunks)

    run = assert_runs_as_planned(job, station)
    assert run.sim.flags_of(DISTANCE_WORD) == ()


# ------------------------------------------------------- tampered jobs, by the hundred

POINTS = st.tuples(st.integers(-16, 16), st.integers(-16, 16)).map(lambda p: (p[0] / 4, p[1] / 4))
LASERS = (FILL, LINE, THIRD)


@st.composite
def random_plans(draw) -> CompiledPlan:
    passes = []
    for number in range(draw(st.integers(1, 3))):
        paths = draw(st.lists(st.lists(POINTS, min_size=2, max_size=4), min_size=1, max_size=3))
        passes.append(PlanPass(f"pass {number}", LASERS[number], tuple(map(path_of, paths))))
    return plan_of(*passes, digest="random")


def path_of(points) -> MarkPath:
    return MarkPath(tuple(points))


INTERESTING = st.sampled_from(
    [0, 1, 2, 3, 30, 100, 799, 800, 801, 1638, 2457, 0x7FFF, 0x8000, 0x8001, 0xFFFE, 0xFFFF]
)
LIST_OPCODES = st.one_of(
    st.sampled_from(sorted(op.LIST_MARK)), st.integers(min_value=0x8000, max_value=0x8060)
)
RECORD_CHANGES = ("word", "word", "nudge", "opcode", "drop", "repeat", "swap", "insert", "move")
CHUNK_CHANGES = ("swap chunks", "repeat chunk", "drop chunk")


def tamper(draw, chunks: list[list[tuple[int, ...]]]) -> list[list[tuple[int, ...]]]:
    """One change to a job: a word, an opcode, a command dropped, repeated, swapped,
    inserted or moved (also into another chunk), or a whole chunk swapped, repeated or
    dropped."""
    chunks = [list(commands) for commands in chunks]
    how = draw(st.sampled_from((*RECORD_CHANGES, *CHUNK_CHANGES)))
    which = draw(st.integers(0, len(chunks) - 1))
    if how == "swap chunks":
        other = draw(st.integers(0, len(chunks) - 1))
        chunks[which], chunks[other] = chunks[other], chunks[which]
        return chunks
    if how == "repeat chunk":
        return [*chunks[: which + 1], chunks[which], *chunks[which + 1 :]]
    if how == "drop chunk":
        return [*chunks[:which], *chunks[which + 1 :]] or chunks
    commands = chunks[which]
    if not commands:
        return chunks
    index = draw(st.integers(0, len(commands) - 1))
    record = [*commands[index], 0, 0, 0, 0, 0][:6]
    if how in ("word", "nudge"):
        slot = draw(st.integers(1, 5))
        if how == "nudge":
            value = draw(st.sampled_from([max(record[slot] - 1, 0), min(record[slot] + 1, 0xFFFF)]))
        else:
            value = draw(st.one_of(INTERESTING, st.integers(0, 0xFFFF)))
        record[slot] = value
        commands[index] = tuple(record)
    elif how == "opcode":
        record[0] = draw(LIST_OPCODES)
        commands[index] = tuple(record)
    elif how == "drop":
        del commands[index]
    elif how == "repeat":
        commands.insert(index, commands[index])
    elif how == "swap":
        other = min(index + 1, len(commands) - 1)
        commands[index], commands[other] = commands[other], commands[index]
    elif how == "insert":
        new = (draw(LIST_OPCODES), *(draw(INTERESTING) for _ in range(5)))
        commands.insert(index, new)
    else:  # move, maybe into another chunk
        moved = commands.pop(index)
        target = chunks[draw(st.integers(0, len(chunks) - 1))]
        target.insert(draw(st.integers(0, len(target))), moved)
    return chunks


@st.composite
def tampered_jobs(draw):
    name = draw(st.sampled_from(DIALECTS))
    plan = draw(random_plans())
    station = settings_for(name, max_chunk_s=draw(st.sampled_from([1.0, 0.1])))
    try:
        job = compiler.compile_mark(plan, FIELD, station)
    except PlanError:
        assume(False)
    chunks = [commands_of(chunk) for chunk in job.chunks]
    for _ in range(draw(st.integers(1, 3))):
        chunks = tamper(draw, chunks)
    return station, plan, job_of("mark", name, chunks, plan.digest)


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(tampered_jobs())
def test_no_tampered_job_that_the_verifier_accepts_marks_anything_but_the_plan(tampered):
    station, plan, job = tampered
    try:
        report = verify.verify_mark(job, plan, FIELD, station, LIMITS)
    except PlanError:
        event("refused")
        return

    event("accepted, and run on the simulator")
    run = assert_runs_as_planned(job, station, plan)
    # Every chunk but the job's first (see test_first_jump_of_a_job_cannot_hide_its_travel_
    # time) runs no longer on the controller than the verifier estimated.
    assert max(run.durations[1:], default=0.0) <= report.longest_chunk_seconds + EPS


@st.composite
def tampered_previews(draw):
    name = draw(st.sampled_from(DIALECTS))
    station = settings_for(name)
    preview = compiler.compile_preview(PLAN, FIELD, station, seconds=0.2)
    # Either shape of preview job (corrected 2026-11-19, found in review: since 2026-11-19
    # only the two-list shape was drawn, so jump lists of one chunk were no longer tampered
    # with and run). Two lists: the lead-in and the loop list; the whole-chunk changes then
    # swap, repeat and drop them too. One list: the jump list of before 2026-11-19, which
    # SafeLink still runs for commissioning: the lead-in's jumps and a jump home.
    chunks = [commands_of(chunk) for chunk in preview.chunks]
    if draw(st.sampled_from(["two lists", "one list"])) == "one list":
        last = chunks[0][-1]
        home = dialect.jump((CENTRE, CENTRE), (last[1], last[2]))
        chunks = [[*chunks[0], home]]
        verify.verify_preview(job_of("preview", name, chunks, PLAN.digest), FIELD, station)
    for _ in range(draw(st.integers(1, 3))):
        chunks = tamper(draw, chunks)
    return station, job_of("preview", name, chunks, PLAN.digest)


@settings(max_examples=300, deadline=None)
@given(tampered_previews())
def test_no_tampered_preview_that_the_verifier_accepts_does_more_than_move_the_dot(tampered):
    station, tampered = tampered
    try:
        verify.verify_preview(tampered, FIELD, station)
    except PlanError:
        event("refused")
        return

    event("accepted, and run on the simulator")
    run = run_on_sim(tampered, station)
    assert run.sim.emissions == ()
    assert all(change.value == 0 for change in run.sim.mo_log)
    assert {change.value for change in run.sim.port_log} <= {0, LIGHT}
    assert [flag for flag in run.sim.flags if flag.kind in BAD_FLAGS] == []
    # Added 2026-11-19: run as SafeLink runs them (the first list, then the loop list
    # twice), no accepted list tells the board a false length: each begins where the
    # verifier checked it from. Unconditional since 2026-11-19 (review): after a list that
    # had to be stopped the harness, like SafeLink, sends no further list, so there is no
    # false length to forgive.
    assert run.sim.flags_of(DISTANCE_WORD) == ()
