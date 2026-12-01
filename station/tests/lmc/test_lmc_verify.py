"""Tests for laserstation.lmc.verify, the byte verifier.

The verifier must not share code with the compiler, and neither do these tests. Every job
below is put together by hand, command by command, from the dialect table in the contract
(docs/superpowers/specs/contracts/lmc.md, "dialect.py"), with wire values worked out by
hand from its conversion table. Each rule of the contract's "verify.py" section then gets a
job that keeps it and a job that breaks that rule and nothing else.

The standard field is 128 mm across, so one millimetre is exactly 512 galvo units and every
expected word can be checked in the head: x mm is word 32768 + 512 x.
"""

from __future__ import annotations

import ast
import hashlib
import math
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from laserstation.errors import PlanError
from laserstation.lmc import opcodes as op
from laserstation.lmc import packets, verify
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
FIELD = FieldCalibration(field_size_mm=128.0, swap_xy=False)  # window: 45 mm each way
LIMITS = MarkLimits()
CENTRE = (0x8000, 0x8000)
WINDOW_LOW, WINDOW_HIGH = 9728, 55808  # 32768 - 45 x 512 and 32768 + 45 x 512
LIGHT = 0x0100  # ControllerSettings.red_light_bit is 8
PLAN_DIGEST = "the-plan"

JUMP, MARK = "jump", "mark"

# Speed words in the standard field, cut to a whole count as both references cut them (the
# designer's ruling 7 of 2026-11-16; the contract's table says round, which gave 328 and
# 1311 here). ezcad: mm/s x 512 x 1.28 / 1000 (327.68, 655.36, 1310.72, 1966.08).
# galvoplotter: mm/s x 512 x 1.0 / 1000; the galvoplotter settings of these tests take one
# speed count as 1 ms, as galvoplotter itself does (settings_for).
SPEED = {
    "ezcad": {500: 327, 1000: 655, 2000: 1310, 3000: 1966},
    "galvoplotter": {500: 256, 1000: 512, 2000: 1024, 3000: 1536},
}
TICK_MS = {"ezcad": 1.28, "galvoplotter": 1.0}
"""Milliseconds per speed count in the settings these tests use for each dialect."""


def at(x_mm: float, y_mm: float) -> tuple[int, int]:
    """The wire position of a FIELD point in the standard field."""
    return (0x8000 + round(x_mm * 512), 0x8000 + round(y_mm * 512))


# ------------------------------------------------------------------ building jobs by hand


class Pen:
    """Writes jumps and marks, each with the distance word galvoplotter gives it: the whole
    galvo units from the position before, as int() leaves them."""

    def __init__(self, position: tuple[int, int] = CENTRE) -> None:
        self.position = position

    def moves(self, steps) -> list[tuple[int, ...]]:
        commands = []
        for kind, to in steps:
            opcode = op.listJumpTo if kind == JUMP else op.listMarkTo
            distance = int(math.hypot(to[0] - self.position[0], to[1] - self.position[1]))
            commands.append((opcode, to[0], to[1], 0, min(distance, 0xFFFF)))
            self.position = to
        return commands


OUTLINE = [at(-10, -10), at(10, -10), at(10, 5), at(-10, 5)]


def preview_commands(dialect: str, *, loops: int = 1, extra=()) -> list[tuple[int, ...]]:
    """A jump list of one chunk, centre to centre: a jump to the first corner, then
    ``loops`` times round the outline, then jumps to any ``extra`` positions, and the jump
    home to the centre (the designer's ruling 5 of 2026-11-16). Until 2026-11-19 this was
    also the preview of a plan; since then that is two lists (``lead_in_commands`` and
    ``loop_commands`` below), and this shape is what a commissioning jump list is. The
    verifier holds it to everything it held it to before."""
    steps = [(JUMP, OUTLINE[0])]
    steps += [(JUMP, corner) for _ in range(loops) for corner in [*OUTLINE[1:], OUTLINE[0]]]
    steps += [(JUMP, position) for position in extra]
    steps += [(JUMP, CENTRE)]
    jumps = Pen().moves(steps)
    if dialect == "ezcad":
        return [
            (op.listReadyMark,),
            (op.listJumpSpeed, SPEED["ezcad"][3000]),
            (op.listMarkSpeed, SPEED["ezcad"][3000]),
            (op.listLaserOnDelay, 0, 0),
            (op.listLaserOffDelay, 0),
            (op.listPolygonDelay, 0),
            (op.listJumpDelay, 0),
            *jumps,
        ]
    return [
        (op.listReadyMark,),
        (op.listWritePort, LIGHT),
        (op.listJumpSpeed, SPEED["galvoplotter"][3000]),
        (op.listJumpDelay, 8),
        *jumps,
    ]


@dataclass(frozen=True)
class Chunk:
    """Only what the verifier may look at. The compiler's Chunk carries more."""

    packets: tuple[bytes, ...]


@dataclass(frozen=True)
class Job:
    """Only what the verifier may look at. The compiler's CompiledJob carries more."""

    kind: str
    dialect: str
    chunks: tuple[Chunk, ...]
    digest: str
    plan_digest: str


def digest_of(kind: str, dialect: str, chunks) -> str:
    """The contract's digest: SHA-256 over kind, dialect and every packet byte, in order."""
    sha = hashlib.sha256()
    sha.update(kind.encode())
    sha.update(dialect.encode())
    for chunk in chunks:
        for packet in chunk.packets:
            sha.update(packet)
    return sha.hexdigest()


def job_from_chunks(kind: str, dialect: str, chunks, plan_digest: str = PLAN_DIGEST) -> Job:
    chunks = tuple(chunks)
    return Job(kind, dialect, chunks, digest_of(kind, dialect, chunks), plan_digest)


def job_of(kind: str, dialect: str, chunk_commands, plan_digest: str = PLAN_DIGEST) -> Job:
    """A job whose chunks hold the given command lists, with the digest of its bytes."""
    chunks = [Chunk(packets.build_packets(commands)) for commands in chunk_commands]
    return job_from_chunks(kind, dialect, chunks, plan_digest)


def with_record(job: Job, index: int, command, *, chunk: int = 0, packet: int = 0) -> Job:
    """The same job with one 12-byte record overwritten and the digest brought up to date.
    This can place what build_packets refuses to, such as a single command's opcode."""
    record = packets.encode_command(*command)
    chunks = list(job.chunks)
    packs = list(chunks[chunk].packets)
    packs[packet] = packs[packet][: index * 12] + record + packs[packet][(index + 1) * 12 :]
    chunks[chunk] = Chunk(tuple(packs))
    return job_from_chunks(job.kind, job.dialect, chunks, job.plan_digest)


def find(commands, opcode: int, nth: int = 0) -> int:
    """The index of the nth command with this opcode."""
    return [index for index, command in enumerate(commands) if command[0] == opcode][nth]


def without(commands, index: int) -> list[tuple[int, ...]]:
    return [*commands[:index], *commands[index + 1 :]]


def swapped(commands, index: int, command) -> list[tuple[int, ...]]:
    return [*commands[:index], command, *commands[index + 1 :]]


def inserted(commands, index: int, *new) -> list[tuple[int, ...]]:
    return [*commands[:index], *new, *commands[index:]]


def filled(commands, count: int = 256) -> list[tuple[int, ...]]:
    """The commands followed by waits of 10 microseconds until there are ``count``."""
    return [*commands, *[(op.listDelayTime, 1)] * (count - len(commands))]


def settings_for(dialect: str, **changes) -> ControllerSettings:
    """The default settings in a dialect. The galvoplotter dialect gets a speed tick of
    1 ms, which is what galvoplotter itself assumes: its speed words are then
    galvoplotter's own (SPEED above)."""
    values = {"dialect": dialect, "speed_tick_ms": TICK_MS.get(dialect, 1.28)}
    values.update(changes)
    return ControllerSettings(**values)


def check_preview(dialect: str, commands, **changes) -> verify.VerifyReport:
    job = job_of("preview", dialect, [commands])
    return verify.verify_preview(job, FIELD, settings_for(dialect, **changes))


# ------------------------------------------------------------- the plan and its mark job


def pass_of(name: str, power_pct: float, speed_mm_s: float, khz: float, *paths) -> PlanPass:
    params = LaserParams(power_pct=power_pct, speed_mm_s=speed_mm_s, frequency_khz=khz)
    return PlanPass(name, params, tuple(MarkPath(tuple(points)) for points in paths))


def plan_of(*passes: PlanPass, digest: str = PLAN_DIGEST) -> CompiledPlan:
    return CompiledPlan(
        job_id="job-1",
        attempt=1,
        material="gold",
        passes=tuple(passes),
        preview=((-10.0, -10.0), (10.0, -10.0), (10.0, 5.0), (-10.0, 5.0)),
        bounds_mm=(-10.0, -10.0, 10.0, 5.0),
        mark_length_mm=0.0,
        jump_length_mm=0.0,
        est_seconds=0.0,
        digest=digest,
    )


# Two fill lines at 40 % power, 1000 mm/s and 40 kHz, then an L-shaped outline of two
# segments at 60 %, 500 mm/s and 50 kHz.
PASS_A = pass_of(
    "fill", 40.0, 1000.0, 40.0, [(-10.0, -10.0), (10.0, -10.0)], [(10.0, -9.0), (-10.0, -9.0)]
)
PASS_B = pass_of("outline", 60.0, 500.0, 50.0, [(-5.0, -5.0), (5.0, -5.0), (5.0, 5.0)])
PLAN = plan_of(PASS_A, PASS_B)

STEPS_A = [(JUMP, at(-10, -10)), (MARK, at(10, -10)), (JUMP, at(10, -9)), (MARK, at(-10, -9))]
STEPS_B = [(JUMP, at(-5, -5)), (MARK, at(5, -5)), (MARK, at(5, 5))]

# The same four lines as wire positions, written out: what a correct job marks, in order.
PLAN_LINES = [
    ((27648, 27648), (37888, 27648)),
    ((37888, 28160), (27648, 28160)),
    ((30208, 30208), (35328, 30208)),
    ((35328, 30208), (35328, 35328)),
]


def laser_a(dialect: str) -> tuple[int, int, int]:
    """Pass A on the wire: power 40 x 4095 / 100, period 20000 / 40, and its speed."""
    return (1638, 500, SPEED[dialect][1000])


def laser_b(dialect: str) -> tuple[int, int, int]:
    """Pass B on the wire: power 60 x 4095 / 100, period 20000 / 50, and its speed."""
    return (2457, 400, SPEED[dialect][500])


def mark_chunk(dialect: str, pen: Pen, laser, steps, *, last: bool = False, jump_speed=None):
    """One mark chunk as the contract's dialect table lists it, for the default controller
    settings, with the changes the designer ruled on 2026-11-16 and owner rulings on
    2026-11-18. ``steps`` begins with the jump to the first point.

    Ruling 1: the galvoplotter chunk opens and closes the oscillator inside its list. It
    begins with listFiberOpenMO(1) in front of its opening wait, where the table first had
    the link send Fiber_SetMo(1) before the upload.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): the ezcad chunk holds no
    listFiberOpenMO at all. The host opens the oscillator with Fiber_SetMo(1) as the last
    write before the chunk's ExecuteList and closes it once the chunk has ended, so the
    chunk's second command, right after listReadyMark, is the open-oscillator wait, as
    EZCAD2 sends it on this B4. Until then the chunk opened the oscillator after its first
    jump and closed it after its end delay.

    Ruling 5: every chunk begins with the beam at the centre and ends with a jump back to
    it, not only the last chunk of an ezcad job. ``last`` no longer changes anything.
    """
    assert pen.position == CENTRE, "every chunk begins at the centre"
    power, period, mark_speed = laser
    jump_speed = SPEED[dialect][2000] if jump_speed is None else jump_speed
    if dialect == "ezcad":
        return [
            (op.listReadyMark,),
            (op.listDelayTime, 800),  # the open-oscillator wait, 8 ms
            (op.listQSwitchPeriod, period),
            (op.listMarkCurrent, power),
            (op.listJumpSpeed, jump_speed),
            (op.listMarkSpeed, mark_speed),
            (op.listLaserOnDelay, 100, 0),
            (op.listLaserOffDelay, 100),
            (op.listPolygonDelay, 10),  # 100 microseconds, in tens
            (op.listJumpDelay, 8),
            *pen.moves(steps),
            (op.listDelayTime, 30),  # the end delay, 300 microseconds
            *pen.moves([(JUMP, CENTRE)]),
        ]
    return [
        (op.listReadyMark,),
        (op.listFiberOpenMO, 1),
        (op.listDelayTime, 800),
        (op.listWritePort, 0x0001),
        (op.listJumpSpeed, jump_speed),
        (op.listMarkCurrent, power),
        (op.listQSwitchPeriod, period),
        (op.listMarkSpeed, mark_speed),
        (op.listLaserOnDelay, 100, 0),
        (op.listLaserOffDelay, 100),
        (op.listPolygonDelay, 100, 0),  # raw microseconds and a sign word
        (op.listJumpDelay, 8),
        *pen.moves(steps),
        (op.listDelayTime, 30),
        (op.listFiberOpenMO, 0),
        *pen.moves([(JUMP, CENTRE)]),
    ]


def mark_chunks(dialect: str, steps_a=STEPS_A, steps_b=STEPS_B) -> list[list[tuple[int, ...]]]:
    """The mark job for PLAN: one chunk for each pass."""
    pen = Pen()
    return [
        mark_chunk(dialect, pen, laser_a(dialect), steps_a),
        mark_chunk(dialect, pen, laser_b(dialect), steps_b, last=True),
    ]


def check_mark(
    dialect: str, chunks, *, plan=PLAN, field=FIELD, limits=LIMITS, **changes
) -> verify.VerifyReport:
    job = job_of("mark", dialect, chunks, plan.digest)
    return verify.verify_mark(job, plan, field, settings_for(dialect, **changes), limits)


def refused(match: str):
    return pytest.raises(PlanError, match=match)


# ================================================================================ preview


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_from_the_dialect_table_is_accepted(dialect):
    report = check_preview(dialect, preview_commands(dialect))

    # Six jumps: to the first corner, four round the outline, and home (ruling 5).
    assert (report.chunks, report.marks, report.jumps) == (1, 0, 6)
    assert report.commands == {"ezcad": 13, "galvoplotter": 10}[dialect]
    # x runs from -10 to 10 mm and y from -10 to 5 mm
    assert report.bounds_words == (27648, 27648, 37888, 35328)


def test_preview_time_is_distance_over_jump_speed_in_the_ezcad_unit():
    report = check_preview("ezcad", preview_commands("ezcad"))

    # 7240.77 units out from the centre, where every list begins (the word says 7240; the
    # true length is what is timed), then 10240 + 7680 + 10240 + 7680 round the outline,
    # and 7240.77 home again: 50321.5 units at 1966 units per 1.28 ms. The jump delay is 0.
    units = 35840 + 2 * math.hypot(5120, 5120)
    assert report.est_seconds == pytest.approx(units * 1.28 / 1966 / 1000, abs=1e-9)
    assert report.est_seconds == pytest.approx(0.0327628, abs=1e-6)
    assert report.longest_chunk_seconds == report.est_seconds


def test_preview_time_counts_its_waits():
    plain = check_preview("ezcad", preview_commands("ezcad"))
    waiting = [*preview_commands("ezcad"), (op.listDelayTime, 500)]  # 5 ms

    assert check_preview("ezcad", waiting).est_seconds == pytest.approx(
        plain.est_seconds + 0.005, abs=1e-12
    )


def test_preview_time_in_the_galvoplotter_dialect_adds_the_jump_delay():
    report = check_preview("galvoplotter", preview_commands("galvoplotter"))

    # 50321.5 units at a speed word of 1536, and six jumps each followed by a jump delay of
    # 8 counts of 10 microseconds. One count is the measured tick: 1 ms in these settings,
    # and 1.28 ms on a board measured at that. (Until 2026-11-16 the dialect made its speed
    # words for 1 ms whatever the settings said, and only the time took the measured tick.)
    units = 35840 + 2 * math.hypot(5120, 5120)
    assert report.est_seconds == pytest.approx(units / 1536 / 1000 + 6 * 0.00008, abs=1e-9)
    slower = check_preview("galvoplotter", preview_commands("galvoplotter"), speed_tick_ms=1.28)
    assert slower.est_seconds == pytest.approx(units * 1.28 / 1536 / 1000 + 6 * 0.00008, abs=1e-9)


def test_preview_need_not_set_a_jump_delay_and_then_none_is_counted():
    commands = preview_commands("galvoplotter")
    bare = without(commands, find(commands, op.listJumpDelay))

    units = 35840 + 2 * math.hypot(5120, 5120)
    assert check_preview("galvoplotter", bare).est_seconds == pytest.approx(
        units / 1536 / 1000, abs=1e-9
    )


# ------------------------------------------------- exactly one chunk of exactly one packet


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_that_fills_most_of_one_packet_is_accepted(dialect):
    commands = preview_commands(dialect, loops=60)
    assert len(commands) < 256

    assert check_preview(dialect, commands).jumps == 242  # out, 60 loops of 4, and home


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_of_two_packets_is_refused(dialect):
    commands = preview_commands(dialect, loops=70)
    assert len(packets.build_packets(commands)) == 2

    with refused("preview job has 2 packets"):
        check_preview(dialect, commands)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_of_three_chunks_is_refused(dialect):
    # Until 2026-11-19 this was "two chunks is refused": a preview was one list. Since then
    # it may be two, the lead-in and the loop list (owner requirement that the red box
    # stays on the outline), and never more.
    commands = preview_commands(dialect)
    job = job_of("preview", dialect, [commands, commands, commands])

    with refused("preview job has 3 chunks"):
        verify.verify_preview(job, FIELD, settings_for(dialect))
    with refused("preview job has 3 chunks"):
        verify.verify_preview_list(job, 0, CENTRE, FIELD, settings_for(dialect))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_two_chunks_of_two_packets_each_are_refused(dialect):
    long = preview_commands(dialect, loops=70)
    job = job_of("preview", dialect, [preview_commands(dialect), long])

    with refused("Chunk 1 of the preview job has 2 packets"):
        verify.verify_preview(job, FIELD, settings_for(dialect))


def test_preview_of_no_chunks_is_refused():
    job = job_of("preview", "ezcad", [])

    with refused("preview job has 0 chunks"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"))


# -------------------------------------------------------- every opcode is in LIST_PREVIEW


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "command",
    [
        (op.listMarkTo, 37888, 27648, 0, 10240),
        (op.listMarkCurrent, 1638),
        (op.listQSwitchPeriod, 500),
        (op.listFiberOpenMO, 1),
        (op.listFiberOpenMO, 0),
    ],
)
def test_mark_command_inside_a_preview_is_refused(dialect, command):
    commands = preview_commands(dialect)
    index = len(commands) - 2

    with refused(f"Chunk 0, command {index} .* is not allowed in a preview"):
        check_preview(dialect, swapped(commands, index, command))


@pytest.mark.parametrize(
    "command",
    [
        (op.listLaserOnPoint, 100),
        (op.listWaitForInput, 0x8000, 0),
        (op.listFlyWaitInput,),
        (op.listDirectLaserSwitch,),
        (op.listChangeMarkCount, 1, 1),
    ],
)
def test_never_opcode_inside_a_preview_is_refused(command):
    commands = inserted(preview_commands("ezcad"), 7, command)

    with refused("Chunk 0, command 7 .* never sends"):
        check_preview("ezcad", commands)


@pytest.mark.parametrize("opcode", [0x8000, 0x8099, 0xFFFF])
def test_unknown_opcode_inside_a_preview_is_refused(opcode):
    commands = inserted(preview_commands("ezcad"), 7, (opcode, 1, 2, 3, 4, 5))

    with refused("Chunk 0, command 7 .* does not know"):
        check_preview("ezcad", commands)


@pytest.mark.parametrize(
    ("command", "why"),
    [
        ((op.Fiber_SetMo, 1), "is not allowed in a preview"),
        ((op.WritePort, 0), "is not allowed in a preview"),
        ((op.LaserSignalOn,), "never sends"),
        ((0x0001,), "does not know"),
    ],
)
def test_single_command_inside_a_preview_packet_is_refused(command, why):
    job = with_record(job_of("preview", "ezcad", [preview_commands("ezcad")]), 8, command)

    with refused(f"Chunk 0, command 8 .* {why}"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"))


# -------------------------------------- no listWritePort value other than 0 or the light bit


@pytest.mark.parametrize("value", [0, LIGHT])
def test_preview_may_write_zero_or_the_light_bit_to_the_port(value):
    commands = swapped(preview_commands("galvoplotter"), 1, (op.listWritePort, value))

    assert check_preview("galvoplotter", commands).jumps == 6


@pytest.mark.parametrize("value", [0x0001, 0x0101, 0x0200, 0x0010, 0xFFFF])
def test_preview_writing_any_other_port_value_is_refused(value):
    commands = swapped(preview_commands("galvoplotter"), 1, (op.listWritePort, value))

    with refused("Chunk 0, command 1 .listWritePort. .* light"):
        check_preview("galvoplotter", commands)


@pytest.mark.parametrize("bit", [-1, 0, 16, 8.0, True, None])
def test_red_light_bit_that_is_not_a_bit_number_is_refused(bit):
    # Bit 0 is never the pointer (the verifier attacker's defect V8): galvoplotter raises it
    # to mark, and nobody knows what it drives on a B4. dialect.light_word refuses it too.
    with refused("controller settings are not usable"):
        check_preview("galvoplotter", preview_commands("galvoplotter"), red_light_bit=bit)


def test_the_light_bit_comes_from_the_settings():
    with_bit_4 = swapped(preview_commands("galvoplotter"), 1, (op.listWritePort, 0x0010))

    assert check_preview("galvoplotter", with_bit_4, red_light_bit=4).jumps == 6
    with refused("Chunk 0, command 1 .listWritePort. .* light"):
        check_preview("galvoplotter", preview_commands("galvoplotter"), red_light_bit=4)


# ------------------------------------------- every listJumpTo lies inside the field window


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "edge",
    [(WINDOW_HIGH, 0x8000), (WINDOW_LOW, 0x8000), (0x8000, WINDOW_HIGH), (0x8000, WINDOW_LOW)],
)
def test_preview_jump_to_the_edge_of_the_window_is_accepted(dialect, edge):
    report = check_preview(dialect, preview_commands(dialect, extra=[edge]))

    assert report.jumps == 7


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "outside",
    [
        (WINDOW_HIGH + 1, 0x8000),
        (WINDOW_LOW - 1, 0x8000),
        (0x8000, WINDOW_HIGH + 1),
        (0x8000, WINDOW_LOW - 1),
    ],
)
def test_preview_jump_one_unit_outside_the_window_is_refused(dialect, outside):
    commands = preview_commands(dialect, extra=[outside])
    at_fault = len(commands) - 2  # the last command is the jump home

    with refused(f"Chunk 0, command {at_fault} .listJumpTo. .* outside the field window"):
        check_preview(dialect, commands)


# ------------------------------------------------------ the first command is listReadyMark


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_that_does_not_start_with_ready_mark_is_refused(dialect):
    with refused("Chunk 0, command 0 .* listReadyMark"):
        check_preview(dialect, preview_commands(dialect)[1:])


def test_preview_with_a_second_ready_mark_is_refused():
    commands = inserted(preview_commands("ezcad"), 9, (op.listReadyMark,))

    with refused("Chunk 0, command 9 .listReadyMark. .* first"):
        check_preview("ezcad", commands)


# ------------------------------------------------------------------ padding only at the end


def test_end_of_list_in_the_middle_of_a_preview_is_refused():
    commands = inserted(preview_commands("ezcad"), 9, (op.listEndOfList,))

    with refused("Chunk 0, command 10 .listJumpTo. comes after the end of the list"):
        check_preview("ezcad", commands)


def test_padding_that_carries_a_value_is_refused():
    commands = preview_commands("ezcad")
    job = with_record(job_of("preview", "ezcad", [commands]), 200, (op.listEndOfList, 0, 0, 7))

    with refused("Chunk 0, command 200 .listEndOfList. .* padding"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"))


def test_preview_packet_without_an_end_of_list_is_refused():
    commands = filled(preview_commands("ezcad"))
    full_packet = packets.build_packets(commands)[0]
    job = job_from_chunks("preview", "ezcad", [Chunk((full_packet,))])

    with refused("Chunk 0 .* listEndOfList"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"))


# ------------------------------------------------------------ the digest matches the bytes


def test_preview_whose_digest_is_not_of_its_bytes_is_refused():
    job = job_of("preview", "ezcad", [preview_commands("ezcad")])

    with refused("digest"):
        verify.verify_preview(replace(job, digest="0" * 64), FIELD, settings_for("ezcad"))


def test_preview_with_one_changed_byte_is_refused_by_its_digest():
    job = job_of("preview", "ezcad", [preview_commands("ezcad")])
    packet = job.chunks[0].packets[0]
    changed = packet[:100] + bytes([packet[100] ^ 0x01]) + packet[101:]

    with refused("digest"):
        verify.verify_preview(
            replace(job, chunks=(Chunk((changed,)),)), FIELD, settings_for("ezcad")
        )


def test_the_digest_covers_the_kind_and_the_dialect():
    job = job_of("preview", "ezcad", [preview_commands("ezcad")])
    as_mark = digest_of("mark", "ezcad", job.chunks)
    as_galvoplotter = digest_of("preview", "galvoplotter", job.chunks)

    for wrong in (as_mark, as_galvoplotter, job.digest.upper()):
        with refused("digest"):
            verify.verify_preview(replace(job, digest=wrong), FIELD, settings_for("ezcad"))


# ---------------------------------------------------------- the job is what it says it is


def test_mark_job_given_as_a_preview_is_refused():
    job = job_of("mark", "ezcad", [preview_commands("ezcad")])

    with refused("not a preview job"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"))


@pytest.mark.parametrize(("job_dialect", "station_dialect"), [DIALECTS, DIALECTS[::-1]])
def test_preview_in_another_dialect_than_the_station_speaks_is_refused(
    job_dialect, station_dialect
):
    job = job_of("preview", job_dialect, [preview_commands(job_dialect)])

    with refused("dialect"):
        verify.verify_preview(job, FIELD, settings_for(station_dialect))


def test_preview_in_an_unknown_dialect_is_refused():
    job = job_of("preview", "balor", [preview_commands("ezcad")])

    with refused("dialect"):
        verify.verify_preview(job, FIELD, settings_for("balor"))


# ----------------------------------------------------------------- shape of the job object


def test_packet_that_could_change_after_the_check_is_refused():
    packet = packets.build_packets(preview_commands("ezcad"))[0]
    job = job_from_chunks("preview", "ezcad", [Chunk((bytearray(packet),))])

    with refused("3072 bytes"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"))


@pytest.mark.parametrize("size", [0, 12, 3071, 3073, 6144])
def test_packet_of_the_wrong_size_is_refused(size):
    packet = (packets.build_packets(preview_commands("ezcad"))[0] * 2)[:size]
    job = job_from_chunks("preview", "ezcad", [Chunk((packet,))])

    with refused("3072 bytes"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"))


def test_chunks_and_packets_must_be_tuples():
    packet = packets.build_packets(preview_commands("ezcad"))[0]
    listed_packets = job_from_chunks("preview", "ezcad", [Chunk([packet])])
    listed_chunks = replace(listed_packets, chunks=[Chunk((packet,))])

    with refused("tuple"):
        verify.verify_preview(listed_packets, FIELD, settings_for("ezcad"))
    with refused("tuple"):
        verify.verify_preview(listed_chunks, FIELD, settings_for("ezcad"))


# ------------------------------------------- rules the verifier adds so that it can be sure


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_jump_before_the_list_sets_its_jump_speed_is_refused(dialect):
    commands = preview_commands(dialect)
    slow = without(commands, find(commands, op.listJumpSpeed))

    with refused("listJumpTo. .* listJumpSpeed"):
        check_preview(dialect, slow)


@pytest.mark.parametrize("opcode", [op.listJumpSpeed, op.listMarkSpeed])
def test_speed_of_zero_is_refused(opcode):
    commands = preview_commands("ezcad")
    index = find(commands, opcode)

    with refused(f"Chunk 0, command {index} .* speed of 0"):
        check_preview("ezcad", swapped(commands, index, (opcode, 0)))


def test_preview_without_a_jump_is_refused():
    with refused("no jump"):
        check_preview("ezcad", preview_commands("ezcad")[:7])


@pytest.mark.parametrize(
    "command",
    [
        (op.listReadyMark, 1),
        (op.listJumpSpeed, 1966, 1),
        (op.listMarkSpeed, 1966, 0, 0, 0, 1),
        (op.listLaserOffDelay, 0, 0x8000),
        (op.listJumpDelay, 0, 1),
        (op.listDelayTime, 5, 0, 1),
        (op.listWritePort, 0, 1),
    ],
)
def test_value_in_a_word_the_command_does_not_use_is_refused(command):
    commands = preview_commands("ezcad")
    index = 0 if command[0] == op.listReadyMark else 7

    with refused(f"Chunk 0, command {index} .* must be 0"):
        check_preview("ezcad", swapped(commands, index, command))


@pytest.mark.parametrize("word", [3, 5])
def test_jump_with_a_value_in_its_angle_or_last_word_is_refused(word):
    commands = preview_commands("ezcad")
    jump = [*commands[9], 0]  # opcode, two positions, angle, length, last word
    jump[word] = 1

    with refused("Chunk 0, command 9 .listJumpTo. .* must be 0"):
        check_preview("ezcad", swapped(commands, 9, tuple(jump)))


@pytest.mark.parametrize("error", [-3, -1, 0, 1, 3])
def test_jump_length_word_within_three_units_of_the_true_length_is_accepted(error):
    commands = preview_commands("ezcad")
    opcode, first, second, angle, length = commands[9]
    assert length == 7680  # from (10, -10) mm straight to (10, 5) mm

    report = check_preview(
        "ezcad", swapped(commands, 9, (opcode, first, second, angle, length + error))
    )

    assert report.jumps == 6


@pytest.mark.parametrize("error", [-400, -4, 4, 400])
def test_jump_length_word_that_is_not_the_true_length_is_refused(error):
    commands = preview_commands("ezcad")
    opcode, first, second, angle, length = commands[9]

    with refused("Chunk 0, command 9 .listJumpTo. .* length"):
        check_preview("ezcad", swapped(commands, 9, (opcode, first, second, angle, length + error)))


def test_length_word_of_a_move_longer_than_a_word_can_say_is_all_ones():
    # With a window of 60 mm each way, corner to corner is 61440 x 1.414 = 86889 units.
    wide = replace(FIELD, window_mm=(-60.0, -60.0, 60.0, 60.0))
    to_one_corner = preview_commands("ezcad", extra=[(2048, 2048)])
    and_across = preview_commands("ezcad", extra=[(2048, 2048), (63488, 63488)])
    across_at = len(and_across) - 2  # the last command is the jump home
    assert and_across[across_at][4] == 0xFFFF
    too_short = swapped(and_across, across_at, (*and_across[across_at][:4], 0xFFFF - 4))

    def check(commands):
        job = job_of("preview", "ezcad", [commands])
        return verify.verify_preview(job, wide, settings_for("ezcad"))

    # The two corners are equally far from the centre, so the two jumps home take the same
    # time, and the difference between the two lists is the jump across alone.
    across = check(and_across).est_seconds - check(to_one_corner).est_seconds
    assert across == pytest.approx(math.hypot(61440, 61440) * 1.28 / 1966 / 1000, abs=1e-9)
    with refused("listJumpTo. .* length"):
        check(too_short)


def test_time_uses_the_longer_of_the_length_word_and_the_true_length():
    plain = check_preview("ezcad", preview_commands("ezcad"))
    commands = preview_commands("ezcad")
    opcode, first, second, angle, length = commands[9]
    longer = swapped(commands, 9, (opcode, first, second, angle, length + 3))
    shorter = swapped(commands, 9, (opcode, first, second, angle, length - 3))

    assert check_preview("ezcad", longer).est_seconds == pytest.approx(
        plain.est_seconds + 3 * 1.28 / 1966 / 1000, abs=1e-12
    )
    assert check_preview("ezcad", shorter).est_seconds == pytest.approx(
        plain.est_seconds, abs=1e-12
    )


# ============================================================================== mark jobs
#
# Where the commands of the standard job sit, for the tests that reach in by index
# (rewritten 2026-11-18, when the ezcad chunk lost its two listFiberOpenMO and took the
# open-oscillator wait to its head; the galvoplotter lines were still from before rulings
# 1 and 5 of 2026-11-16, and only this comment changed for them):
#
#   ezcad chunk 0         0 ReadyMark, 1 wait 800, 2-9 settings, 10 jump, 11 mark, 12 jump,
#                         13 mark, 14 wait 30, 15 jump to the centre
#   ezcad chunk 1         the same to 10, then 11 mark, 12 mark, 13 wait 30, 14 jump to the
#                         centre
#   galvoplotter chunk 0  0 ReadyMark, 1 MO on, 2 wait 800, 3 WritePort, 4-11 settings,
#                         12 jump, 13 mark, 14 jump, 15 mark, 16 wait 30, 17 MO off, 18 jump
#                         to the centre
#   galvoplotter chunk 1  the same to 12, then 13 mark, 14 mark, 15 wait 30, 16 MO off,
#                         17 jump to the centre


@pytest.mark.parametrize("dialect", DIALECTS)
def test_mark_job_from_the_dialect_table_is_accepted(dialect):
    report = check_mark(dialect, mark_chunks(dialect))

    assert (report.chunks, report.marks) == (2, 4)
    # Every chunk ends with a jump to the centre (ruling 5): three jumps in the first
    # chunk and two in the second, in both dialects. Changed 2026-11-18 (the oscillator,
    # EZCAD2's way): the ezcad job has 31 commands, 16 and 15, where it had 35. Each chunk
    # lost its listFiberOpenMO(1) and listFiberOpenMO(0); the host switches the oscillator.
    # Still an exact count.
    assert report.jumps == 5
    assert report.commands == {"ezcad": 31, "galvoplotter": 37}[dialect]
    assert report.bounds_words == (27648, 27648, 37888, 35328)


PASS_L = pass_of("corner", 40.0, 1000.0, 40.0, [(10.0, 0.0), (10.0, 10.0), (0.0, 10.0)])
STEPS_L = [(JUMP, at(10, 0)), (MARK, at(10, 10)), (MARK, at(0, 10))]


def test_time_of_an_ezcad_chunk_is_the_contracts_estimate():
    chunk = mark_chunk("ezcad", Pen(), laser_a("ezcad"), STEPS_L, last=True)

    report = check_mark("ezcad", [chunk], plan=plan_of(PASS_L))

    # Every move is 5120 units long. Two jumps, out from the centre and back, at 1310
    # units per 1.28 ms, each with a jump delay of 80 us. Two marks at 655 units per
    # 1.28 ms, each with 100 us of laser-on and 100 us of laser-off delay. Waits of 8 ms
    # and 300 us.
    jumps = 2 * (5120 * 1.28 / 1310 / 1000 + 0.00008)
    marks = 2 * (5120 * 1.28 / 655 / 1000 + 0.0002)
    assert report.est_seconds == pytest.approx(jumps + marks + 0.0083, abs=1e-9)
    assert report.est_seconds == pytest.approx(0.0388765, abs=1e-6)
    assert report.longest_chunk_seconds == report.est_seconds


def test_time_of_a_galvoplotter_chunk_is_the_contracts_estimate():
    chunk = mark_chunk("galvoplotter", Pen(), laser_a("galvoplotter"), STEPS_L)

    report = check_mark("galvoplotter", [chunk], plan=plan_of(PASS_L))

    # An 8 ms wait. Two jumps of 5120 units, out from the centre and back, at a speed word
    # of 1024, each with its 80 us delay. Two marks of 5120 units at a speed word of 512,
    # each with 200 us of delays. 300 us to end. One speed count takes the measured tick,
    # which these settings give as 1 ms, the tick the speed words were made for: a jump
    # travels for 5 ms and a mark for 10. (On 2026-11-15 this held 6.4 and 12.8 ms: the
    # words were made for 1 ms whatever the settings said, and timed at the default
    # 1.28 ms. The dialect now makes its speed words at the measured tick, so words made
    # for another tick are refused.)
    assert report.est_seconds == pytest.approx(0.008 + 2 * 0.00508 + 2 * 0.0102 + 0.0003, abs=1e-9)
    with refused("Chunk 0, command 4 .listJumpSpeed. carries"):
        check_mark("galvoplotter", [chunk], plan=plan_of(PASS_L), speed_tick_ms=1.28)


def test_job_time_is_the_sum_of_its_chunks_and_the_longest_chunk_is_reported():
    report = check_mark("galvoplotter", mark_chunks("galvoplotter"))

    tick = 1.0  # ms per speed count: the measured tick these galvoplotter settings give
    # Chunk 0: 8 ms; a jump of 7240.77 units from the centre, where every list begins (its
    # length word says 7240), at a speed word of 1024 and 80 us; two marks of 10240 units
    # at 512 and 200 us each; a jump of 512 units and 80 us; 300 us; and the jump home from
    # (-10, -9) mm and 80 us.
    chunk_0 = (
        0.008
        + (math.hypot(5120, 5120) * tick / 1024 / 1000 + 0.00008)
        + 2 * (10240 * tick / 512 / 1000 + 0.0002)
        + (512 * tick / 1024 / 1000 + 0.00008)
        + 0.0003
        + (math.hypot(5120, 4608) * tick / 1024 / 1000 + 0.00008)
    )
    # Chunk 1: 8 ms; a jump from the centre to (-5, -5) mm and 80 us; two marks of 5120
    # units at 256 and 200 us each; 300 us; the jump home from (5, 5) mm and 80 us.
    chunk_1 = (
        0.008
        + (math.hypot(2560, 2560) * tick / 1024 / 1000 + 0.00008)
        + 2 * (5120 * tick / 256 / 1000 + 0.0002)
        + 0.0003
        + (math.hypot(2560, 2560) * tick / 1024 / 1000 + 0.00008)
    )
    assert report.longest_chunk_seconds == pytest.approx(chunk_0, abs=1e-9)
    assert report.longest_chunk_seconds == pytest.approx(0.063238, abs=1e-6)
    assert report.est_seconds == pytest.approx(chunk_0 + chunk_1, abs=1e-9)
    assert report.est_seconds == pytest.approx(0.119169, abs=1e-6)


def test_lead_in_times_are_reported_for_the_link():
    # SafeLink needs two times from the verifier. The time from the start of the first
    # chunk to its first mark, to hold first light to half a second after the permit. And
    # the longest time from a chunk's start to its oscillator-on, to know when a running
    # chunk has its one oscillator-on behind it.
    #
    # ezcad: the 8 ms wait, then the jump from the centre to (-10, -10) mm, 7240.77 units
    # at 1310 units per 1.28 ms with its 80 us delay. galvoplotter: the oscillator-on
    # stands first, then the wait, then the jump at 1024 units per ms.
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the host opens the
    # oscillator before the chunk runs, so the time to the chunk's own oscillator-on is 0,
    # exactly, where it was the first jump's time, about 7.2 ms. The lead-in is the same
    # sum as before, the wait now first and the jump after it. Both are still exact values.
    far = math.hypot(5120, 5120)
    ezcad = check_mark("ezcad", mark_chunks("ezcad"))
    galvoplotter = check_mark("galvoplotter", mark_chunks("galvoplotter"))
    assert ezcad.oscillator_on_by_seconds == 0.0
    assert ezcad.lead_in_seconds == pytest.approx(0.008 + far * 1.28 / 1310 / 1000 + 0.00008)
    assert galvoplotter.oscillator_on_by_seconds == 0.0
    assert galvoplotter.lead_in_seconds == pytest.approx(0.008 + far / 1024 / 1000 + 0.00008)
    preview = check_preview("ezcad", preview_commands("ezcad"))
    assert (preview.lead_in_seconds, preview.oscillator_on_by_seconds) == (0.0, 0.0)


# ----------------------------------------------------------- every opcode is in LIST_MARK


@pytest.mark.parametrize("opcode", sorted(set(op.NAMES) - op.LIST_MARK))
def test_every_known_opcode_outside_the_mark_set_is_refused_in_a_mark_chunk(opcode):
    job = with_record(job_of("mark", "ezcad", mark_chunks("ezcad")), 12, (opcode,), chunk=1)

    with refused(r"Chunk 1, command 12 .* (never sends|is not allowed in a mark list)"):
        verify.verify_mark(job, PLAN, FIELD, settings_for("ezcad"), LIMITS)


@pytest.mark.parametrize("opcode", sorted(set(op.NAMES) - op.LIST_PREVIEW))
def test_every_known_opcode_outside_the_preview_set_is_refused_in_a_preview(opcode):
    job = with_record(job_of("preview", "ezcad", [preview_commands("ezcad")]), 8, (opcode,))

    with refused(r"Chunk 0, command 8 .* (never sends|is not allowed in a preview list)"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"))


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("opcode", sorted(code for code in op.NEVER if code >= 0x8000))
def test_never_list_opcode_in_a_mark_chunk_is_refused(dialect, opcode):
    chunks = mark_chunks(dialect)
    chunks[1] = inserted(chunks[1], 12, (opcode, 1))

    with refused("Chunk 1, command 12 .* never sends"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("opcode", [0x8000, 0x8009, 0x8052, 0xFFFF])
def test_unknown_opcode_in_a_mark_chunk_is_refused(dialect, opcode):
    chunks = mark_chunks(dialect)
    chunks[0] = inserted(chunks[0], 12, (opcode,))

    with refused("Chunk 0, command 12 .* does not know"):
        check_mark(dialect, chunks)


# ------------------------------------------------------ the first command is listReadyMark


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_that_does_not_start_with_ready_mark_is_refused(dialect):
    chunks = mark_chunks(dialect)
    chunks[1] = chunks[1][1:]

    with refused("Chunk 1, command 0 .* listReadyMark"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_with_a_second_ready_mark_is_refused(dialect):
    chunks = mark_chunks(dialect)
    chunks[0] = inserted(chunks[0], 12, (op.listReadyMark,))

    with refused("Chunk 0, command 12 .listReadyMark. .* first"):
        check_mark(dialect, chunks)


# ---------------------------------- padding only at the end of the chunk's last packet

# A zigzag of 299 short marks: more than one packet of commands in a single chunk.
ZIGZAG = [(0x8000 - 3840 + 26 * i, 0x8000 + 26 * (i % 2)) for i in range(300)]
PASS_Z = pass_of(
    "zigzag",
    40.0,
    1000.0,
    40.0,
    [((first - 0x8000) / 512, (second - 0x8000) / 512) for first, second in ZIGZAG],
)
STEPS_Z = [(JUMP, ZIGZAG[0]), *[(MARK, position) for position in ZIGZAG[1:]]]


def zigzag_chunk(dialect: str) -> list[tuple[int, ...]]:
    return mark_chunk(dialect, Pen(), laser_a(dialect), STEPS_Z, last=True)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_of_two_packets_is_accepted(dialect):
    chunk = zigzag_chunk(dialect)
    assert len(packets.build_packets(chunk)) == 2

    report = check_mark(dialect, [chunk], plan=plan_of(PASS_Z))

    assert (report.chunks, report.marks, report.commands) == (1, 299, len(chunk))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_of_more_packets_than_max_chunk_packets_is_refused(dialect):
    chunk = zigzag_chunk(dialect)

    assert check_mark(dialect, [chunk], plan=plan_of(PASS_Z), max_chunk_packets=2).chunks == 1
    with refused("Chunk 0 of the mark job has 2 packets"):
        check_mark(dialect, [chunk], plan=plan_of(PASS_Z), max_chunk_packets=1)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_end_of_list_in_the_middle_of_a_chunk_is_refused(dialect):
    chunks = mark_chunks(dialect)
    at_jump = find(chunks[0], op.listJumpTo, 1)  # the jump to the second line
    chunks[0] = inserted(chunks[0], at_jump, (op.listEndOfList,))

    with refused(
        f"Chunk 0, command {at_jump + 1} .listJumpTo. comes after the end of the list at "
        f"command {at_jump}"
    ):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_padding_in_a_packet_that_is_not_the_chunks_last_is_refused(dialect):
    job = job_of("mark", dialect, mark_chunks(dialect))
    all_padding = packets.build_packets([])[0]
    stretched = Chunk((*job.chunks[0].packets, all_padding))
    job = job_from_chunks("mark", dialect, [stretched, job.chunks[1]])

    end = len(mark_chunks(dialect)[0])
    with refused(f"Chunk 0, command {end} .listEndOfList. ends the list before the chunk's last"):
        verify.verify_mark(job, PLAN, FIELD, settings_for(dialect), LIMITS)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_that_fills_its_packet_exactly_ends_in_a_packet_of_padding(dialect):
    chunks = mark_chunks(dialect)
    chunks[1] = filled(chunks[1])
    assert len(packets.build_packets(chunks[1])) == 2

    assert check_mark(dialect, chunks).commands == len(chunks[0]) + 256


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_without_an_end_of_list_is_refused(dialect):
    chunks = mark_chunks(dialect)
    job = job_of("mark", dialect, [chunks[0], filled(chunks[1])])
    cut_short = Chunk(job.chunks[1].packets[:1])
    job = job_from_chunks("mark", dialect, [job.chunks[0], cut_short])

    with refused("Chunk 1 does not end with listEndOfList"):
        verify.verify_mark(job, PLAN, FIELD, settings_for(dialect), LIMITS)


# ------------------------- a chunk sets its own parameters before its first jump and mark

MARK_NEEDS = [
    op.listMarkCurrent,
    op.listQSwitchPeriod,
    op.listMarkSpeed,
    op.listJumpSpeed,
    op.listLaserOnDelay,
    op.listLaserOffDelay,
    op.listPolygonDelay,
    op.listJumpDelay,
]


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("opcode", MARK_NEEDS)
def test_chunk_that_leans_on_a_setting_from_the_chunk_before_is_refused(dialect, opcode):
    chunks = mark_chunks(dialect)
    chunks[1] = without(chunks[1], find(chunks[1], opcode))

    with refused(rf"Chunk 1, command \d+ .* before this chunk has set {op.opcode_name(opcode)}"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("opcode", MARK_NEEDS)
def test_setting_made_only_after_the_first_mark_comes_too_late(dialect, opcode):
    chunks = mark_chunks(dialect)
    index = find(chunks[1], opcode)
    setting = chunks[1][index]
    late = without(chunks[1], index)
    chunks[1] = inserted(late, find(late, op.listMarkTo) + 1, setting)

    with refused(rf"Chunk 1, command \d+ .* before this chunk has set {op.opcode_name(opcode)}"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("opcode", [op.listJumpSpeed, op.listJumpDelay])
def test_jump_before_the_chunk_has_set_its_jump_speed_and_delay_is_refused(dialect, opcode):
    chunks = mark_chunks(dialect)
    index = find(chunks[1], opcode)
    setting = chunks[1][index]
    late = without(chunks[1], index)
    jump = find(late, op.listJumpTo)
    chunks[1] = inserted(late, jump + 1, setting)  # after the first jump, before the first mark

    name = op.opcode_name(opcode)
    with refused(f"Chunk 1, command {jump} .listJumpTo. jumps before this chunk has set {name}"):
        check_mark(dialect, chunks)


# ------------------------------------------- every position lies inside the field window

EDGES = [(WINDOW_HIGH, 0x8000), (WINDOW_LOW, 0x8000), (0x8000, WINDOW_HIGH), (0x8000, WINDOW_LOW)]
OUTSIDE = [
    (WINDOW_HIGH + 1, 0x8000),
    (WINDOW_LOW - 1, 0x8000),
    (0x8000, WINDOW_HIGH + 1),
    (0x8000, WINDOW_LOW - 1),
]


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("edge", EDGES)
def test_jump_to_the_edge_of_the_window_is_accepted(dialect, edge):
    steps = [*STEPS_A[:2], (JUMP, edge), *STEPS_A[2:]]

    assert check_mark(dialect, mark_chunks(dialect, steps_a=steps)).marks == 4


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("outside", OUTSIDE)
def test_jump_one_unit_outside_the_window_is_refused(dialect, outside):
    steps = [*STEPS_A[:2], (JUMP, outside), *STEPS_A[2:]]
    chunks = mark_chunks(dialect, steps_a=steps)
    index = find(chunks[0], op.listJumpTo, 1)

    with refused(f"Chunk 0, command {index} .listJumpTo. .* outside the field window"):
        check_mark(dialect, chunks)


PASS_EDGE = pass_of("to the edge", 40.0, 1000.0, 40.0, [(0.0, 0.0), (45.0, 0.0)])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_mark_to_the_edge_of_the_window_is_accepted(dialect):
    steps = [(JUMP, CENTRE), (MARK, (WINDOW_HIGH, 0x8000))]
    chunk = mark_chunk(dialect, Pen(), laser_a(dialect), steps, last=True)

    assert check_mark(dialect, [chunk], plan=plan_of(PASS_EDGE)).marks == 1


@pytest.mark.parametrize("dialect", DIALECTS)
def test_mark_one_unit_outside_the_window_is_refused(dialect):
    steps = [(JUMP, CENTRE), (MARK, (WINDOW_HIGH + 1, 0x8000))]
    chunk = mark_chunk(dialect, Pen(), laser_a(dialect), steps, last=True)

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* outside the field window"):
        check_mark(dialect, [chunk], plan=plan_of(PASS_EDGE))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_plan_point_outside_the_window_is_refused_though_the_job_stays_inside(dialect):
    beyond = pass_of("beyond", 40.0, 1000.0, 40.0, [(0.0, 0.0), (45.001, 0.0)])
    clamped = [(JUMP, CENTRE), (MARK, (WINDOW_HIGH, 0x8000))]
    chunk = mark_chunk(dialect, Pen(), laser_a(dialect), clamped, last=True)

    with refused("of the plan.* outside the field window"):
        check_mark(dialect, [chunk], plan=plan_of(beyond))


def test_plan_point_that_no_position_word_can_hold_is_refused():
    # In a 64 mm field one millimetre is 1024 units, so 40 mm would be word 73728. The job
    # stops at the last word there is.
    small_field = replace(FIELD, field_size_mm=64.0)
    too_far = pass_of("too far", 40.0, 1000.0, 40.0, [(0.0, 0.0), (40.0, 0.0)])
    steps = [(JUMP, CENTRE), (MARK, (0xFFFF, 0x8000))]
    chunk = mark_chunk("ezcad", Pen(), (1638, 500, 1310), steps, last=True, jump_speed=2621)

    with refused("Point 1 of path 0 of pass 0 of the plan is outside the controller's range"):
        check_mark("ezcad", [chunk], plan=plan_of(too_far), field=small_field)


@pytest.mark.parametrize("point", [(math.nan, 0.0), (math.inf, 0.0), (0.0, -math.inf)])
def test_plan_point_that_is_not_a_finite_number_is_refused(point):
    broken = pass_of("broken", 40.0, 1000.0, 40.0, [(0.0, 0.0), point])
    chunk = mark_chunk("ezcad", Pen(), laser_a("ezcad"), [(JUMP, CENTRE), (MARK, at(1, 0))])

    with refused("of the plan.* outside the field window"):
        check_mark("ezcad", [chunk], plan=plan_of(broken))


@pytest.mark.parametrize(
    "field",
    [
        replace(FIELD, field_size_mm=0.0),
        replace(FIELD, field_size_mm=math.nan),
        replace(FIELD, scale_x=0.0),
        replace(FIELD, scale_y=math.inf),
        replace(FIELD, window_mm=(-45.0, -45.0, math.nan, 45.0)),
        replace(FIELD, window_mm=(45.0, -45.0, -45.0, 45.0)),
        replace(FIELD, window_mm=(-45.0, 45.0, 45.0, -45.0)),
    ],
)
def test_field_calibration_that_cannot_be_used_is_refused(field):
    with refused("field calibration is not usable"):
        check_mark("ezcad", mark_chunks("ezcad"), field=field)
    with refused("field calibration is not usable"):
        verify.verify_preview(
            job_of("preview", "ezcad", [preview_commands("ezcad")]), field, settings_for("ezcad")
        )


# ------------- power, frequency and mark speed are those of one pass, inside the limits


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("opcode", [op.listMarkCurrent, op.listQSwitchPeriod, op.listMarkSpeed])
@pytest.mark.parametrize("error", [1, -1])
def test_power_frequency_or_mark_speed_one_count_off_the_plans_is_refused(dialect, opcode, error):
    chunks = mark_chunks(dialect)
    index = find(chunks[0], opcode)
    chunks[0] = swapped(chunks[0], index, (opcode, chunks[0][index][1] + error))

    with refused(f"Chunk 0, command {index} .* no pass of the plan"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_power_of_one_pass_with_the_frequency_of_another_is_refused(dialect):
    chunks = mark_chunks(dialect)
    index = find(chunks[0], op.listQSwitchPeriod)
    chunks[0] = swapped(chunks[0], index, (op.listQSwitchPeriod, 400))  # pass B's

    with refused(r"Chunk 0, command \d+ .* no pass of the plan"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_that_marks_one_pass_with_the_settings_of_another_is_refused(dialect):
    pen = Pen()
    chunks = [
        mark_chunk(dialect, pen, laser_b(dialect), STEPS_A),
        mark_chunk(dialect, pen, laser_b(dialect), STEPS_B, last=True),
    ]

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* another pass"):
        check_mark(dialect, chunks)


WEAK = pass_of("weak", 40.0, 1000.0, 40.0, [(-10.0, -10.0), (10.0, -10.0)])
STRONG = pass_of("strong", 60.0, 1000.0, 40.0, [(10.0, -9.0), (-10.0, -9.0)])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_two_passes_that_differ_only_in_power_go_in_two_chunks(dialect):
    pen = Pen()
    speed = SPEED[dialect][1000]
    chunks = [
        mark_chunk(dialect, pen, (1638, 500, speed), STEPS_A[:2]),
        mark_chunk(dialect, pen, (2457, 500, speed), STEPS_A[2:], last=True),
    ]

    assert check_mark(dialect, chunks, plan=plan_of(WEAK, STRONG)).marks == 2


@pytest.mark.parametrize("dialect", DIALECTS)
def test_laser_setting_changed_inside_a_chunk_is_refused(dialect):
    chunk = mark_chunk(dialect, Pen(), laser_a(dialect), STEPS_A, last=True)
    index = find(chunk, op.listMarkTo, 1) - 1  # just before the jump to the second line
    chunk = inserted(chunk, index, (op.listMarkCurrent, 2457))

    with refused(f"Chunk 0, command {index} .listMarkCurrent. changes"):
        check_mark(dialect, [chunk], plan=plan_of(WEAK, STRONG))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_laser_setting_repeated_unchanged_inside_a_chunk_is_accepted(dialect):
    chunks = mark_chunks(dialect)
    index = find(chunks[0], op.listMarkTo, 1) - 1
    chunks[0] = inserted(chunks[0], index, (op.listMarkCurrent, 1638))

    assert check_mark(dialect, chunks).marks == 4


@pytest.mark.parametrize("dialect", DIALECTS)
def test_plan_power_above_the_limit_is_refused(dialect):
    at_the_limit = MarkLimits(max_power_pct=60.0)
    under_it = MarkLimits(max_power_pct=59.9)

    assert check_mark(dialect, mark_chunks(dialect), limits=at_the_limit).marks == 4
    with refused("Pass 1 of the plan .* power"):
        check_mark(dialect, mark_chunks(dialect), limits=under_it)


def frequency_job(khz: float, period: int, **changes) -> verify.VerifyReport:
    one_pass = pass_of("corner", 40.0, 1000.0, khz, *[path.points for path in PASS_L.paths])
    chunk = mark_chunk("ezcad", Pen(), (1638, period, 655), STEPS_L, last=True)
    return check_mark("ezcad", [chunk], plan=plan_of(one_pass), **changes)


@pytest.mark.parametrize(("khz", "period"), [(30.0, 667), (45.0, 444), (60.0, 333)])
def test_frequency_inside_the_band_is_accepted(khz, period):
    assert frequency_job(khz, period).marks == 2


@pytest.mark.parametrize(("khz", "period"), [(29.9, 669), (60.1, 333), (25.0, 800), (100.0, 200)])
def test_frequency_outside_the_band_is_refused(khz, period):
    with refused("Pass 0 of the plan .* kHz"):
        frequency_job(khz, period)


def test_frequency_band_comes_from_the_settings():
    assert frequency_job(25.0, 800, min_frequency_khz=20.0).marks == 2
    with refused("Pass 0 of the plan .* kHz"):
        frequency_job(45.0, 444, max_frequency_khz=44.0)


@pytest.mark.parametrize("power", [0.0, -1.0, 100.1, math.nan, math.inf])
def test_plan_power_that_is_not_above_0_and_at_most_100_is_refused(power):
    odd = pass_of("odd", power, 1000.0, 40.0, [(0.0, 0.0), (1.0, 0.0)])

    with refused("Pass 0 of the plan .* power"):
        check_mark("ezcad", mark_chunks("ezcad"), plan=plan_of(odd))


@pytest.mark.parametrize("speed", [0.0, -5.0, math.nan, math.inf])
def test_plan_speed_that_is_not_above_0_is_refused(speed):
    odd = pass_of("odd", 40.0, speed, 40.0, [(0.0, 0.0), (1.0, 0.0)])

    with refused("Pass 0 of the plan .* speed"):
        check_mark("ezcad", mark_chunks("ezcad"), plan=plan_of(odd))


def test_plan_that_asks_for_a_pulse_width_is_refused():
    mopa = LaserParams(power_pct=40.0, speed_mm_s=1000.0, frequency_khz=40.0, pulse_width_ns=200)
    odd = PlanPass("mopa", mopa, PASS_A.paths)

    with refused("Pass 0 of the plan .* pulse width"):
        check_mark("ezcad", mark_chunks("ezcad"), plan=plan_of(odd, PASS_B))


@pytest.mark.parametrize(
    "limits",
    [
        MarkLimits(max_power_pct=100.1),
        MarkLimits(max_power_pct=0.0),
        MarkLimits(max_power_pct=math.nan),
        MarkLimits(max_seconds=math.nan),
        MarkLimits(max_seconds=0.0),
    ],
)
def test_limits_that_cannot_be_used_are_refused(limits):
    with refused("mark limits are not usable"):
        check_mark("ezcad", mark_chunks("ezcad"), limits=limits)


# ------------------------------------------------ the delays (and the jump speed) equal
# ------------------------------------------------ the settings


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "opcode",
    [
        op.listJumpSpeed,
        op.listLaserOnDelay,
        op.listLaserOffDelay,
        op.listPolygonDelay,
        op.listJumpDelay,
    ],
)
@pytest.mark.parametrize("error", [1, -1])
def test_delay_or_jump_speed_one_count_off_the_settings_is_refused(dialect, opcode, error):
    chunks = mark_chunks(dialect)
    index = find(chunks[1], opcode)
    command = chunks[1][index]
    chunks[1] = swapped(chunks[1], index, (opcode, command[1] + error, *command[2:]))

    with refused(f"Chunk 1, command {index} .* controller settings"):
        check_mark(dialect, chunks)


def with_setting(dialect: str, command) -> list[list[tuple[int, ...]]]:
    """The standard job with one settings command replaced in both chunks."""
    return [swapped(chunk, find(chunk, command[0]), command) for chunk in mark_chunks(dialect)]


@pytest.mark.parametrize("dialect", DIALECTS)
def test_negative_laser_on_delay_is_its_magnitude_and_a_sign_word(dialect):
    signed = with_setting(dialect, (op.listLaserOnDelay, 100, 0x8000))

    assert check_mark(dialect, signed, laser_on_delay_us=-100).marks == 4
    with refused("listLaserOnDelay. .* controller settings"):
        check_mark(dialect, signed)
    with refused("listLaserOnDelay. .* controller settings"):
        check_mark(dialect, mark_chunks(dialect), laser_on_delay_us=-100)


def test_ezcad_polygon_delay_is_in_tens_of_microseconds():
    assert (
        check_mark(
            "ezcad", with_setting("ezcad", (op.listPolygonDelay, 25)), polygon_delay_us=250
        ).marks
        == 4
    )
    with refused("listPolygonDelay. .* controller settings"):
        check_mark("ezcad", with_setting("ezcad", (op.listPolygonDelay, 250)), polygon_delay_us=250)


def test_galvoplotter_polygon_delay_is_raw_microseconds_and_a_sign_word():
    raw = with_setting("galvoplotter", (op.listPolygonDelay, 250, 0))
    negative = with_setting("galvoplotter", (op.listPolygonDelay, 250, 0x8000))

    assert check_mark("galvoplotter", raw, polygon_delay_us=250).marks == 4
    assert check_mark("galvoplotter", negative, polygon_delay_us=-250).marks == 4
    with refused("listPolygonDelay. .* controller settings"):
        check_mark("galvoplotter", negative, polygon_delay_us=250)


def test_other_delays_follow_the_settings():
    chunks = with_setting("ezcad", (op.listLaserOffDelay, 150))
    chunks = [swapped(c, find(c, op.listJumpDelay), (op.listJumpDelay, 0)) for c in chunks]

    assert check_mark("ezcad", chunks, laser_off_delay_us=150, jump_delay=0).marks == 4


@pytest.mark.parametrize(
    "changes",
    [
        {"laser_off_delay_us": -1},
        {"laser_off_delay_us": 70000},
        {"laser_on_delay_us": 1.5},
        {"laser_on_delay_us": -70000},
        {"polygon_delay_us": -100},
        {"jump_delay": 70000},
        {"jump_delay": True},
        {"jump_speed_mm_s": 0.0},
        {"jump_speed_mm_s": math.nan},
        {"speed_tick_ms": 0.0},
        {"speed_tick_ms": math.inf},
        {"open_mo_delay_ms": math.nan},
        {"open_mo_delay_ms": -1.0},
        {"min_frequency_khz": 0.0},
        {"max_frequency_khz": math.nan},
        {"min_frequency_khz": 61.0},
    ],
)
def test_controller_settings_that_cannot_be_put_on_the_wire_are_refused(changes):
    with refused("controller settings are not usable"):
        check_mark("ezcad", mark_chunks("ezcad"), **changes)


# --------------------------------------- every mark lies between oscillator on and off
#
# Changed 2026-11-18 (the oscillator, EZCAD2's way; owner decision). In ezcad the host
# opens the oscillator with Fiber_SetMo(1) as the last write before each chunk's ExecuteList
# and closes it with Fiber_SetMo(0) once the chunk has ended. So an ezcad chunk holds no
# listFiberOpenMO at all, with any argument, and its command 1, right after listReadyMark,
# is the open-oscillator wait. The in-list rules here are galvoplotter's alone now. Each
# ezcad test below holds chunks to the new rule and says what it replaced.


def wait_misplaced(chunk: int, opcode: int, counts: int = 800) -> str:
    """The refusal of an ezcad chunk whose command 1 is not an open-oscillator wait of at
    least ``counts``; ``opcode`` is the command that stands there."""
    return (
        f"Chunk {chunk}, command 1 .{op.opcode_name(opcode)}. stands where the "
        f"open-oscillator wait of at least {counts} counts of 10 us must stand, right after "
        "listReadyMark"
    )


def switches_inside(chunk: int, index: int) -> str:
    """The refusal of a listFiberOpenMO in an ezcad chunk, at command ``index``."""
    return (
        f"Chunk {chunk}, command {index} .listFiberOpenMO. switches the oscillator inside the "
        "list, which a chunk in this dialect may not"
    )


def test_ezcad_mark_before_the_oscillator_is_opened_is_refused():
    # Changed 2026-11-18 (the oscillator, EZCAD2's way). Until then this moved the first
    # mark in front of the chunk's own listFiberOpenMO(1), and it was refused for marking
    # with the oscillator off. An ezcad chunk has no oscillator-on now: the host opens the
    # oscillator just before the chunk runs, and the open-oscillator wait must be the
    # chunk's command 1. So the first mark moved in front of that wait is refused where it
    # now stands, at command 1. At least as strict: the same mark is refused, at the place
    # it was moved to.
    chunks = mark_chunks("ezcad")
    assert check_mark("ezcad", chunks).marks == 4
    c = chunks[0]
    assert (c[1], c[11][0]) == ((op.listDelayTime, 800), op.listMarkTo)
    chunks[0] = [c[0], c[11], *c[1:11], *c[12:]]  # the first mark, then the wait

    with refused(wait_misplaced(0, op.listMarkTo)):
        check_mark("ezcad", chunks)


def ezcad_waiting(waits) -> list[list[tuple[int, ...]]]:
    """The standard ezcad job with other waits in place of its open-oscillator wait, in both
    of its chunks. (Changed 2026-11-18: that wait is command 1 now, right after
    listReadyMark. Until then it stood after the chunk's own oscillator-on.)"""
    between = [(op.listDelayTime, wait) for wait in waits]
    return [[chunk[0], *between, *chunk[2:]] for chunk in mark_chunks("ezcad")]


@pytest.mark.parametrize("waits", [[800], [801], [5000], [0xFFFF], [800, 1], [800, 400]])
def test_ezcad_mark_after_the_full_open_mo_delay_is_accepted(waits):
    # Changed 2026-11-18 (the oscillator, EZCAD2's way). The whole wait must stand at
    # command 1 now, because the host opens the oscillator just before the chunk runs. So
    # [400, 400] and [1, 799], accepted until then, are refused (in the next test). A full
    # wait with more waiting after it is accepted.
    assert check_mark("ezcad", ezcad_waiting(waits)).marks == 4


@pytest.mark.parametrize(
    "waits", [[799], [0], [], [400, 399], [400, 400], [1, 799], [799, 1], [0, 800]]
)
def test_ezcad_mark_before_the_open_mo_delay_has_passed_is_refused(waits):
    # Changed 2026-11-18 (the oscillator, EZCAD2's way). The wait is now the chunk's
    # command 1, ahead of everything that moves or marks. So a short, missing or split wait
    # is refused there, at command 1, and no longer at the first mark. [799] is one count
    # short. [400, 400], [1, 799], [799, 1] and [0, 800] add up to 8 ms but are split;
    # the first two were accepted until then. At least as strict: every job refused before
    # is refused, at a named command, and the split waits with them.
    opcode = op.listDelayTime if waits else op.listQSwitchPeriod  # what stands at command 1

    with refused(wait_misplaced(0, opcode)):
        check_mark("ezcad", ezcad_waiting(waits))


def test_the_open_mo_delay_comes_from_the_settings():
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): the short wait is refused at
    # command 1, where the wait must stand, and the refusal names the 1000 counts that
    # 10 ms makes. Until then it was refused at the first mark.
    assert check_mark("ezcad", ezcad_waiting([1000]), open_mo_delay_ms=10.0).marks == 4
    with refused(wait_misplaced(0, op.listDelayTime, 1000)):
        check_mark("ezcad", ezcad_waiting([999]), open_mo_delay_ms=10.0)


def test_open_mo_delay_between_two_counts_needs_only_the_whole_counts():
    # 8.2 ms is 820 counts, and 8.2 x 100 is a hair under 820 in floating point: a compiler
    # that rounds sends 820 and one that truncates sends 819. Changed 2026-11-18 (the
    # oscillator, EZCAD2's way): 818 is refused at command 1, where the wait must stand,
    # and the refusal names the 819 counts asked for. Until then it was refused at the
    # first mark.
    for chunks in (ezcad_waiting([820]), ezcad_waiting([819])):
        assert check_mark("ezcad", chunks, open_mo_delay_ms=8.2).marks == 4
    with refused(wait_misplaced(0, op.listDelayTime, 819)):
        check_mark("ezcad", ezcad_waiting([818]), open_mo_delay_ms=8.2)


def test_switching_the_oscillator_on_again_starts_the_wait_again():
    # The name is from when a chunk could open the oscillator more than once, and a second
    # opening only had to be followed by a full wait again. A chunk now opens it once
    # (ruling 6: one oscillator-on and one oscillator-off for each chunk), and a second
    # oscillator-on is refused wherever it stands: the way SafeLink stops a chunk rests on
    # nothing in the list opening the oscillator after its first oscillator-on.
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): an ezcad chunk does not open the
    # oscillator at all; the host does, just before the chunk runs. So this
    # listFiberOpenMO(1) is refused for being in the list at all, where it was refused for
    # being a second one. At least as strict: refused at the same command, and a first
    # one would be refused too.
    chunks = mark_chunks("ezcad")
    chunks[0] = inserted(chunks[0], 12, (op.listFiberOpenMO, 1))

    with refused(switches_inside(0, 12)):
        check_mark("ezcad", chunks)


# Changed 2026-11-18 (the oscillator, EZCAD2's way): galvoplotter only. An ezcad chunk has
# no oscillator-off to move; its case is the next test,
# test_ezcad_oscillator_off_in_front_of_a_mark_is_refused.
@pytest.mark.parametrize("dialect", ["galvoplotter"])
def test_mark_after_the_oscillator_is_closed_is_refused(dialect):
    chunks = mark_chunks(dialect)
    c = chunks[0]
    off = find(c, op.listFiberOpenMO, -1)
    second_jump = find(c, op.listJumpTo, 1)
    assert c[off - 1 : off + 1] == [(op.listDelayTime, 30), (op.listFiberOpenMO, 0)]
    # The end delay and the oscillator-off before the second line (a jump and a mark),
    # and the jump home last, as before.
    chunks[0] = [*c[:second_jump], c[off - 1], c[off], *c[second_jump : off - 1], *c[off + 1 :]]

    with refused(f"Chunk 0, command {off} .listMarkTo. marks while the oscillator is off"):
        check_mark(dialect, chunks)


def test_ezcad_oscillator_off_in_front_of_a_mark_is_refused():
    # Added 2026-11-18 (the oscillator, EZCAD2's way), for the ezcad case of the test
    # above. That moved the chunk's end delay and oscillator-off in front of its second line
    # and was refused at the mark that followed. An ezcad chunk has no oscillator-off to
    # move. The same end delay and an oscillator-off put in that place are refused at the
    # oscillator-off: no listFiberOpenMO may stand in an ezcad chunk. At least as strict:
    # refused one command sooner, before the mark.
    chunks = mark_chunks("ezcad")
    assert check_mark("ezcad", chunks).marks == 4
    c = chunks[0]
    second_jump = find(c, op.listJumpTo, 1)
    chunks[0] = inserted(c, second_jump, (op.listDelayTime, 30), (op.listFiberOpenMO, 0))

    with refused(switches_inside(0, second_jump + 1)):
        check_mark("ezcad", chunks)


# Changed 2026-11-18 (the oscillator, EZCAD2's way): galvoplotter only. An ezcad chunk ends
# without an oscillator-off of its own by rule now; its case is
# test_ezcad_chunk_with_an_oscillator_off_of_its_own_is_refused, below.
@pytest.mark.parametrize("dialect", ["galvoplotter"])
def test_chunk_without_its_final_oscillator_off_is_refused(dialect):
    chunks = mark_chunks(dialect)
    chunks[0] = without(chunks[0], find(chunks[0], op.listFiberOpenMO, -1))

    with refused("Chunk 0 does not end with the oscillator switched off"):
        check_mark(dialect, chunks)


def test_ezcad_chunk_with_an_oscillator_off_of_its_own_is_refused():
    # Added 2026-11-18 (the oscillator, EZCAD2's way), for the ezcad case of the test
    # above. An ezcad chunk no longer ends with its own oscillator-off: the host closes the
    # oscillator with Fiber_SetMo(0) once the chunk has ended (test_lmc_verifier_attack.py's
    # run_on_sim plays that part and checks it). So a chunk without one is the right shape
    # and is accepted, and one given galvoplotter's, after the end delay, is refused there,
    # in either chunk. At least as strict: what used to be required is refused outright.
    chunks = mark_chunks("ezcad")
    assert check_mark("ezcad", chunks).marks == 4
    for number in (0, 1):
        end_delay = find(chunks[number], op.listDelayTime, -1)
        assert chunks[number][end_delay] == (op.listDelayTime, 30)
        closed = list(chunks)
        closed[number] = inserted(chunks[number], end_delay + 1, (op.listFiberOpenMO, 0))
        with refused(switches_inside(number, end_delay + 1)):
            check_mark("ezcad", closed)


def test_last_chunk_without_its_final_oscillator_off_is_refused():
    chunks = mark_chunks("galvoplotter")
    chunks[1] = without(chunks[1], find(chunks[1], op.listFiberOpenMO, -1))

    with refused("Chunk 1 does not end with the oscillator switched off"):
        check_mark("galvoplotter", chunks)


def test_ezcad_chunk_whose_last_oscillator_command_is_on_is_refused():
    # The chunk's oscillator-off moved in front of its oscillator-on: every mark still has
    # the oscillator on and the wait behind it, but the chunk ends with it on. (Until
    # 2026-11-16 this test added a second oscillator-on at the end, which is now refused
    # for being a second one.)
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): an ezcad chunk holds no
    # oscillator command to move; the host opens the oscillator before the chunk and closes
    # it after. A chunk that ends with an oscillator-on of its own, in front of its jump
    # home or as its very last command, is refused at that command. Until then it was
    # refused at the end of the chunk. At least as strict: refused, and at the command.
    chunks = mark_chunks("ezcad")
    assert check_mark("ezcad", chunks).marks == 4
    c = chunks[0]
    home = len(c) - 1
    assert c[home][:3] == (op.listJumpTo, *CENTRE)
    for index in (home, len(c)):
        with refused(switches_inside(0, index)):
            check_mark("ezcad", [inserted(c, index, (op.listFiberOpenMO, 1)), chunks[1]])


# Changed 2026-11-18 (the oscillator, EZCAD2's way): galvoplotter only. An ezcad chunk has
# no oscillator command whose value could be changed; its case is
# test_ezcad_oscillator_command_of_any_value_anywhere_in_a_chunk_is_refused, below.
@pytest.mark.parametrize("dialect", ["galvoplotter"])
@pytest.mark.parametrize("value", [2, 0x8000, 0xFFFF])
def test_oscillator_command_with_a_value_other_than_0_or_1_is_refused(dialect, value):
    chunks = mark_chunks(dialect)
    index = find(chunks[0], op.listFiberOpenMO, -1)
    chunks[0] = swapped(chunks[0], index, (op.listFiberOpenMO, value))

    with refused(f"Chunk 0, command {index} .listFiberOpenMO. .* 0 or 1"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize(
    "command",
    [
        (op.listFiberOpenMO, 0),
        (op.listFiberOpenMO, 1),
        (op.listFiberOpenMO, 2),
        (op.listFiberOpenMO, 0x8000),
        (op.listFiberOpenMO, 0xFFFF),
        (op.listFiberOpenMO, 0, 1),  # a value in a word it does not use
        (op.listFiberOpenMO, 1, 0, 0, 0, 1),
    ],
)
def test_ezcad_oscillator_command_of_any_value_anywhere_in_a_chunk_is_refused(command):
    # Added 2026-11-18 (the oscillator, EZCAD2's way), for the ezcad case of the test
    # above, which refused 2, 0x8000 and 0xFFFF where the chunk's own oscillator-off stood.
    # An ezcad chunk holds no listFiberOpenMO now. One with any value, 0 and 1 included, is
    # refused wherever it is put, in either chunk: at command 0 for not being listReadyMark,
    # anywhere later for a value in a word it does not use, else at command 1 for standing
    # where the open-oscillator wait must, and after that for switching the oscillator
    # inside the list. At least as strict: the values refused before are refused, and 0
    # and 1 with them, at every position.
    standard = mark_chunks("ezcad")
    assert check_mark("ezcad", standard).marks == 4
    extra = [index for index, word in enumerate(command) if index >= 2 and word]
    for number, chunk in enumerate(standard):
        for index in range(len(chunk) + 1):
            chunks = list(standard)
            chunks[number] = inserted(chunk, index, command)
            if index == 0:
                why = f"Chunk {number}, command 0 .listFiberOpenMO. is the first command"
            elif extra:
                why = (
                    f"Chunk {number}, command {index} .listFiberOpenMO. carries "
                    f"{command[extra[0]]} in parameter {extra[0]}, which must be 0"
                )
            elif index == 1:
                why = wait_misplaced(number, op.listFiberOpenMO)
            else:
                why = switches_inside(number, index)
            with refused(why):
                check_mark("ezcad", chunks)


def test_ezcad_chunk_may_open_and_close_the_oscillator_round_each_line():
    # The name is from when this was accepted. EZCAD2 wraps every shape of one list in an
    # oscillator-on and an oscillator-off of its own (ThreeOvals.pcap). Ruling 6 of
    # 2026-11-16: ours has one of each for a chunk, on purpose; a chunk is a run of hatch
    # lines, like one EZCAD2 shape. The verifier now holds every chunk to that, because
    # SafeLink's way of stopping a chunk rests on it: once a running chunk's oscillator-on
    # is behind it, nothing in the list can open the oscillator again.
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): an ezcad chunk has no oscillator
    # command of its own at all; the host opens the oscillator before the chunk and closes
    # it after, as EZCAD2 does on this B4. The same chunk, closed and opened again round its
    # second line, is refused at the first of the two, the oscillator-off, where it was
    # refused at the second oscillator-on. At least as strict: refused sooner.
    chunks = mark_chunks("ezcad")
    c = chunks[0]
    assert c[12][0] == op.listJumpTo  # the jump to the second line
    chunks[0] = [
        *c[:12],
        (op.listDelayTime, 30),
        (op.listFiberOpenMO, 0),
        c[12],
        (op.listFiberOpenMO, 1),
        (op.listDelayTime, 800),
        *c[13:],
    ]

    with refused(switches_inside(0, 13)):
        check_mark("ezcad", chunks)


def old_ezcad_chunk(chunk) -> list[tuple[int, ...]]:
    """An ezcad chunk of today's shape rebuilt in the shape this dialect had until
    2026-11-18: the parameter block right after listReadyMark, listFiberOpenMO(1) and the
    open-oscillator wait after the first jump, listFiberOpenMO(0) after the end delay."""
    first_jump = find(chunk, op.listJumpTo)
    return [
        chunk[0],
        *chunk[2 : first_jump + 1],
        (op.listFiberOpenMO, 1),
        chunk[1],
        *chunk[first_jump + 1 : -1],
        (op.listFiberOpenMO, 0),
        chunk[-1],
    ]


def test_ezcad_job_of_the_shape_before_2026_11_18_is_refused():
    # Added 2026-11-18 (the oscillator, EZCAD2's way). A job compiled before the change, or
    # by a compiler that kept the old shape, must not pass. It is refused at command 1,
    # where the open-oscillator wait must stand now. With the wait put back there, it is
    # refused at its own oscillator-on.
    standard = mark_chunks("ezcad")
    assert check_mark("ezcad", standard).marks == 4
    old = [old_ezcad_chunk(chunk) for chunk in standard]
    assert old[0][9:12] == [standard[0][10], (op.listFiberOpenMO, 1), (op.listDelayTime, 800)]

    with refused(wait_misplaced(0, op.listQSwitchPeriod)):
        check_mark("ezcad", old)
    with_the_wait_first = [[c[0], c[11], *c[1:11], *c[12:]] for c in old]
    with refused(switches_inside(0, 11)):
        check_mark("ezcad", with_the_wait_first)


def test_ezcad_open_mo_wait_moved_from_its_place_is_refused():
    # Added 2026-11-18 (the oscillator, EZCAD2's way). The host opens the oscillator just
    # before the chunk runs, so the open-oscillator wait must be the chunk's command 1,
    # ahead of everything that moves or marks. Moved to any later place, one step late
    # included, or after the first jump, where it stood until 2026-11-18, the chunk is
    # refused at command 1, whatever stands there now.
    standard = mark_chunks("ezcad")
    assert check_mark("ezcad", standard).marks == 4
    for number, chunk in enumerate(standard):
        wait, rest = chunk[1], without(chunk, 1)
        assert wait == (op.listDelayTime, 800)
        for place in range(2, len(chunk)):
            chunks = list(standard)
            chunks[number] = inserted(rest, place, wait)
            with refused(wait_misplaced(number, rest[1][0])):
                check_mark("ezcad", chunks)


@pytest.mark.parametrize(
    "short", [[], [(op.listReadyMark,)]], ids=["no command", "listReadyMark alone"]
)
def test_ezcad_chunk_with_no_open_mo_wait_after_its_ready_mark_is_refused(short):
    # Added 2026-11-18 (the oscillator, EZCAD2's way). A chunk too short to hold the
    # open-oscillator wait after its listReadyMark is refused for that, though it marks
    # nothing: the host opens the oscillator for every chunk it runs.
    chunks = mark_chunks("ezcad")
    assert check_mark("ezcad", chunks).marks == 4

    with refused("Chunk 1 holds no open-oscillator wait after its listReadyMark"):
        check_mark("ezcad", [chunks[0], short, chunks[1]])


@pytest.mark.parametrize("waits", [[800], [900], [300, 500]])
def test_galvoplotter_mark_after_the_initial_wait_is_accepted(waits):
    chunks = mark_chunks("galvoplotter")
    c = chunks[0]
    assert c[1:3] == [(op.listFiberOpenMO, 1), (op.listDelayTime, 800)]
    chunks[0] = [*c[:2], *[(op.listDelayTime, wait) for wait in waits], *c[3:]]

    assert check_mark("galvoplotter", chunks).marks == 4


@pytest.mark.parametrize("waits", [[799], [], [300, 499]])
def test_galvoplotter_mark_before_the_initial_wait_has_passed_is_refused(waits):
    chunks = mark_chunks("galvoplotter")
    c = chunks[0]
    chunks[0] = [*c[:2], *[(op.listDelayTime, wait) for wait in waits], *c[3:]]

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* open-MO delay"):
        check_mark("galvoplotter", chunks)


def test_galvoplotter_chunk_that_opens_the_oscillator_itself_is_refused():
    # The name is from the contract's table, in which the link opened the oscillator of
    # this dialect with the single command Fiber_SetMo(1) before the list, and a list that
    # opened it itself was refused. Ruling 1 of 2026-11-16 turns that round: the link never
    # sends a single command that opens the oscillator, so in this dialect too the chunk
    # must open it itself, once. Without its oscillator-on a chunk would mark dark; with a
    # second one it is refused.
    chunks = mark_chunks("galvoplotter")
    assert chunks[0][1] == (op.listFiberOpenMO, 1)
    first_mark = find(chunks[0], op.listMarkTo)

    with refused(
        f"Chunk 0, command {first_mark - 1} .listMarkTo. marks while the oscillator is off"
    ):
        check_mark("galvoplotter", [without(chunks[0], 1), chunks[1]])
    with refused("Chunk 0, command 12 .listFiberOpenMO. .* a second time in one chunk"):
        check_mark("galvoplotter", [inserted(chunks[0], 12, (op.listFiberOpenMO, 1)), chunks[1]])


# ------------------------------------ what a mark chunk may write to the output port

AFTER_THE_HEAD = {"ezcad": 2, "galvoplotter": 1}
"""Where the two tests below put a port write: right after listReadyMark, and in ezcad after
the open-oscillator wait, which must stay the chunk's command 1 (since 2026-11-18). Until
then both dialects put it at command 1."""


@pytest.mark.parametrize(
    ("dialect", "value"), [("ezcad", 0), ("galvoplotter", 0), ("galvoplotter", 0x0001)]
)
def test_mark_chunk_may_write_zero_and_in_galvoplotter_bit_0_to_the_port(dialect, value):
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the port write goes in
    # after the open-oscillator wait, at command 2, because command 1 must be that wait.
    # The same acceptance as before.
    chunks = mark_chunks(dialect)
    chunks[1] = inserted(chunks[1], AFTER_THE_HEAD[dialect], (op.listWritePort, value))

    assert check_mark(dialect, chunks).marks == 4


@pytest.mark.parametrize(
    ("dialect", "value"),
    [
        ("ezcad", 0x0001),
        ("ezcad", LIGHT),
        ("galvoplotter", LIGHT),
        ("galvoplotter", 0x0101),
        ("galvoplotter", 0x0003),
        ("galvoplotter", 0x8000),
    ],
)
def test_mark_chunk_writing_anything_else_to_the_port_is_refused(dialect, value):
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the port write goes in
    # after the open-oscillator wait, at command 2, and is refused there for its value.
    # (At command 1 it would be refused for standing where the wait must.) The same
    # refusal, at the command it was put in.
    index = AFTER_THE_HEAD[dialect]
    chunks = mark_chunks(dialect)
    chunks[1] = inserted(chunks[1], index, (op.listWritePort, value))

    with refused(f"Chunk 1, command {index} .listWritePort. .* output port"):
        check_mark(dialect, chunks)


# ------------------------------------------------------- the chunk's own estimated time


@pytest.mark.parametrize(("dialect", "max_chunk_s"), [("ezcad", 0.0507), ("galvoplotter", 0.0506)])
def test_chunk_estimated_at_a_quarter_over_max_chunk_s_is_still_accepted(dialect, max_chunk_s):
    # Chunk 0 is estimated at 63.27 ms (ezcad) or 63.24 ms (galvoplotter, at the 1 ms these
    # settings give as its measured tick), and chunk 1 at less. 1.25 x 50.7 ms is 63.375 ms
    # and 1.25 x 50.6 ms is 63.25 ms.
    assert check_mark(dialect, mark_chunks(dialect), max_chunk_s=max_chunk_s).chunks == 2


@pytest.mark.parametrize(("dialect", "max_chunk_s"), [("ezcad", 0.0506), ("galvoplotter", 0.0505)])
def test_chunk_estimated_at_more_than_a_quarter_over_max_chunk_s_is_refused(dialect, max_chunk_s):
    # 1.25 x 50.6 ms is 63.25 ms, and 1.25 x 50.5 ms is 63.125 ms.
    with refused("Chunk 0 would take .* limit"):
        check_mark(dialect, mark_chunks(dialect), max_chunk_s=max_chunk_s)


def test_galvoplotter_chunk_that_passed_at_one_millisecond_a_count_is_refused_at_the_real_tick():
    # At 1 ms per count chunk 0 is 63.24 ms and passes a limit of 50.6 ms with the quarter's
    # margin. On a board that counts 1.28 ms the same bytes would run 28 % longer. Until
    # 2026-11-16 they were refused there for their time; now they are refused before that,
    # because speed words made for 1 ms are not the plan's speeds on such a board.
    chunks = mark_chunks("galvoplotter")
    assert check_mark("galvoplotter", chunks, max_chunk_s=0.0506, speed_tick_ms=1.0).chunks == 2
    with refused("Chunk 0, command 4 .listJumpSpeed. carries"):
        check_mark("galvoplotter", chunks, max_chunk_s=0.0506, speed_tick_ms=1.28)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_that_waits_its_way_past_the_limit_is_refused(dialect):
    chunks = mark_chunks(dialect)
    one_wait = [*chunks[1], (op.listDelayTime, 60000)]  # 0.6 s
    two_waits = [*one_wait, (op.listDelayTime, 60000)]  # 1.2 s, with over 0.05 s of marking

    assert check_mark(dialect, [chunks[0], one_wait]).chunks == 2
    with refused("Chunk 1 would take .* limit"):
        check_mark(dialect, [chunks[0], two_waits])


@pytest.mark.parametrize("max_chunk_s", [math.nan, 0.0, -1.0, math.inf])
def test_max_chunk_s_that_is_not_a_positive_number_refuses_everything(max_chunk_s):
    with refused("controller settings are not usable"):
        check_mark("ezcad", mark_chunks("ezcad"), max_chunk_s=max_chunk_s)


# ------------------------------------------------------------------- the marks are the plan


@pytest.mark.parametrize("dialect", DIALECTS)
def test_marks_in_another_order_than_the_plans_are_refused(dialect):
    second_line_first = [*STEPS_A[2:], *STEPS_A[:2]]
    chunks = mark_chunks(dialect, steps_a=second_line_first)

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_line_marked_in_the_other_direction_is_refused(dialect):
    backwards = [(JUMP, at(10, -10)), (MARK, at(-10, -10)), *STEPS_A[2:]]

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, mark_chunks(dialect, steps_a=backwards))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_missing_line_in_the_middle_is_refused(dialect):
    chunks = mark_chunks(dialect, steps_a=STEPS_A[:2])

    with refused(r"Chunk 1, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_missing_last_segment_is_refused(dialect):
    chunks = mark_chunks(dialect, steps_b=STEPS_B[:-1])

    with refused("job stops before the plan does"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_extra_line_at_the_end_is_refused(dialect):
    chunks = mark_chunks(dialect, steps_b=[*STEPS_B, (JUMP, at(0, 0)), (MARK, at(1, 0))])

    with refused(r"Chunk 1, command \d+ .listMarkTo. .* plan has no more"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_extra_line_in_the_middle_is_refused(dialect):
    chunks = mark_chunks(dialect, steps_a=[*STEPS_A, (JUMP, at(0, 0)), (MARK, at(1, 0))])

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_line_marked_twice_is_refused(dialect):
    twice = [*STEPS_A[:2], *STEPS_A[:2], *STEPS_A[2:]]

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, mark_chunks(dialect, steps_a=twice))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_two_chunks_swapped_are_refused(dialect):
    pen = Pen()
    chunks = [
        mark_chunk(dialect, pen, laser_b(dialect), STEPS_B),
        mark_chunk(dialect, pen, laser_a(dialect), STEPS_A, last=True),
    ]

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_same_chunk_sent_twice_is_refused(dialect):
    chunks = mark_chunks(dialect)

    with refused(r"Chunk 1, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, [chunks[0], chunks[0], chunks[1]])


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("shift", [(1, 0), (-1, 0), (0, 1), (0, -1)])
def test_mark_that_ends_one_unit_from_the_plans_point_is_refused(dialect, shift):
    first, second = at(10, -10)
    moved = [STEPS_A[0], (MARK, (first + shift[0], second + shift[1])), *STEPS_A[2:]]

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, mark_chunks(dialect, steps_a=moved))


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("shift", [(1, 0), (-1, 0), (0, 1), (0, -1)])
def test_mark_that_starts_one_unit_from_the_plans_point_is_refused(dialect, shift):
    first, second = at(-10, -10)
    moved = [(JUMP, (first + shift[0], second + shift[1])), *STEPS_A[1:]]

    with refused(r"Chunk 0, command \d+ .listMarkTo. .* plan's next line"):
        check_mark(dialect, mark_chunks(dialect, steps_a=moved))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_jumps_between_the_lines_do_not_matter(dialect):
    wandering = [*STEPS_A[:2], (JUMP, at(0, 0)), (JUMP, at(3, 3)), *STEPS_A[2:]]

    assert check_mark(dialect, mark_chunks(dialect, steps_a=wandering)).marks == 4


@pytest.mark.parametrize("dialect", DIALECTS)
def test_path_of_a_single_point_marks_nothing(dialect):
    with_a_dot = pass_of(
        "fill", 40.0, 1000.0, 40.0, [(1.0, 1.0)], *[p.points for p in PASS_A.paths]
    )

    assert check_mark(dialect, mark_chunks(dialect), plan=plan_of(with_a_dot, PASS_B)).marks == 4


@pytest.mark.parametrize(
    "plan",
    [
        plan_of(),
        plan_of(pass_of("no paths", 40.0, 1000.0, 40.0)),
        plan_of(pass_of("a dot", 40.0, 1000.0, 40.0, [(1.0, 1.0)])),
    ],
)
def test_plan_that_marks_nothing_is_refused(plan):
    with refused("plan marks nothing"):
        check_mark("ezcad", mark_chunks("ezcad"), plan=plan)


def test_galvoplotter_chunk_may_mark_on_from_where_the_chunk_before_ended():
    # The name is from when this was accepted (the verifier attacker's defect V5). A chunk
    # that begins with a mark trusts the board to keep the mirrors where the list before
    # left them, through ResetList, the upload and ExecuteList, which nobody has seen. Every
    # chunk now jumps before it marks. Here the second line starts at the centre, which is
    # where the first chunk ended and where every list begins; it is refused all the same.
    joined = pass_of(
        "joined", 40.0, 1000.0, 40.0, [(-10.0, 0.0), (0.0, 0.0)], [(0.0, 0.0), (10.0, 0.0)]
    )
    pen = Pen()
    laser = laser_a("galvoplotter")
    chunks = [
        mark_chunk("galvoplotter", pen, laser, [(JUMP, at(-10, 0)), (MARK, at(0, 0))]),
        mark_chunk("galvoplotter", pen, laser, [(MARK, at(10, 0))]),
    ]

    with refused("Chunk 1, command 12 .listMarkTo. marks before this chunk has jumped"):
        check_mark("galvoplotter", chunks, plan=plan_of(joined))
    with_its_jump = [
        chunks[0],
        mark_chunk("galvoplotter", Pen(), laser, [(JUMP, at(0, 0)), (MARK, at(10, 0))]),
    ]
    assert check_mark("galvoplotter", with_its_jump, plan=plan_of(joined)).marks == 2


def test_mark_that_opens_a_chunk_still_needs_its_true_length():
    # The name is from when a chunk could begin with a mark. It cannot any more (the test
    # above), whatever its length word says; the first refusal is for the missing jump.
    joined = pass_of(
        "joined", 40.0, 1000.0, 40.0, [(-10.0, 0.0), (0.0, 0.0)], [(0.0, 0.0), (10.0, 0.0)]
    )
    pen = Pen()
    laser = laser_a("galvoplotter")
    first = mark_chunk("galvoplotter", pen, laser, [(JUMP, at(-10, 0)), (MARK, at(0, 0))])
    second = mark_chunk("galvoplotter", pen, laser, [(MARK, at(10, 0))])
    opcode, x, y, angle, length = second[12]
    assert (opcode, length) == (op.listMarkTo, 5120)
    second = swapped(second, 12, (opcode, x, y, angle, length + 4))

    with refused("Chunk 1, command 12 .listMarkTo. marks before this chunk has jumped"):
        check_mark("galvoplotter", [first, second], plan=plan_of(joined))


def test_first_chunk_cannot_mark_before_it_has_jumped():
    # The line starts at the centre, where every list begins. A chunk still jumps before
    # it marks: no mark starts from a position its own chunk has not jumped to.
    line = pass_of("line", 40.0, 1000.0, 40.0, [(0.0, 0.0), (10.0, 0.0)])
    chunk = mark_chunk("galvoplotter", Pen(), laser_a("galvoplotter"), [(MARK, at(10, 0))])

    with refused("Chunk 0, command 12 .listMarkTo. marks before this chunk has jumped"):
        check_mark("galvoplotter", [chunk], plan=plan_of(line))


# ----------------------------------------------- the length word of jumps and marks


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("error", [-4, 4, 1000])
def test_mark_length_word_that_is_not_the_true_length_is_refused(dialect, error):
    chunks = mark_chunks(dialect)
    index = find(chunks[0], op.listMarkTo)
    opcode, first, second, angle, length = chunks[0][index]
    assert length == 10240
    chunks[0] = swapped(chunks[0], index, (opcode, first, second, angle, length + error))

    with refused(f"Chunk 0, command {index} .listMarkTo. .* length"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("error", [-4, 4])
def test_jump_length_word_that_is_not_the_true_length_is_refused_in_a_mark_chunk(dialect, error):
    chunks = mark_chunks(dialect)
    index = find(chunks[0], op.listJumpTo, 1)  # from the end of one line to the start of the next
    opcode, first, second, angle, length = chunks[0][index]
    assert length == 512
    chunks[0] = swapped(chunks[0], index, (opcode, first, second, angle, length + error))

    with refused(f"Chunk 0, command {index} .listJumpTo. .* length"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_length_word_of_a_chunks_first_move_is_taken_as_given_and_paid_for(dialect):
    # The name is from when a chunk's first length word was taken as given (the verifier
    # attacker's defects V1 and V4): nobody knew where the beam was when a chunk began.
    # Ruling 5 of 2026-11-16: every list begins at the centre, and the verifier checks the
    # length word of every jump and mark against the positions, the first included.
    chunks = mark_chunks(dialect)
    for number, true_length in ((0, 7240), (1, 3620)):  # hypot(5120, 5120), hypot(2560, 2560)
        index = find(chunks[number], op.listJumpTo)
        opcode, first, second, angle, length = chunks[number][index]
        assert length == true_length
        for wrong in (0, length - 4, length + 4, 60000, 0xFFFF):
            doctored = list(chunks)
            doctored[number] = swapped(chunks[number], index, (opcode, first, second, angle, wrong))
            with refused(f"Chunk {number}, command {index} .listJumpTo. gives its length"):
                check_mark(dialect, doctored)


# ------------------------------------------- values in words a command does not use


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    ("opcode", "used"),
    [
        (op.listMarkCurrent, 1),
        (op.listQSwitchPeriod, 1),
        (op.listMarkSpeed, 1),
        (op.listJumpSpeed, 1),
        (op.listLaserOnDelay, 2),  # magnitude and sign
        (op.listLaserOffDelay, 1),
        (op.listPolygonDelay, 2),  # magnitude and sign
        (op.listJumpDelay, 1),
        (op.listDelayTime, 1),
        (op.listFiberOpenMO, 1),
    ],
)
@pytest.mark.parametrize("where", ["first unused word", "last word"])
def test_mark_chunk_command_with_a_value_in_a_word_it_does_not_use_is_refused(
    dialect, opcode, used, where
):
    chunks = mark_chunks(dialect)
    if dialect == "ezcad" and opcode == op.listFiberOpenMO:
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): an ezcad chunk holds no
        # listFiberOpenMO, so one is put where galvoplotter's chunk has its oscillator-off,
        # after the end delay. It is refused for the value in its unused word, as before.
        # Without that value it is refused all the same, for being there at all
        # (test_ezcad_oscillator_command_of_any_value_anywhere_in_a_chunk_is_refused).
        end_delay = find(chunks[0], op.listDelayTime, -1)
        chunks[0] = inserted(chunks[0], end_delay + 1, (op.listFiberOpenMO, 0))
    index = find(chunks[0], opcode, -1)
    words = [*chunks[0][index][1:], 0, 0, 0, 0, 0][:5]
    words[used if where == "first unused word" else 4] = 1
    chunks[0] = swapped(chunks[0], index, (opcode, *words))

    with refused(f"Chunk 0, command {index} .* must be 0"):
        check_mark(dialect, chunks)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("word", [3, 5])
def test_mark_with_a_value_in_its_angle_or_last_word_is_refused(dialect, word):
    chunks = mark_chunks(dialect)
    index = find(chunks[0], op.listMarkTo)
    mark = [*chunks[0][index], 0]  # opcode, two positions, angle, length, last word
    mark[word] = 0x4000
    chunks[0] = swapped(chunks[0], index, tuple(mark))

    with refused(f"Chunk 0, command {index} .listMarkTo. .* must be 0"):
        check_mark(dialect, chunks)


# ------------------------------------------------ counts, total time, digests, identity


@pytest.mark.parametrize("dialect", DIALECTS)
def test_job_of_more_chunks_than_max_job_chunks_is_refused(dialect):
    assert check_mark(dialect, mark_chunks(dialect), max_job_chunks=2).chunks == 2
    with refused("mark job has 2 chunks"):
        check_mark(dialect, mark_chunks(dialect), max_job_chunks=1)


def test_mark_job_without_a_chunk_is_refused():
    with refused("mark job has 0 chunks"):
        check_mark("ezcad", [])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_job_estimated_over_max_seconds_is_refused(dialect):
    # The whole job is estimated at 119.3 ms (ezcad) or 119.2 ms (galvoplotter).
    chunks = mark_chunks(dialect)
    assert check_mark(dialect, chunks, limits=MarkLimits(max_seconds=0.120)).marks == 4
    with refused("mark job would take .* limit"):
        check_mark(dialect, chunks, limits=MarkLimits(max_seconds=0.118))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_mark_job_whose_digest_is_not_of_its_bytes_is_refused(dialect):
    job = job_of("mark", dialect, mark_chunks(dialect))
    of_the_first_chunk_only = digest_of("mark", dialect, job.chunks[:1])

    with refused("mark job's digest does not match its bytes"):
        verify.verify_mark(
            replace(job, digest=of_the_first_chunk_only), PLAN, FIELD, settings_for(dialect), LIMITS
        )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_mark_job_with_one_changed_bit_is_refused_by_its_digest(dialect):
    chunks = mark_chunks(dialect)
    job = job_of("mark", dialect, chunks)
    packet = job.chunks[0].packets[0]
    power_word = find(chunks[0], op.listMarkCurrent) * 12 + 2
    changed = packet[:power_word] + bytes([packet[power_word] ^ 0x01]) + packet[power_word + 1 :]

    with refused("mark job's digest does not match its bytes"):
        verify.verify_mark(
            replace(job, chunks=(Chunk((changed,)), job.chunks[1])),
            PLAN,
            FIELD,
            settings_for(dialect),
            LIMITS,
        )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_job_compiled_from_another_plan_is_refused(dialect):
    job = job_of("mark", dialect, mark_chunks(dialect), plan_digest="another-plan")

    with refused("plan digest"):
        verify.verify_mark(job, PLAN, FIELD, settings_for(dialect), LIMITS)


class AgreesWithAnything(str):
    """A digest that says it equals whatever it is compared with."""

    __slots__ = ()

    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False

    __hash__ = str.__hash__


@pytest.mark.parametrize(
    ("field", "value", "why"),
    [
        ("kind", "mark", "not a mark job"),
        ("dialect", "ezcad", "dialect"),
        ("digest", "whatever", "digest"),
        ("plan_digest", "whatever", "plan digest"),
    ],
)
def test_text_of_a_job_that_is_not_a_plain_string_is_refused(field, value, why):
    job = job_of("mark", "ezcad", mark_chunks("ezcad"))
    job = replace(job, **{field: AgreesWithAnything(value)})

    with refused(why):
        verify.verify_mark(job, PLAN, FIELD, settings_for("ezcad"), LIMITS)


def test_plan_whose_digest_is_not_a_plain_string_is_refused():
    plan = replace(PLAN, digest=AgreesWithAnything("whatever"))
    job = job_of("mark", "ezcad", mark_chunks("ezcad"), plan_digest="another-plan")

    with refused("plan digest"):
        verify.verify_mark(job, plan, FIELD, settings_for("ezcad"), LIMITS)


def test_preview_job_given_as_a_mark_job_is_refused():
    job = job_of("preview", "ezcad", mark_chunks("ezcad"))

    with refused("not a mark job"):
        verify.verify_mark(job, PLAN, FIELD, settings_for("ezcad"), LIMITS)


@pytest.mark.parametrize(("job_dialect", "station_dialect"), [DIALECTS, DIALECTS[::-1]])
def test_mark_job_in_another_dialect_than_the_station_speaks_is_refused(
    job_dialect, station_dialect
):
    job = job_of("mark", job_dialect, mark_chunks(job_dialect))

    with refused("dialect"):
        verify.verify_mark(job, PLAN, FIELD, settings_for(station_dialect), LIMITS)


def test_mark_packet_that_could_change_after_the_check_is_refused():
    job = job_of("mark", "ezcad", mark_chunks("ezcad"))
    soft = Chunk((bytearray(job.chunks[0].packets[0]),))

    with refused("Chunk 0, packet 0 is not exactly 3072 bytes"):
        verify.verify_mark(
            replace(job, chunks=(soft, job.chunks[1])), PLAN, FIELD, settings_for("ezcad"), LIMITS
        )


# -------------------------------------------- the conversions, against hand-worked values


def one_line_job(end_words, mark_speed: int, jump_speed: int) -> list[list[tuple[int, ...]]]:
    """An ezcad job that marks one line from the centre to ``end_words``."""
    steps = [(JUMP, CENTRE), (MARK, end_words)]
    return [
        mark_chunk("ezcad", Pen(), (1638, 500, mark_speed), steps, last=True, jump_speed=jump_speed)
    ]


SLANTED = plan_of(pass_of("slanted", 40.0, 1000.0, 40.0, [(0.0, 0.0), (10.0, -20.0)]))


def test_default_field_sends_y_in_the_first_position_word():
    # The default field is 125 mm: 524.288 units per mm, with x and y swapped. For
    # (10, -20) mm the first word is 32768 - 20 x 524.288 = 22282.24 and the second is
    # 32768 + 10 x 524.288 = 38010.88. Speeds: 1000 mm/s x 524.288 x 1.28 / 1000 = 671.09
    # and twice that, 1342.18.
    field = FieldCalibration()

    good = one_line_job((22282, 38011), 671, 1342)
    assert check_mark("ezcad", good, plan=SLANTED, field=field).marks == 1
    with refused("plan's next line"):
        check_mark("ezcad", one_line_job((38011, 22282), 671, 1342), plan=SLANTED, field=field)


@pytest.mark.parametrize(
    ("swap_xy", "flip_x", "flip_y", "words"),
    [
        # x: 10 mm x 524.288 x 1.01 = 5295.31 units. y: -20 mm x 524.288 x 0.99 = -10380.90.
        (False, False, False, (38063, 22387)),
        (False, True, False, (27473, 22387)),
        (False, False, True, (38063, 43149)),
        (False, True, True, (27473, 43149)),
        (True, False, False, (22387, 38063)),
        (True, True, True, (43149, 27473)),
    ],
)
def test_scales_flips_and_swap_follow_the_contract(swap_xy, flip_x, flip_y, words):
    field = FieldCalibration(
        scale_x=1.01, scale_y=0.99, swap_xy=swap_xy, flip_x=flip_x, flip_y=flip_y
    )

    good = one_line_job(words, 671, 1342)
    wrong = one_line_job((words[0] + 1, words[1]), 671, 1342)

    assert check_mark("ezcad", good, plan=SLANTED, field=field).marks == 1
    with refused("plan's next line"):
        check_mark("ezcad", wrong, plan=SLANTED, field=field)


@pytest.mark.parametrize(
    ("mm_s", "word"),
    [(4000, 2035), (3000, 1526), (2000, 1017), (1000, 508), (800, 407), (500, 254)],
)
def test_ezcad_speed_words_follow_ezcad2s_own_numbers(mm_s, word):
    # The contract's first test: at 397.5 galvo units per mm EZCAD2 sent these six speeds
    # as these words. mm/s x 397.5 x 1.28 / 1000, cut to a whole count, is each of them
    # exactly (ruling 7 of 2026-11-16: the recording decides; rounded, as the contract's
    # table has it, 2000 and 1000 mm/s came to 1018 and 509, one count off).
    assert word == math.floor(mm_s * 397.5 * 1.28 / 1000)
    field = FieldCalibration(field_size_mm=65536 / 397.5, swap_xy=False)
    plan = plan_of(pass_of("line", 40.0, float(mm_s), 40.0, [(0.0, 0.0), (10.0, 0.0)]))
    end = (0x8000 + 3975, 0x8000)  # 10 mm

    assert check_mark("ezcad", one_line_job(end, word, 1017), plan=plan, field=field).marks == 1
    for wrong in (word - 1, word + 1):
        with refused("no pass of the plan"):
            check_mark("ezcad", one_line_job(end, wrong, 1017), plan=plan, field=field)


def test_ezcad_takes_its_speed_unit_from_the_settings():
    # With one count per 1.0 ms the speeds are mm/s x 512 / 1000: 512, 256 and 1024.
    pen = Pen()
    chunks = [
        mark_chunk("ezcad", pen, (1638, 500, 512), STEPS_A, jump_speed=1024),
        mark_chunk("ezcad", pen, (2457, 400, 256), STEPS_B, last=True, jump_speed=1024),
    ]

    assert check_mark("ezcad", chunks, speed_tick_ms=1.0).marks == 4
    with refused("Chunk 0"):
        check_mark("ezcad", mark_chunks("ezcad"), speed_tick_ms=1.0)


@pytest.mark.parametrize("tick_ms", [1.1, 1.28, 1.5])
def test_galvoplotter_speed_words_are_at_one_millisecond_whatever_the_settings_say(tick_ms):
    # The name is from when this was so. mark_chunks("galvoplotter") holds speed words made
    # with 1 ms per count: 512, 256, 1024. They are accepted where the settings give the
    # measured tick as 1 ms, and refused at any other tick: there they would not be the
    # plan's speeds (the verifier attacker's defect V7: at 1.28 ms the board marked at 78 %
    # of the plan's speed). Changed by lmc D7: 1.1 ms in place of 0.5 ms, which is now
    # refused for being outside the band (test_speed_tick_outside_the_band_is_refused).
    assert check_mark("galvoplotter", mark_chunks("galvoplotter"), speed_tick_ms=1.0).marks == 4
    with refused("Chunk 0, command 4 .listJumpSpeed. carries"):
        check_mark("galvoplotter", mark_chunks("galvoplotter"), speed_tick_ms=tick_ms)
    with refused("Chunk 0"):
        check_mark("galvoplotter", mark_chunks("ezcad"), speed_tick_ms=tick_ms)


# What the standard galvoplotter job travels, in seconds at 1 ms per count: chunk 0 jumps
# 7240 and 512 units at 1024 and marks 2 x 10240 at 512; chunk 1 jumps 3278.39 units at
# 1024 and marks 2 x 5120 at 256. Its waits and delays add 17.64 ms whatever the tick.
GALVO_TRAVEL_S = (7240 / 1024 + 40 + 0.5 + math.hypot(2560, 2048) / 1024 + 40) / 1000


@pytest.mark.parametrize(
    ("tick_ms", "jump_word", "mark_word"), [(1.25, 1280, 640), (1.5, 1536, 768)]
)
def test_galvoplotter_times_are_at_the_measured_tick_and_never_under_one_millisecond(
    tick_ms, jump_word, mark_word
):
    # The name is from 2026-11-15, when the dialect's speed words were made for 1 ms
    # whatever the board, and the time took the longer of 1 ms and the measured tick. Now
    # the words are made at the measured tick (2000 and 1000 mm/s x 512 x tick / 1000), so
    # a chunk takes the plan's own time at any tick: here the same 38.86 ms as at 1 ms.
    # Changed by lmc D7: ticks of 1.25 and 1.5 ms in place of 0.5 and 2.0, which are now
    # refused for being outside the band (the next test but one).
    laser = (1638, 500, mark_word)
    chunk = mark_chunk("galvoplotter", Pen(), laser, STEPS_L, jump_speed=jump_word)

    report = check_mark("galvoplotter", [chunk], plan=plan_of(PASS_L), speed_tick_ms=tick_ms)

    assert report.est_seconds == pytest.approx(0.008 + 2 * 0.00508 + 2 * 0.0102 + 0.0003, abs=1e-9)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("tick_ms", [0.5, 0.99, 1.51, 2.0])
def test_speed_tick_outside_the_band_is_refused(dialect, tick_ms):
    # lmc D7: 1.0 to 1.5 ms until the tick has been measured on the controller.
    with refused("speed tick of .* ms is outside 1.0 to 1.5 ms"):
        check_mark(dialect, mark_chunks(dialect), speed_tick_ms=tick_ms)
    with refused("speed tick of .* ms is outside 1.0 to 1.5 ms"):
        check_preview(dialect, preview_commands(dialect), speed_tick_ms=tick_ms)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("open_mo_delay_ms", [0.0, 2.0, 3.99])
def test_open_oscillator_delay_under_four_milliseconds_is_refused(dialect, open_mo_delay_ms):
    # lmc D4. The chunks wait 8 ms, so only the setting itself is at fault.
    with refused("open-oscillator delay of .* ms is under the 4 ms"):
        check_mark(dialect, mark_chunks(dialect), open_mo_delay_ms=open_mo_delay_ms)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("tick_ms", [0.0, -1.0, math.nan, math.inf, None, True])
def test_speed_tick_that_is_not_a_positive_number_is_refused_in_both_dialects(dialect, tick_ms):
    with refused("controller settings are not usable"):
        check_mark(dialect, mark_chunks(dialect), speed_tick_ms=tick_ms)
    with refused("controller settings are not usable"):
        check_preview(dialect, preview_commands(dialect), speed_tick_ms=tick_ms)


def test_field_spans_65536_units_and_not_65535():
    # 40.001171875 mm x 512 is 20480.6 units, which rounds up. With 65535 units across the
    # field it would be 20480.29 and round down.
    plan = plan_of(pass_of("line", 40.0, 1000.0, 40.0, [(0.0, 0.0), (40.001171875, 0.0)]))
    job = one_line_job((0x8000 + 20481, 0x8000), 655, 1310)

    assert check_mark("ezcad", job, plan=plan).marks == 1


@pytest.mark.parametrize(("mm_s", "word"), [(200000.0, 0xFFFF), (50001.0, 32768)])
def test_speed_word_is_kept_between_1_and_the_largest_word(mm_s, word):
    # 200000 mm/s x 512 x 1.28 / 1000 comes to 131072, over the largest word. 50001 mm/s
    # is 32768.66, cut to 32768. (The slow end is in the next test: under 10 mm/s a plan
    # is refused, so a word of 1 is only reached on a very large field.)
    plan = plan_of(pass_of("line", 40.0, mm_s, 40.0, [(0.0, 0.0), (0.1, 0.0)]))
    steps = [(JUMP, CENTRE), (MARK, at(0.1, 0))]
    chunk = mark_chunk("ezcad", Pen(), (1638, 500, word), steps)

    assert check_mark("ezcad", [chunk], plan=plan).marks == 1


def test_speed_word_is_never_0():
    # A field 20 m across has 3.2768 units to the millimetre: 100 mm/s x 3.2768 x 1.28 /
    # 1000 is 0.42, which is cut to 0 and kept at 1; the jump speed, 2000 mm/s, is 8.39,
    # cut to 8. The line is 300 mm, 983.04 units.
    field = FieldCalibration(
        field_size_mm=20000.0, swap_xy=False, window_mm=(-1.0, -1.0, 5000.0, 5000.0)
    )
    plan = plan_of(pass_of("line", 40.0, 100.0, 40.0, [(0.0, 0.0), (300.0, 0.0)]))
    steps = [(JUMP, CENTRE), (MARK, (0x8000 + 983, 0x8000))]
    chunk = mark_chunk("ezcad", Pen(), (1638, 500, 1), steps, jump_speed=8)

    assert check_mark("ezcad", [chunk], plan=plan, field=field, max_chunk_s=2.0).marks == 1
    with refused("no pass of the plan"):
        zero = mark_chunk("ezcad", Pen(), (1638, 500, 2), steps, jump_speed=8)
        check_mark("ezcad", [zero], plan=plan, field=field, max_chunk_s=2.0)


@pytest.mark.parametrize(("pct", "word"), [(50.0, 2048), (100.0, 4095), (0.1, 4), (12.5, 512)])
def test_power_word_is_percent_of_4095_rounded(pct, word):
    # 50 % is 2047.5 and rounds to the even 2048, as galvoplotter's does.
    plan = plan_of(pass_of("line", pct, 1000.0, 40.0, [(0.0, 0.0), (10.0, 0.0)]))
    chunk = mark_chunk("ezcad", Pen(), (word, 500, 655), [(JUMP, CENTRE), (MARK, at(10, 0))])

    assert check_mark("ezcad", [chunk], plan=plan).marks == 1


# ------------------------------------------------- against the galvoplotter library itself


def test_galvoplotter_chunk_built_here_is_what_galvoplotter_itself_sends():
    """The hand-built galvoplotter chunk above is checked against the real library, so that
    what the verifier accepts in that dialect is what proven software puts on the wire, plus
    the commands that are ours. The library is a test oracle on the dev PC only."""
    controller = pytest.importorskip("galvo.controller")

    class Recorder(controller.GalvoController):
        """galvoplotter with its USB cut out: whatever it would write is kept instead, and
        every reply says ready and not busy. Nothing here can reach a device."""

        def __init__(self, **options) -> None:
            super().__init__(**options)
            self.written = []

        def send(self, data, read=True):
            self.written.append(bytes(data))
            return 0, 0, 0, 0x0220

    galvo = Recorder(
        galvos_per_mm=512, power=40.0, frequency=40.0, mark_speed=1000.0, travel_speed=2000.0
    )
    galvo.marking_configuration()
    galvo.goto(*at(-10, -10))
    galvo.mark(*at(10, -10))
    galvo.goto(*at(10, -9))
    galvo.mark(*at(-10, -9))
    galvo.list_delay_time(30)  # the contract's end delay
    galvo.list_fiber_open_mo(0)  # the contract's oscillator-off inside the list
    galvo.goto(*CENTRE)  # the jump home that every list of ours ends with (ruling 5)
    galvo.initial_configuration()
    sent = tuple(data for data in galvo.written if len(data) == packets.LIST_BYTES)
    theirs = [
        (opcode, *params)
        for packet in sent
        for opcode, params in packets.iter_packet(packet)
        if opcode != op.listEndOfList
    ]

    # One command of ours cannot be made with galvoplotter's calls, because its place is
    # inside what marking_configuration() writes: listFiberOpenMO(1) straight after
    # listReadyMark, where galvoplotter has opened the oscillator with the single command
    # Fiber_SetMo(1) before its list (ruling 1: the link never sends that command). Apart
    # from it the two lists are the same, command for command.
    ours = mark_chunk("galvoplotter", Pen(), laser_a("galvoplotter"), STEPS_A)
    six = [(*command, *([0] * (6 - len(command)))) for command in ours]
    assert six == [theirs[0], (op.listFiberOpenMO, 1, 0, 0, 0, 0), *theirs[1:]]
    assert check_mark("galvoplotter", [ours], plan=plan_of(PASS_A)).marks == 2
    # galvoplotter's own list never opens the oscillator itself, so it is refused here.
    job = job_from_chunks("mark", "galvoplotter", [Chunk(sent)])
    with refused("marks while the oscillator is off"):
        verify.verify_mark(job, plan_of(PASS_A), FIELD, settings_for("galvoplotter"), LIMITS)


# --------------------------------------------------- correct jobs for plans drawn at random

# Positions within 2000 galvo units (about 4 mm) of the centre, so that a chunk stays short.
# In millimetres each is a whole number of 512ths: no rounding to argue about.
near_centre = st.integers(min_value=-2000, max_value=2000)
random_paths = st.lists(st.tuples(near_centre, near_centre), min_size=1, max_size=6)
random_passes = st.lists(st.lists(random_paths, min_size=1, max_size=4), min_size=1, max_size=3)

# For up to three passes: percent, mm/s and kHz, and the same on the wire for each dialect.
RANDOM_LASERS = [
    ((40.0, 1000.0, 40.0), {"ezcad": (1638, 500, 655), "galvoplotter": (1638, 500, 512)}),
    ((60.0, 500.0, 50.0), {"ezcad": (2457, 400, 327), "galvoplotter": (2457, 400, 256)}),
    # 25 % is 1023.75, 33 kHz is a period of 606.06, 2000 mm/s is 1310.72 (cut) or 1024
    ((25.0, 2000.0, 33.0), {"ezcad": (1024, 606, 1310), "galvoplotter": (1024, 606, 1024)}),
]


@settings(max_examples=200, deadline=None)
@given(dialect=st.sampled_from(DIALECTS), shape=random_passes)
def test_correct_job_for_any_plan_is_accepted(dialect, shape):
    plan_passes, chunks, lines = [], [], 0
    for number, paths in enumerate(shape):
        (power, speed, khz), on_the_wire = RANDOM_LASERS[number]
        in_mm = [[(x / 512, y / 512) for x, y in path] for path in paths]
        plan_passes.append(pass_of(f"pass {number}", power, speed, khz, *in_mm))
        steps = []
        for path in paths:
            words = [(0x8000 + x, 0x8000 + y) for x, y in path]
            steps.append((JUMP, words[0]))
            # A point that lands on the position before it is not marked: a mark of no
            # length would hold the gate open on one spot.
            for before, word in pairwise(words):
                if word != before:
                    steps.append((MARK, word))
                    lines += 1
        # Every chunk begins at the centre and ends with a jump back to it.
        chunks.append(mark_chunk(dialect, Pen(), on_the_wire[dialect], steps))
    plan = plan_of(*plan_passes)

    if lines == 0:
        with refused("plan marks nothing"):
            check_mark(dialect, chunks, plan=plan)
    else:
        report = check_mark(dialect, chunks, plan=plan)
        assert (report.chunks, report.marks) == (len(shape), lines)


# ------------------------------------------------------------------ attacks, by the thousand


def as_the_controller_would_run_it(job: Job, dialect: str):
    """A plain model of the controller running a mark job, written apart from the
    verifier: each line it marks, with the laser settings in force and whether the
    oscillator was on and had waited; whether each chunk left the oscillator off; every
    position it goes to; every word it writes to the output port; and, for each chunk, how
    many oscillator commands its list holds and whether its command 1 is a wait of at
    least 8 ms."""
    lines, chunk_ends_dark, positions, port_words = [], [], [], []
    switches, waits_first = [], []
    position = None
    for chunk in job.chunks:
        oscillator_on = dialect == "galvoplotter"  # there the link opens it before a chunk
        if dialect == "ezcad":
            # Changed 2026-11-18 (the oscillator, EZCAD2's way): the host opens it with
            # Fiber_SetMo(1), the last write before each chunk's ExecuteList.
            oscillator_on = True
        waited = 0
        laser = {}
        records = [record for packet in chunk.packets for record in packets.iter_packet(packet)]
        switches.append(0)
        waits_first.append(
            len(records) > 1 and records[1][0] == op.listDelayTime and records[1][1][0] >= 800
        )
        for opcode, params in records:
            if opcode == op.listEndOfList:
                break  # the controller stops at the first one
            assert opcode in op.LIST_MARK
            if opcode == op.listFiberOpenMO:
                oscillator_on = params[0] != 0
                waited = 0
                switches[-1] += 1
            elif opcode == op.listDelayTime:
                waited += params[0]
            elif opcode in (op.listMarkCurrent, op.listQSwitchPeriod, op.listMarkSpeed):
                laser[opcode] = params[0]
            elif opcode == op.listWritePort:
                port_words.append(params[0])
            elif opcode == op.listJumpTo:
                position = params[:2]
                positions.append(position)
            elif opcode == op.listMarkTo:
                in_force = (
                    laser.get(op.listMarkCurrent),
                    laser.get(op.listQSwitchPeriod),
                    laser.get(op.listMarkSpeed),
                )
                lines.append((position, params[:2], in_force, oscillator_on and waited >= 800))
                position = params[:2]
                positions.append(position)
        chunk_ends_dark.append(not oscillator_on)
    return lines, chunk_ends_dark, positions, port_words, switches, waits_first


words = st.one_of(
    st.sampled_from([0, 1, 2, 30, 100, 400, 500, 799, 800, 1638, 2457, 0x7FFF, 0x8000, 0xFFFF]),
    st.sampled_from(
        sorted({word for line in PLAN_LINES for position in line for word in position})
    ),
    st.integers(min_value=0, max_value=0xFFFF),
)
list_opcodes = st.one_of(
    st.sampled_from(sorted(op.LIST_MARK)), st.integers(min_value=0x8000, max_value=0x8060)
)


def tampered(draw, commands):
    """The commands of one chunk with one thing done to one of them."""
    index = draw(st.integers(min_value=0, max_value=len(commands) - 1))
    record = [*commands[index], 0, 0, 0, 0, 0][:6]
    how = draw(st.sampled_from(["word", "opcode", "drop", "repeat", "swap", "insert", "move"]))
    if how == "word":
        record[draw(st.integers(min_value=1, max_value=5))] = draw(words)
        return swapped(commands, index, tuple(record))
    if how == "opcode":
        record[0] = draw(list_opcodes)
        return swapped(commands, index, tuple(record))
    if how == "drop":
        return without(commands, index)
    if how == "repeat":
        return inserted(commands, index, commands[index])
    if how == "swap":
        other = min(index + 1, len(commands) - 1)
        return swapped(swapped(commands, index, commands[other]), other, commands[index])
    if how == "insert":
        new = (draw(list_opcodes), draw(words), draw(words), draw(words), draw(words), draw(words))
        return inserted(commands, index, new)
    to = draw(st.integers(min_value=0, max_value=len(commands) - 1))
    return inserted(without(commands, index), to, commands[index])


@st.composite
def tampered_mark_jobs(draw):
    """The standard mark job after one to three such changes, anywhere in it."""
    dialect = draw(st.sampled_from(DIALECTS))
    chunks = mark_chunks(dialect)
    for _ in range(draw(st.integers(min_value=1, max_value=3))):
        which = draw(st.integers(min_value=0, max_value=1))
        if chunks[which]:
            chunks[which] = tampered(draw, chunks[which])
    return dialect, job_of("mark", dialect, chunks)


@settings(max_examples=800, deadline=None)
@given(tampered_mark_jobs())
def test_no_tampered_job_that_would_mark_anything_but_the_plan_is_accepted(tampered):
    dialect, job = tampered
    try:
        verify.verify_mark(job, PLAN, FIELD, settings_for(dialect), LIMITS)
    except PlanError:
        return

    ran = as_the_controller_would_run_it(job, dialect)
    lines, chunk_ends_dark, positions, port_words, switches, waits_first = ran
    assert [(start, end) for start, end, _, _ in lines] == PLAN_LINES
    assert [laser for _, _, laser, _ in lines] == [laser_a(dialect)] * 2 + [laser_b(dialect)] * 2
    assert all(oscillator_ready for _, _, _, oscillator_ready in lines)
    if dialect == "galvoplotter":
        assert chunk_ends_dark == [True, True]
    else:
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): an ezcad chunk ends with the
        # host's oscillator still on, and the host closes it with Fiber_SetMo(0) once the
        # chunk has ended. What the list must do instead: never switch the oscillator, and
        # begin with the whole open-oscillator wait. Until then this asserted that each
        # chunk closed the oscillator itself.
        assert switches == [0, 0]
        assert waits_first == [True, True]
    assert all(WINDOW_LOW <= word <= WINDOW_HIGH for position in positions for word in position)
    assert set(port_words) <= ({0} if dialect == "ezcad" else {0, 1})


@settings(max_examples=300, deadline=None)
@given(
    dialect=st.sampled_from(DIALECTS),
    index=st.integers(min_value=0, max_value=20),
    record=st.tuples(st.integers(min_value=0, max_value=0xFFFF), words, words, words, words, words),
)
def test_no_tampered_preview_that_could_do_more_than_move_the_red_dot_is_accepted(
    dialect, index, record
):
    job = with_record(job_of("preview", dialect, [preview_commands(dialect)]), index, record)
    try:
        verify.verify_preview(job, FIELD, settings_for(dialect))
    except PlanError:
        return

    for opcode, params in packets.iter_packet(job.chunks[0].packets[0]):
        assert opcode in op.LIST_PREVIEW
        if opcode == op.listWritePort:
            assert params[0] in (0, LIGHT)
        if opcode == op.listJumpTo:
            assert WINDOW_LOW <= params[0] <= WINDOW_HIGH
            assert WINDOW_LOW <= params[1] <= WINDOW_HIGH


@settings(max_examples=100, deadline=None)
@given(noise=st.binary(min_size=3072, max_size=3072), dialect=st.sampled_from(DIALECTS))
def test_random_bytes_are_refused_with_a_plan_error_and_nothing_else(noise, dialect):
    as_mark = job_from_chunks("mark", dialect, [Chunk((noise,))])
    as_preview = job_from_chunks("preview", dialect, [Chunk((noise,))])

    with pytest.raises(PlanError):
        verify.verify_mark(as_mark, PLAN, FIELD, settings_for(dialect), LIMITS)
    with pytest.raises(PlanError):
        verify.verify_preview(as_preview, FIELD, settings_for(dialect))


# ================================================ the rules that are new on 2026-11-16
#
# Each comes from a defect the five verifiers reported, or from the designer's rulings on
# them. Where a rule replaced an older one, the older test above says so at its top.


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_that_does_not_end_with_a_jump_to_the_centre_is_refused(dialect):
    # Ruling 5: every list ends with a jump to the centre, so that the next list starts
    # from a known point.
    chunks = mark_chunks(dialect)
    home = len(chunks[0]) - 1
    assert chunks[0][home][:3] == (op.listJumpTo, *CENTRE)

    with refused("Chunk 0 does not end with a jump to the centre"):
        check_mark(dialect, [without(chunks[0], home), chunks[1]])
    elsewhere = swapped(chunks[0], home, Pen(at(-10, -9)).moves([(JUMP, at(1, 1))])[0])
    with refused("Chunk 0 does not end with a jump to the centre"):
        check_mark(dialect, [elsewhere, chunks[1]])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_that_ends_at_the_centre_by_a_mark_is_refused(dialect):
    # The last move must be the jump: a chunk whose last line happens to end at the centre
    # still jumps there, with a length of 0.
    line = pass_of("line", 40.0, 1000.0, 40.0, [(-10.0, 0.0), (0.0, 0.0)])
    steps = [(JUMP, at(-10, 0)), (MARK, at(0, 0))]
    chunk = mark_chunk(dialect, Pen(), laser_a(dialect), steps)
    assert chunk[-1] == (op.listJumpTo, *CENTRE, 0, 0)

    assert check_mark(dialect, [chunk], plan=plan_of(line)).marks == 1
    with refused("Chunk 0 does not end with a jump to the centre"):
        check_mark(dialect, [chunk[:-1]], plan=plan_of(line))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_that_does_not_end_with_a_jump_to_the_centre_is_refused(dialect):
    commands = preview_commands(dialect)

    with refused("preview does not end with a jump to the centre"):
        check_preview(dialect, commands[:-1])


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("wrong", [0, 7236, 7245, 0xFFFF])
def test_first_jump_of_a_preview_must_say_its_true_length_from_the_centre(dialect, wrong):
    # The defects D1 and EZ-2: a list's first jump was measured from an assumed position
    # and checked by nobody. It is measured from the centre, where every list begins.
    commands = preview_commands(dialect)
    index = find(commands, op.listJumpTo)
    opcode, first, second, angle, length = commands[index]
    assert length == 7240  # hypot(5120, 5120) is 7240.77

    with refused(f"Chunk 0, command {index} .listJumpTo. gives its length"):
        check_preview(dialect, swapped(commands, index, (opcode, first, second, angle, wrong)))


# ------------------------------------------------ the preview of a plan: two lists
#
# Since 2026-11-19 (owner requirement: the red box must not go back to the centre every
# second; EZCAD2's does not, by the A12 recording) a plan's preview is two lists: the
# lead-in, from the centre to the outline's first point and round it in whole loops, and
# the loop list, which begins and ends on that first point. Until then it was one list,
# centre to centre, and the tests below were written for that list; each now holds the
# same thing of the two lists, and none was dropped. A job of one list, centre to centre,
# is still what a commissioning jump list is, and every test above still holds it to the
# old rules.


# The outline is 70 mm round: 23 ms a loop at 3000 mm/s. Since 2026-11-19 each list of a
# two-list preview must last at least 50 ms (verify.MIN_PREVIEW_LIST_S), so the lists
# these helpers build go round three times unless told otherwise (they went round once).


def preview_head(dialect: str) -> list[tuple[int, ...]]:
    commands = preview_commands(dialect)
    return commands[: find(commands, op.listJumpTo)]


def lead_in_commands(dialect: str, *, loops: int = 3, outline=OUTLINE, extra=()):
    """A preview's first list: from the centre to the outline's first point, ``loops`` times
    round the outline, then any ``extra`` positions. No jump home."""
    steps = [(JUMP, outline[0])]
    steps += [(JUMP, corner) for _ in range(loops) for corner in [*outline[1:], outline[0]]]
    steps += [(JUMP, position) for position in extra]
    return [*preview_head(dialect), *Pen().moves(steps)]


def loop_commands(dialect: str, *, loops: int = 3, outline=OUTLINE, start=None, extra=()):
    """A preview's loop list: from the outline's first point (or ``start``), ``loops`` times
    round the outline, then any ``extra`` positions. No jump home."""
    steps = [(JUMP, corner) for _ in range(loops) for corner in [*outline[1:], outline[0]]]
    steps += [(JUMP, position) for position in extra]
    return [*preview_head(dialect), *Pen(start or outline[0]).moves(steps)]


def preview_pair(dialect: str, *, lead_in_loops: int = 3, loops: int = 3):
    return [
        lead_in_commands(dialect, loops=lead_in_loops),
        loop_commands(dialect, loops=loops),
    ]


def check_preview_of(plan, dialect: str, lists, field=FIELD) -> verify.VerifyReport:
    """Check a preview's lists together with its plan, as ``SafeLink.prepare`` does."""
    job = job_of("preview", dialect, lists, plan.digest)
    return verify.verify_preview(job, field, settings_for(dialect), plan)


def check_list(dialect: str, lists, index: int, start, plan=None, field=FIELD):
    """Check one list of a preview from a stated start, as SafeLink does."""
    job = job_of("preview", dialect, lists, PLAN.digest if plan is None else plan.digest)
    return verify.verify_preview_list(job, index, start, field, settings_for(dialect), plan=plan)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(("lead_in_loops", "loops"), [(3, 3), (4, 3), (3, 7), (7, 7)])
def test_preview_of_the_plans_own_outline_is_accepted_with_its_plan(dialect, lead_in_loops, loops):
    # Ruling 8 (the verifier attacker's defect V2). PLAN's outline is OUTLINE, the
    # rectangle that the two lists trace.
    lists = preview_pair(dialect, lead_in_loops=lead_in_loops, loops=loops)
    report = check_preview_of(PLAN, dialect, lists)

    assert report.chunks == 2
    assert report.jumps == 1 + 4 * lead_in_loops + 4 * loops
    # The lead-in from the centre to the first corner; the loop list from there to there.
    assert report.list_starts == (CENTRE, OUTLINE[0])
    assert report.list_ends == (OUTLINE[0], OUTLINE[0])
    # And each list by itself, from the start SafeLink states for it.
    lead_in = check_list(dialect, lists, 0, CENTRE, PLAN)
    loop = check_list(dialect, lists, 1, OUTLINE[0], PLAN)
    assert (lead_in.jumps, loop.jumps) == (1 + 4 * lead_in_loops, 4 * loops)
    assert report.est_seconds == pytest.approx(lead_in.est_seconds + loop.est_seconds)
    assert report.longest_chunk_seconds == max(lead_in.est_seconds, loop.est_seconds)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_of_a_plan_must_be_the_two_lists(dialect):
    # The one list of before 2026-11-19, centre to centre, is still a fine jump list, but
    # no longer the preview of a plan: it would take the red dot back to the centre.
    one = [preview_commands(dialect)]
    assert verify.verify_preview(job_of("preview", dialect, one), FIELD, settings_for(dialect))
    with refused("preview of a plan must be two lists"):
        check_preview_of(PLAN, dialect, one)
    with refused("preview of a plan must be two lists"):
        check_list(dialect, one, 0, CENTRE, PLAN)
    # Nor the lead-in alone, nor the loop list alone.
    with refused("preview of a plan must be two lists"):
        check_preview_of(PLAN, dialect, [lead_in_commands(dialect)])
    with refused("preview of a plan must be two lists"):
        check_preview_of(PLAN, dialect, [loop_commands(dialect)])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_lists_in_the_other_order_are_refused(dialect):
    lead_in, loop = preview_pair(dialect)

    # The loop list first: its first jump is measured from the first corner, not the centre.
    with refused("Chunk 0, command .* .listJumpTo. gives its length"):
        check_preview_of(PLAN, dialect, [loop, lead_in])
    with refused("Chunk 0, command .* .listJumpTo. gives its length"):
        verify.verify_preview(
            job_of("preview", dialect, [loop, lead_in]), FIELD, settings_for(dialect)
        )
    # The lead-in twice: the second would jump "from the centre" with the beam on the corner.
    with refused("Chunk 1, command .* .listJumpTo. gives its length"):
        check_preview_of(PLAN, dialect, [lead_in, lead_in])
    # The loop list twice: there is no lead-in to bring the beam to the outline.
    with refused("Chunk 0, command .* .listJumpTo. gives its length"):
        check_preview_of(PLAN, dialect, [loop, loop])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_of_another_outline_is_refused_with_its_plan(dialect):
    # The same rectangle 2 mm to the right: two fine jump lists, but not this plan's
    # outline. The preview's plan digest is only a label; nothing but this check ties the
    # red dot the operator watches to what will be marked.
    shifted = [(x + 1024, y) for x, y in OUTLINE]
    lists = [
        lead_in_commands(dialect, outline=shifted),
        loop_commands(dialect, outline=shifted),
    ]
    as_jump_lists = verify.verify_preview(
        job_of("preview", dialect, lists), FIELD, settings_for(dialect)
    )
    assert as_jump_lists.jumps == 25  # as jump lists they pass

    with refused("first list does not trace this plan's outline"):
        check_preview_of(PLAN, dialect, lists)
    # Each list is held to the outline by itself: the right lead-in with the shifted loop
    # list is refused for where that loop list begins and ends.
    with refused("Chunk 1, command .* .listJumpTo. gives its length"):
        check_preview_of(PLAN, dialect, [lead_in_commands(dialect), lists[1]])
    with refused("loop list begins on the outline's first point"):
        check_list(dialect, [lead_in_commands(dialect), lists[1]], 1, shifted[0], PLAN)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "route",
    [
        [OUTLINE[0], OUTLINE[1], OUTLINE[2], OUTLINE[3]],  # not closed
        [OUTLINE[0], OUTLINE[3], OUTLINE[2], OUTLINE[1], OUTLINE[0]],  # backwards
        [OUTLINE[1], OUTLINE[2], OUTLINE[3], OUTLINE[0], OUTLINE[1]],  # another start
        [OUTLINE[0], OUTLINE[1], OUTLINE[2], OUTLINE[0]],  # a corner cut
        [OUTLINE[0]],  # no loop at all
        # The list of before 2026-11-19: round once and home to the centre.
        [OUTLINE[0], OUTLINE[1], OUTLINE[2], OUTLINE[3], OUTLINE[0], CENTRE],
        # Through the centre on the way round.
        [OUTLINE[0], OUTLINE[1], CENTRE, OUTLINE[2], OUTLINE[3], OUTLINE[0]],
    ],
)
def test_lead_in_that_goes_round_the_outline_otherwise_is_refused_with_its_plan(dialect, route):
    lead_in = [*preview_head(dialect), *Pen().moves([(JUMP, position) for position in route])]
    # The loop list is right, and begins where this lead-in ends, wherever that is.
    loop = loop_commands(dialect, start=route[-1])

    with refused("first list does not trace this plan's outline"):
        check_preview_of(PLAN, dialect, [lead_in, loop])
    with refused("first list does not trace this plan's outline"):
        check_list(dialect, [lead_in, loop], 0, CENTRE, PLAN)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "route",
    [
        [OUTLINE[3], OUTLINE[2], OUTLINE[1], OUTLINE[0]],  # backwards
        [OUTLINE[1], OUTLINE[2], OUTLINE[0]],  # a corner cut
        [OUTLINE[1], OUTLINE[0]],  # back and forth along one side
        # Round once and then half a loop more and back: ends on the first corner.
        [*OUTLINE[1:], OUTLINE[0], OUTLINE[1], OUTLINE[0]],
        # Home to the centre in the middle, as the old list went at its end.
        [OUTLINE[1], OUTLINE[2], CENTRE, OUTLINE[3], OUTLINE[0]],
        [*OUTLINE[1:], OUTLINE[0], CENTRE, OUTLINE[0]],
    ],
)
def test_loop_list_that_goes_round_the_outline_otherwise_is_refused_with_its_plan(dialect, route):
    # Every one of these begins and ends on the outline's first corner, with true lengths,
    # so as a jump list it passes; only the plan's outline refuses it.
    # Six times over, so that the list lasts long enough to be a preview list at all
    # (verify.MIN_PREVIEW_LIST_S, since 2026-11-19); each route ends where it begins.
    loop = [*preview_head(dialect), *Pen(OUTLINE[0]).moves([(JUMP, to) for to in route * 6])]
    lists = [lead_in_commands(dialect), loop]
    assert verify.verify_preview(job_of("preview", dialect, lists), FIELD, settings_for(dialect))

    with refused("loop list does not trace this plan's outline"):
        check_preview_of(PLAN, dialect, lists)
    with refused("loop list does not trace this plan's outline"):
        check_list(dialect, lists, 1, OUTLINE[0], PLAN)


def test_preview_with_its_plan_is_trimmed_for_the_red_pointer():
    # The red pointer's trim, as the contract gives it: x scaled by 1.1 and shifted 1 mm,
    # then mapped as any point. (-10, -10) mm becomes (-10, -10) x (1.1, 1) + (1, 0).
    field = replace(FIELD, red_scale=(1.1, 1.0), red_offset_mm=(1.0, 0.0))
    trimmed = [at(x * 1.1 + 1.0, y) for x, y in PLAN.preview]
    lists = [
        lead_in_commands("ezcad", outline=trimmed),
        loop_commands("ezcad", outline=trimmed),
    ]

    report = check_preview_of(PLAN, "ezcad", lists, field)
    assert report.jumps == 25
    assert report.list_ends == (trimmed[0], trimmed[0])
    with refused("does not trace this plan's outline"):
        check_preview_of(PLAN, "ezcad", preview_pair("ezcad"), field)
    # The loop list of the untrimmed outline is refused by itself too. (This trim leaves the
    # first corner where it was, -10 x 1.1 + 1 = -10, so it is the route that is refused.)
    assert trimmed[0] == OUTLINE[0]
    with refused("loop list does not trace this plan's outline"):
        check_list("ezcad", preview_pair("ezcad"), 1, OUTLINE[0], PLAN, field)


def test_preview_with_a_plan_of_another_digest_is_refused():
    job = job_of("preview", "ezcad", preview_pair("ezcad"), "another-plan")

    with refused("preview's plan digest is not this plan's digest"):
        verify.verify_preview(job, FIELD, settings_for("ezcad"), PLAN)
    for index, start in enumerate((CENTRE, OUTLINE[0])):
        with refused("preview's plan digest is not this plan's digest"):
            verify.verify_preview_list(job, index, start, FIELD, settings_for("ezcad"), plan=PLAN)
    assert verify.verify_preview(job, FIELD, settings_for("ezcad")).jumps == 25  # as jump lists


def test_preview_with_a_plan_that_has_no_outline_is_refused():
    bare = replace(PLAN, preview=())
    with refused("plan has no outline"):
        check_preview_of(bare, "ezcad", preview_pair("ezcad"))


# ---------------------------------------------- where a preview list begins and ends
#
# Added 2026-11-19. The verifier is told where the beam is when a preview list begins, and
# works every length out again from there.


@pytest.mark.parametrize("dialect", DIALECTS)
def test_lead_in_is_checked_from_the_centre_and_from_nowhere_else(dialect):
    lists = preview_pair(dialect)
    assert check_list(dialect, lists, 0, CENTRE).list_ends == (OUTLINE[0],)

    for start in (OUTLINE[0], OUTLINE[1], (0x8000, 0x8001), (0, 0)):
        with refused("first list of a preview begins at the centre"):
            check_list(dialect, lists, 0, start)
        with refused("first list of a preview begins at the centre"):
            check_list(dialect, lists, 0, start, PLAN)
    # Nor does a jump list of one chunk begin anywhere else.
    with refused("first list of a preview begins at the centre"):
        check_list(dialect, [preview_commands(dialect)], 0, OUTLINE[0])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_loop_list_claiming_a_start_it_does_not_have_is_refused(dialect):
    lists = preview_pair(dialect)
    assert check_list(dialect, lists, 1, OUTLINE[0]).list_ends == (OUTLINE[0],)

    # From the centre, where the beam would be had the lead-in not run (or after a stop and
    # the harmless list): the loop list's first jump is one side long, 10240 units, but
    # from the centre to that corner is 7240.
    with refused("Chunk 1, command .* .listJumpTo. gives its length as 10240"):
        check_list(dialect, lists, 1, CENTRE)
    # From any other corner, and from a few units off the right one.
    for start in (OUTLINE[1], OUTLINE[2], OUTLINE[3], (OUTLINE[0][0] + 4, OUTLINE[0][1])):
        with refused("Chunk 1, command .* .listJumpTo. gives its length"):
            check_list(dialect, lists, 1, start)
    # With the plan the start itself is held to the outline's first point.
    for start in (CENTRE, OUTLINE[1]):
        with refused("loop list begins on the outline's first point"):
            check_list(dialect, lists, 1, start, PLAN)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_loop_list_whose_first_length_fits_a_false_start_is_refused_by_where_it_ends(dialect):
    # The length word alone does not pin the start: (10, 10) mm is as far from the second
    # corner (10, -10) as the first corner (-10, -10) is, 10240 units, and within 3 units so
    # are the points next to the first corner. The list ends on the first corner, which is
    # not where it was said to begin.
    lists = preview_pair(dialect)
    mirror = at(10, 10)
    near = (OUTLINE[0][0] + 3, OUTLINE[0][1])
    for start in (mirror, near, (OUTLINE[0][0], OUTLINE[0][1] + 1)):
        with refused("loop list begins at .* but ends at .*: it must end where it begins"):
            check_list(dialect, lists, 1, start)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("extra", [[CENTRE], [OUTLINE[1]], [at(3, 3)]])
def test_loop_list_that_ends_elsewhere_than_it_begins_is_refused(dialect, extra):
    # A loop list that ends at the centre, on another corner or anywhere else cannot be run
    # again: its first jump would be false the second time.
    lists = [lead_in_commands(dialect), loop_commands(dialect, extra=extra)]

    with refused("loop list begins at .* but ends at .*: it must end where it begins"):
        verify.verify_preview(job_of("preview", dialect, lists), FIELD, settings_for(dialect))
    with refused("loop list begins at .* but ends at .*: it must end where it begins"):
        check_list(dialect, lists, 1, OUTLINE[0])
    with refused("loop list"):
        check_preview_of(PLAN, dialect, lists)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_lead_in_may_end_anywhere_and_the_loop_list_is_checked_from_there(dialect):
    # Without a plan (a commissioning trace) the lead-in ends wherever its last jump goes,
    # and the whole job is right only if the loop list begins and ends on that position.
    lead_in = lead_in_commands(dialect, extra=[at(3, 3)])
    good = loop_commands(dialect, start=at(3, 3), extra=[at(3, 3)])
    report = verify.verify_preview(
        job_of("preview", dialect, [lead_in, good]), FIELD, settings_for(dialect)
    )
    assert report.list_starts == (CENTRE, at(3, 3))
    assert report.list_ends == (at(3, 3), at(3, 3))

    # The loop list of the outline's first corner does not follow this lead-in.
    with refused("Chunk 1, command .* .listJumpTo. gives its length"):
        verify.verify_preview(
            job_of("preview", dialect, [lead_in, loop_commands(dialect)]),
            FIELD,
            settings_for(dialect),
        )


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("wrong", [0, 10236, 10244, 0xFFFF])
def test_first_jump_of_a_loop_list_must_say_its_true_length_from_its_start(dialect, wrong):
    # 0xFFFF is what the harmless list's jump says, "from anywhere"; a preview list may not.
    lists = preview_pair(dialect)
    index = find(lists[1], op.listJumpTo)
    opcode, first, second, angle, length = lists[1][index]
    assert length == 10240
    lists[1] = swapped(lists[1], index, (opcode, first, second, angle, wrong))

    with refused(f"Chunk 1, command {index} .listJumpTo. gives its length"):
        verify.verify_preview(job_of("preview", dialect, lists), FIELD, settings_for(dialect))
    with refused(f"Chunk 1, command {index} .listJumpTo. gives its length"):
        check_list(dialect, lists, 1, OUTLINE[0])


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize(
    ("command", "why"),
    [
        ((op.listMarkTo, 0x8000, 0x8000, 0, 0), "is not allowed in a preview"),
        ((op.listFiberOpenMO, 1), "is not allowed in a preview"),
        ((op.listFiberOpenMO, 0), "is not allowed in a preview"),
        ((op.listMarkCurrent, 100), "is not allowed in a preview"),
        ((op.listQSwitchPeriod, 500), "is not allowed in a preview"),
        ((op.listLaserOnPoint, 100), "never sends"),
        ((op.listWritePort, 0x0001), "writes 0x0001 to the output port"),
        ((op.listWritePort, LIGHT | 0x0001), "to the output port"),
        ((op.listWritePort, 0xFFFF), "to the output port"),
    ],
)
def test_mark_or_port_write_in_either_list_of_a_preview_is_refused(dialect, which, command, why):
    # Everything a preview may not hold is refused in the lead-in and in the loop list
    # alike, with the plan and without, in the whole job and in the one list.
    lists = preview_pair(dialect)
    index = find(lists[which], op.listJumpTo, 1)
    lists[which] = inserted(lists[which], index, command)
    start = (CENTRE, OUTLINE[0])[which]

    with refused(f"Chunk {which}, command {index} .* {why}"):
        verify.verify_preview(job_of("preview", dialect, lists), FIELD, settings_for(dialect))
    with refused(f"Chunk {which}, command {index} .* {why}"):
        check_preview_of(PLAN, dialect, lists)
    with refused(f"Chunk {which}, command {index} .* {why}"):
        check_list(dialect, lists, which, start)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("which", [0, 1])
def test_either_list_of_a_preview_must_set_its_own_jump_speed_and_start_with_ready_mark(
    dialect, which
):
    # The loop list relies on nothing the lead-in left behind but the beam's position.
    lists = preview_pair(dialect)
    speed = find(lists[which], op.listJumpSpeed)
    bare = list(lists)
    bare[which] = without(lists[which], speed)
    with refused(f"Chunk {which}, command .* jumps before this chunk has set listJumpSpeed"):
        verify.verify_preview(job_of("preview", dialect, bare), FIELD, settings_for(dialect))
    headless = list(lists)
    headless[which] = lists[which][1:]
    with refused(f"Chunk {which}, command 0 .* is the first command, which must be listReadyMark"):
        verify.verify_preview(job_of("preview", dialect, headless), FIELD, settings_for(dialect))


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("which", [0, 1])
def test_either_list_of_a_preview_must_stay_inside_the_window_and_must_jump(dialect, which):
    outside = (WINDOW_HIGH + 1, 0x8000)
    lists = preview_pair(dialect)
    if which == 0:
        lists[0] = lead_in_commands(dialect, extra=[outside, OUTLINE[0]])
    else:
        lists[1] = loop_commands(dialect, extra=[outside, OUTLINE[0]])
    with refused(f"Chunk {which}, command .* is outside the field window"):
        verify.verify_preview(job_of("preview", dialect, lists), FIELD, settings_for(dialect))

    still = preview_pair(dialect)
    still[which] = preview_head(dialect)
    with refused(f"List {which} of the preview holds no jump"):
        verify.verify_preview(job_of("preview", dialect, still), FIELD, settings_for(dialect))


def test_start_of_a_preview_list_must_be_two_position_words():
    lists = preview_pair("ezcad")
    for start in (
        None,
        OUTLINE[0][0],
        list(OUTLINE[0]),
        (1.0, 2.0),
        (True, 5),
        (-1, 5),
        (70000, 5),
    ):
        with refused("start position .* of a preview list is not two position words"):
            check_list("ezcad", lists, 1, start)
    for index in (2, -1, True, None, 1.0):
        with refused("preview job has 2 lists; there is no list"):
            check_list("ezcad", lists, index, CENTRE)
    with refused("preview job has 1 list; there is no list 1"):
        check_list("ezcad", [preview_commands("ezcad")], 1, CENTRE)


def test_one_list_of_a_preview_is_not_accepted_out_of_a_job_with_a_wrong_digest():
    job = job_of("preview", "ezcad", preview_pair("ezcad"))
    assert verify.verify_preview_list(job, 1, OUTLINE[0], FIELD, settings_for("ezcad"))
    # A byte changed in the other list: this list's bytes are as they were.
    changed = bytearray(job.chunks[0].packets[0])
    changed[100] ^= 0x01
    tampered = replace(job, chunks=(Chunk((bytes(changed),)), job.chunks[1]))

    with refused("preview job's digest does not match its bytes"):
        verify.verify_preview_list(tampered, 1, OUTLINE[0], FIELD, settings_for("ezcad"))
    with refused("preview job's digest does not match its bytes"):
        verify.verify_preview(tampered, FIELD, settings_for("ezcad"))


def test_report_of_one_list_and_of_a_jump_list_say_where_they_begin_and_end():
    one = check_preview("ezcad", preview_commands("ezcad"))
    assert (one.list_starts, one.list_ends) == ((CENTRE,), (CENTRE,))
    assert one.chunks == 1


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("mm_s", [0.2, 5.0, 9.99])
def test_mark_speed_under_the_floor_is_refused(dialect, mm_s):
    # Ruling 9 (the verifier attacker's defect V3; research report 10, hazard H18): a beam
    # that hardly moves is a fire. The shared types carry no floor, so it is the constant
    # verify.MIN_MARK_SPEED_MM_S, 10 mm/s.
    assert verify.MIN_MARK_SPEED_MM_S == 10.0
    slow = pass_of("slow", 40.0, mm_s, 40.0, [(0.0, 0.0), (0.1, 0.0)])
    word = max(math.floor(mm_s * 512 * TICK_MS[dialect] / 1000), 1)
    chunk = mark_chunk(dialect, Pen(), (1638, 500, word), [(JUMP, CENTRE), (MARK, at(0.1, 0))])

    with refused("mark speed of .* at least 10.0 mm/s"):
        check_mark(dialect, [chunk], plan=plan_of(slow))


@pytest.mark.parametrize("dialect", DIALECTS)
def test_mark_speed_at_the_floor_is_accepted(dialect):
    floor = pass_of("slow", 40.0, 10.0, 40.0, [(0.0, 0.0), (0.1, 0.0)])
    word = math.floor(10.0 * 512 * TICK_MS[dialect] / 1000)  # 6 in ezcad, 5 in galvoplotter
    chunk = mark_chunk(dialect, Pen(), (1638, 500, word), [(JUMP, CENTRE), (MARK, at(0.1, 0))])

    assert check_mark(dialect, [chunk], plan=plan_of(floor)).marks == 1


@pytest.mark.parametrize("dialect", DIALECTS)
def test_chunk_limit_over_the_ceiling_is_refused_whatever_the_settings_say(dialect):
    # The verifier attacker's defect V9: rule S9 promises about a second, and that must not
    # rest on a setting alone. verify.MAX_CHUNK_S is 2 s.
    assert verify.MAX_CHUNK_S == 2.0
    assert check_mark(dialect, mark_chunks(dialect), max_chunk_s=2.0).marks == 4
    for too_long in (2.001, 30.0):
        with refused("controller settings are not usable: max_chunk_s"):
            check_mark(dialect, mark_chunks(dialect), max_chunk_s=too_long)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_line_of_the_plan_with_no_length_on_the_wire_is_not_marked(dialect):
    # The galvoplotter oracle's defect D3. (1, 2.0005) mm lands on the wire position of
    # (1, 2) mm. The plan's path has three points; the job marks one line.
    stutter = pass_of("stutter", 40.0, 1000.0, 40.0, [(1.0, 2.0), (1.0, 2.0005), (6.0, 2.0005)])
    steps = [(JUMP, at(1, 2)), (MARK, at(6, 2))]
    chunk = mark_chunk(dialect, Pen(), laser_a(dialect), steps)

    assert check_mark(dialect, [chunk], plan=plan_of(stutter)).marks == 1
    with_the_dot = mark_chunk(
        dialect, Pen(), laser_a(dialect), [(JUMP, at(1, 2)), (MARK, at(1, 2)), (MARK, at(6, 2))]
    )
    with refused("Chunk 0, command .* .listMarkTo. marks from"):
        check_mark(dialect, [with_the_dot], plan=plan_of(stutter))


# =========================================================================== independence


def test_the_verifier_imports_neither_the_compiler_nor_the_dialect():
    """Added after review (2026-11-18). The verifier and the compiler must stay independent
    (AGENTS.md; the contract's ``verify.py``): ``verify.py`` keeps its own copies of the
    conversions on purpose, so a mistake in the compiler or the dialect table cannot hide
    in the check of its own output. Read from verify.py's own source: every module it
    imports, by any form of import, is the standard library or one of errors, model,
    opcodes and packets, and none is the compiler or the dialect; and it imports nothing
    by name at run time."""
    tree = ast.parse(Path(verify.__file__).read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "verify.py has a relative import"
            found.add(node.module or "")
            if node.module == "laserstation.lmc":  # the package: what it gives are modules
                found.update(f"laserstation.lmc.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert called not in ("__import__", "import_module"), "verify.py imports at run time"
    ours = {name for name in found if name.split(".")[0] == "laserstation"}
    assert not {name for name in ours if name.split(".")[-1] in ("compiler", "dialect")}, ours
    allowed = {
        "laserstation.errors",
        "laserstation.model",
        "laserstation.lmc",
        "laserstation.lmc.opcodes",
        "laserstation.lmc.packets",
    }
    assert ours <= allowed, ours - allowed


# ------------------------------------------------- how long a preview list must last
#
# Added 2026-11-19, after review. SafeLink knows where the beam rests only from having seen
# the board run a list, so each list of a two-list preview must last long enough to be seen
# running: at least verify.MIN_PREVIEW_LIST_S by the verifier's own estimate. (On this B4
# every ExecuteList reply showed BUSY, even for a list of 0.4 ms: defence in depth.)


def with_wait(commands, counts: int):
    """The list with a wait of ``counts`` x 10 us before its first jump."""
    return inserted(commands, find(commands, op.listJumpTo), (op.listDelayTime, counts))


def test_the_floor_on_a_preview_list_is_fifty_milliseconds():
    assert verify.MIN_PREVIEW_LIST_S == 0.05


@pytest.mark.parametrize("which", [0, 1])
def test_preview_list_just_under_the_floor_is_refused(which):
    # ezcad, no jump delay. Twice round the 70 mm outline at 3000 mm/s is 46.7 ms (the
    # lead-in's jump from the centre adds 4.7 ms: 51.4 ms). A wait before the first jump
    # brings a list to just under 50 ms, and to just over.
    settings_ = settings_for("ezcad")
    good = preview_pair("ezcad")
    start = (CENTRE, OUTLINE[0])[which]
    if which == 0:
        short = lead_in_commands("ezcad", loops=1)  # 28.0 ms
        under, over = with_wait(short, 2190), with_wait(short, 2210)  # 49.9 and 50.1 ms
    else:
        short = loop_commands("ezcad", loops=2)  # 46.7 ms
        under, over = with_wait(short, 320), with_wait(short, 340)  # 49.9 and 50.1 ms
    for name, lists in (("under", under), ("over", over)):
        pair = list(good)
        pair[which] = lists
        job = job_of("preview", "ezcad", pair, PLAN.digest)
        if name == "over":
            report = verify.verify_preview_list(job, which, start, FIELD, settings_)
            assert 0.050 <= report.est_seconds < 0.0503
            assert verify.verify_preview(job, FIELD, settings_)
            continue
        with refused(f"List {which} of the preview would last about 49.* ms, under the 50 ms"):
            verify.verify_preview_list(job, which, start, FIELD, settings_)
        with refused(f"List {which} of the preview would last about 49.* ms, under the 50 ms"):
            verify.verify_preview(job, FIELD, settings_)


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("which", [0, 1])
def test_preview_of_a_plan_with_a_short_list_is_refused(dialect, which):
    # Once round: a right preview of the plan in every other way.
    lists = preview_pair(dialect)
    lists[which] = (lead_in_commands if which == 0 else loop_commands)(dialect, loops=1)

    with refused(f"List {which} of the preview would last about .* ms, under the 50 ms"):
        check_preview_of(PLAN, dialect, lists)
    with refused(f"List {which} of the preview would last about .* ms, under the 50 ms"):
        check_list(dialect, lists, which, (CENTRE, OUTLINE[0])[which], PLAN)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_preview_of_a_tiny_outline_is_refused_however_many_loops_fill_the_packet(dialect):
    # A 0.1 mm box, as the reviewer's example: 0.4 mm round, and a packet holds some 60
    # loops of it: 8 ms at 3000 mm/s (25 ms at 1000). Every length is true and each list
    # begins and ends as it must; only its time refuses it.
    box = [at(0, 0), at(0.1, 0), at(0.1, 0.1), at(0, 0.1)]
    lists = [
        lead_in_commands(dialect, loops=60, outline=box),
        loop_commands(dialect, loops=60, outline=box),
    ]

    with refused("List 0 of the preview would last about .* ms, under the 50 ms"):
        verify.verify_preview(job_of("preview", dialect, lists), FIELD, settings_for(dialect))
    with refused("List 1 of the preview would last about .* ms, under the 50 ms"):
        check_list(dialect, lists, 1, box[0])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_jump_list_of_one_chunk_has_no_floor(dialect):
    # A commissioning jump list, centre to centre, may be short: the link's own harmless
    # list is one jump. Once round the outline is 33 ms.
    report = check_preview(dialect, preview_commands(dialect))
    assert report.est_seconds < verify.MIN_PREVIEW_LIST_S
