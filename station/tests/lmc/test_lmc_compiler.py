"""Tests for laserstation.lmc.compiler: chunking, the exact lists, the estimate, the digest.

The compiler is untrusted (the verifier checks its bytes), but rule S9 rests on its chunks:
each one a complete list that marks for at most ``max_chunk_s`` and ends by itself. In
galvoplotter the list also opens and closes the oscillator itself. In ezcad, since
2026-11-18, the host does that instead, as EZCAD2 does on this B4 (commissioning step A12):
Fiber_SetMo(1) just before the list runs, Fiber_SetMo(0) once it has ended, and no
oscillator command in the list. The expected lists below are written out by hand.
"""

from __future__ import annotations

import ast
import hashlib
import math
import struct
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from laserstation.errors import PlanError
from laserstation.lmc import compiler, dialect
from laserstation.lmc import opcodes as op
from laserstation.lmc.packets import LIST_BYTES, encode_command, iter_packet
from laserstation.model import (
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    LaserParams,
    MarkPath,
    PlanPass,
)

# 65536 / 128 = 512 galvo units per mm; FIELD x goes in the first word.
FIELD = FieldCalibration(field_size_mm=128.0, swap_xy=False)

EZCAD = ControllerSettings(dialect="ezcad", laser_on_delay_us=-100)
# galvoplotter itself assumes one speed count is 1 ms; with the measured tick set to that,
# the dialect's speed words are galvoplotter's own.
GALVO = ControllerSettings(dialect="galvoplotter", laser_on_delay_us=-100, speed_tick_ms=1.0)
HOME = (0x8000, 0x8000)

FILL = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=40.0)
OUTLINE = LaserParams(power_pct=25.0, speed_mm_s=1000.0, frequency_khz=50.0)

TWO_PASSES = (
    PlanPass(
        name="fill",
        params=FILL,
        paths=(MarkPath(((1.0, 0.0), (10.0, 0.0))), MarkPath(((10.0, 0.0), (10.0, 5.0)))),
    ),
    PlanPass(name="outline", params=OUTLINE, paths=(MarkPath(((-5.0, -5.0), (5.0, -5.0))),)),
)

SQUARE = ((-10.0, -10.0), (10.0, -10.0), (10.0, 10.0), (-10.0, 10.0))  # 80 mm around


def make_plan(passes=TWO_PASSES, preview=SQUARE, digest="ab" * 32):
    return CompiledPlan(
        job_id="job-1",
        attempt=1,
        material="gold",
        passes=tuple(passes),
        preview=tuple(preview),
        bounds_mm=(-10.0, -10.0, 10.0, 10.0),
        mark_length_mm=0.0,
        jump_length_mm=0.0,
        est_seconds=0.0,
        digest=digest,
    )


def full(command):
    return tuple(command) + (0,) * (6 - len(command))


def chunk_commands(chunk):
    """Every real command of a chunk as six words. Padding only at the end of its last packet."""
    commands = []
    for number, packet in enumerate(chunk.packets):
        assert len(packet) == LIST_BYTES
        records = [(opcode, *params) for opcode, params in iter_packet(packet)]
        real = [record for record in records if record[0] != op.listEndOfList]
        if number < len(chunk.packets) - 1:
            assert real == records, "only the last packet of a chunk may hold padding"
        else:
            assert records[: len(real)] == real, "padding only at the end"
            assert len(real) < len(records), "a chunk always ends with listEndOfList"
        commands.extend(real)
    return commands


# =========================================================== the exact lists, by hand

# Words at 512 units per mm, centre 32768: (1, 0) -> 33280, 32768; (10, 0) -> 37888, 32768;
# (10, 5) -> 37888, 35328; (-5, -5) -> 30208, 30208; (5, -5) -> 35328, 30208.
# Distances: centre to (1, 0) is 512; then 4608; then 2560 (the second path starts where the
# first ended, so it has no jump); (10, 5) to the centre is sqrt(5120^2 + 2560^2) = 5724.3;
# the centre to (-5, -5) is sqrt(2 * 2560^2) = 3620.4; then 5120; (5, -5) to the centre is
# 3620.4 again.
#
# Every chunk begins at the centre and ends with a jump back to it (the designer's ruling 5
# of 2026-11-16: no list relies on where an earlier list left the beam). Until then the
# second chunk's first jump was measured from where the first chunk ended (9230), and only
# the last ezcad chunk jumped home.
#
# ezcad speeds at 1.28 ms per count, cut to a whole count as EZCAD2's own are (ruling 7):
# jump 2000 mm/s -> 1310.72 -> 1310; 500 -> 327.68 -> 327; 1000 -> 655.36 -> 655. Power
# 50 % -> 2047.5 -> 2048; 25 % -> 1023.75 -> 1024. 40 kHz -> 500; 50 kHz -> 400. Laser-on
# -100 us -> 100, 0x8000. Polygon 100 us -> 10. 8 ms -> 800, 300 us -> 30.
#
# Changed by lmc D1 (the designer's ruling 1 of 2026-11-16): the oscillator-on and its wait
# stand at the end of the parameter block, before the chunk's first jump. Until then they
# came after that jump, where EZCAD2 has them.
#
# Changed 2026-11-18 (the oscillator, EZCAD2's way): each list has the shape of EZCAD2's on
# this B4 (A12, the A8 square at 22:56:17.93): ReadyMark, the open-oscillator wait
# (DelayTime 800), the parameter block, the jump to the first point, the marks, the end
# delay (DelayTime 30) and the jump home. There is no FiberOpenMO: the host opens the
# oscillator just before each list runs and closes it once the list has ended. So each list
# is two commands shorter. Every word is still written out by hand, as strict as before.
EZCAD_TWO_PASSES = [
    [
        (op.listReadyMark,),
        (op.listDelayTime, 800),
        (op.listQSwitchPeriod, 500),
        (op.listMarkCurrent, 2048),
        (op.listJumpSpeed, 1310),
        (op.listMarkSpeed, 327),
        (op.listLaserOnDelay, 100, 0x8000),
        (op.listLaserOffDelay, 100),
        (op.listPolygonDelay, 10),
        (op.listJumpDelay, 8),
        (op.listJumpTo, 33280, 32768, 0, 512),
        (op.listMarkTo, 37888, 32768, 0, 4608),
        (op.listMarkTo, 37888, 35328, 0, 2560),
        (op.listDelayTime, 30),
        (op.listJumpTo, 32768, 32768, 0, 5724),  # every chunk jumps home
    ],
    [
        (op.listReadyMark,),
        (op.listDelayTime, 800),
        (op.listQSwitchPeriod, 400),
        (op.listMarkCurrent, 1024),
        (op.listJumpSpeed, 1310),
        (op.listMarkSpeed, 655),
        (op.listLaserOnDelay, 100, 0x8000),
        (op.listLaserOffDelay, 100),
        (op.listPolygonDelay, 10),
        (op.listJumpDelay, 8),
        (op.listJumpTo, 30208, 30208, 0, 3620),  # from the centre
        (op.listMarkTo, 35328, 30208, 0, 5120),
        (op.listDelayTime, 30),
        (op.listJumpTo, 32768, 32768, 0, 3620),
    ],
]

# galvoplotter speeds at 1.0 ms per count: jump 1024, 500 mm/s -> 256, 1000 -> 512.
# Polygon delay raw with its sign word. galvoplotter itself opens the oscillator with a
# single command before the list; ours opens it in the list, in front of galvoplotter's
# opening wait (ruling 1: the link never sends a single command that opens the oscillator),
# and closes it there.
GALVO_TWO_PASSES = [
    [
        (op.listReadyMark,),
        (op.listFiberOpenMO, 1),
        (op.listDelayTime, 800),
        (op.listWritePort, 0x0001),
        (op.listJumpSpeed, 1024),
        (op.listMarkCurrent, 2048),
        (op.listQSwitchPeriod, 500),
        (op.listMarkSpeed, 256),
        (op.listLaserOnDelay, 100, 0x8000),
        (op.listLaserOffDelay, 100),
        (op.listPolygonDelay, 100, 0),
        (op.listJumpDelay, 8),
        (op.listJumpTo, 33280, 32768, 0, 512),
        (op.listMarkTo, 37888, 32768, 0, 4608),
        (op.listMarkTo, 37888, 35328, 0, 2560),
        (op.listDelayTime, 30),
        (op.listFiberOpenMO, 0),
        (op.listJumpTo, 32768, 32768, 0, 5724),
    ],
    [
        (op.listReadyMark,),
        (op.listFiberOpenMO, 1),
        (op.listDelayTime, 800),
        (op.listWritePort, 0x0001),
        (op.listJumpSpeed, 1024),
        (op.listMarkCurrent, 1024),
        (op.listQSwitchPeriod, 400),
        (op.listMarkSpeed, 512),
        (op.listLaserOnDelay, 100, 0x8000),
        (op.listLaserOffDelay, 100),
        (op.listPolygonDelay, 100, 0),
        (op.listJumpDelay, 8),
        (op.listJumpTo, 30208, 30208, 0, 3620),
        (op.listMarkTo, 35328, 30208, 0, 5120),
        (op.listDelayTime, 30),
        (op.listFiberOpenMO, 0),
        (op.listJumpTo, 32768, 32768, 0, 3620),
    ],
]


@pytest.mark.parametrize(
    ("settings_", "expected"), [(EZCAD, EZCAD_TWO_PASSES), (GALVO, GALVO_TWO_PASSES)]
)
def test_two_pass_plan_compiles_to_exactly_these_lists(settings_, expected):
    job = compiler.compile_mark(make_plan(), FIELD, settings_)
    assert [chunk_commands(chunk) for chunk in job.chunks] == [
        [full(command) for command in chunk] for chunk in expected
    ]
    assert all(len(chunk.packets) == 1 for chunk in job.chunks)


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_compiled_job_describes_itself(settings_):
    plan = make_plan()
    job = compiler.compile_mark(plan, FIELD, settings_)
    assert job.kind == "mark"
    assert job.dialect == settings_.dialect
    assert job.plan_digest == plan.digest
    assert [chunk.marks for chunk in job.chunks] == [2, 1]
    assert job.marks == 3
    assert job.commands == sum(len(chunk_commands(chunk)) for chunk in job.chunks)
    assert job.est_seconds == sum(chunk.est_seconds for chunk in job.chunks)
    for chunk in job.chunks:
        assert chunk.est_seconds == compiler.estimate_chunk_seconds(
            chunk_commands(chunk), settings_
        )


def test_a_chunks_first_jump_is_timed_by_its_true_length_from_the_centre():
    # The verifier attacker's defects V1 and V6: a chunk's first jump was timed by its
    # length word alone, which nobody checked and which is cut to a whole unit. Every list
    # begins at the centre, so the estimate counts the first jump's true length from there,
    # like any other move: here sqrt(2) * 45 mm, 32,583.5 units at 1310 units a tick of
    # 1.28 ms, and the jump delay of 80 us.
    corner = (PlanPass("a", FILL, (MarkPath(((45.0, 45.0), (44.0, 45.0))),)),)
    job = compiler.compile_mark(make_plan(passes=corner), FIELD, EZCAD)
    commands = chunk_commands(job.chunks[0])
    index = next(i for i, c in enumerate(commands) if c[0] == op.listJumpTo)
    true_units = math.dist(HOME, commands[index][1:3])
    assert commands[index][4] == math.floor(true_units) == 32583
    upto = compiler.estimate_chunk_seconds(commands[: index + 1], EZCAD)
    # Changed by lmc D1: the open-oscillator wait of 8 ms now stands before the first jump.
    jump = true_units * 1.28 / 1310 / 1000 + 8 * 10e-6
    assert upto == pytest.approx(0.008 + jump, abs=1e-12)


def test_a_point_that_lands_on_the_position_before_it_is_left_out():
    # The galvoplotter oracle's defect D3. (1, 2.0005) mm is a quarter of a galvo unit from
    # (1, 2): the same wire position. A mark between the two would have no length and would
    # hold the gate open on one spot for the laser-on and laser-off delays; galvoplotter's
    # mark() leaves it out, and so do we, in both dialects.
    stuttering = (MarkPath(((1.0, 2.0), (1.0, 2.0005), (6.0, 2.0005), (6.0, 2.0005))),)
    plain = (MarkPath(((1.0, 2.0), (6.0, 2.0))),)
    for settings_ in (EZCAD, GALVO):
        job = compiler.compile_mark(
            make_plan(passes=(PlanPass("fill", FILL, stuttering),)), FIELD, settings_
        )
        same = compiler.compile_mark(
            make_plan(passes=(PlanPass("fill", FILL, plain),)), FIELD, settings_
        )
        assert job.marks == 1
        assert [chunk.packets for chunk in job.chunks] == [chunk.packets for chunk in same.chunks]
        marks = [c for c in chunk_commands(job.chunks[0]) if c[0] == op.listMarkTo]
        assert all(mark[4] > 0 for mark in marks)


def test_a_path_that_is_all_one_position_is_left_out_whole():
    dot = MarkPath(((3.0, 3.0), (3.0, 3.0004), (3.0003, 3.0)))
    line = MarkPath(((1.0, 2.0), (6.0, 2.0)))
    with_dot = make_plan(passes=(PlanPass("fill", FILL, (dot, line, dot)),))
    without = make_plan(passes=(PlanPass("fill", FILL, (line,)),))
    for settings_ in (EZCAD, GALVO):
        assert (
            compiler.compile_mark(with_dot, FIELD, settings_).chunks
            == compiler.compile_mark(without, FIELD, settings_).chunks
        )
        with pytest.raises(PlanError, match="nothing to mark"):
            compiler.compile_mark(
                make_plan(passes=(PlanPass("fill", FILL, (dot,)),)), FIELD, settings_
            )


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_a_chunk_jumps_to_its_first_point_even_when_that_is_the_centre(settings_):
    # The galvoplotter oracle's D4: galvoplotter's goto() does nothing when the beam is
    # believed to be there already. A chunk of ours never relies on that belief: it always
    # sets its jump delay and jumps, here with a length of 0.
    plan = make_plan(passes=(PlanPass("fill", FILL, (MarkPath(((0.0, 0.0), (5.0, 0.0))),)),))
    commands = chunk_commands(compiler.compile_mark(plan, FIELD, settings_).chunks[0])
    first_move = next(c for c in commands if c[0] in (op.listJumpTo, op.listMarkTo))
    assert first_move == full((op.listJumpTo, 0x8000, 0x8000, 0, 0))
    assert full((op.listJumpDelay, 8)) in commands[: commands.index(first_move)]


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_mark_job_is_refused_when_the_centre_is_outside_the_window(settings_):
    # Every chunk ends with a jump to the centre, and every position must be inside the
    # window. (Before ruling 5 only the ezcad dialect jumped home.)
    field = FieldCalibration(field_size_mm=128.0, swap_xy=False, window_mm=(5.0, 5.0, 30.0, 30.0))
    plan = make_plan(passes=(PlanPass("fill", FILL, (MarkPath(((6.0, 6.0), (20.0, 6.0))),)),))
    with pytest.raises(PlanError, match="centre"):
        compiler.compile_mark(plan, field, settings_)


# =========================================================================== estimate

ESTIMATE_COMMANDS = [
    (op.listReadyMark,),
    (op.listJumpSpeed, 1000),
    (op.listMarkSpeed, 500),
    (op.listJumpDelay, 8),
    (op.listLaserOnDelay, 100, 0x8000),
    (op.listLaserOffDelay, 50),
    (op.listPolygonDelay, 10),
    (op.listMarkCurrent, 2048),
    (op.listQSwitchPeriod, 500),
    (op.listWritePort, 1),
    (op.listFiberOpenMO, 1),
    (op.listDelayTime, 800),
    # Every list begins at the centre (32768, 32768), so this jump is 2000 units long.
    (op.listJumpTo, 34768, 32768, 0, 2000),
    (op.listMarkTo, 35768, 32768, 0, 1000),
    (op.listDelayTime, 30),
    (op.listFiberOpenMO, 0),
]


def test_estimate_at_one_ms_per_count():
    # 8 ms wait; jump 2000 units at 1000 per ms = 2 ms, plus the jump delay 8 x 10 us;
    # mark 1000 units at 500 per ms = 2 ms, plus 100 us on and 50 us off; 0.3 ms end wait.
    # 8 + 2.08 + 2.15 + 0.3 = 12.53 ms. The other commands take no time.
    settings_ = ControllerSettings(dialect="galvoplotter", speed_tick_ms=1.0)
    assert compiler.estimate_chunk_seconds(ESTIMATE_COMMANDS, settings_) == pytest.approx(
        0.01253, abs=1e-12
    )


def test_estimate_uses_the_measured_tick_in_both_dialects():
    # At 1.28 ms per count each move takes 2.56 ms: 8 + 2.64 + 2.71 + 0.3 = 13.65 ms.
    # The estimate is of what the controller will take, so it uses the measured tick, which
    # is also the tick both dialects make their speed words with.
    for name in ("ezcad", "galvoplotter"):
        settings_ = ControllerSettings(dialect=name, speed_tick_ms=1.28)
        assert compiler.estimate_chunk_seconds(ESTIMATE_COMMANDS, settings_) == pytest.approx(
            0.01365, abs=1e-12
        )


def test_estimate_counts_a_first_jump_by_its_true_length_whatever_its_word_says():
    # The list begins at the centre. A first jump that says 0 is still timed by the 2000
    # units it travels; one that says more than it travels is timed by what it says.
    settings_ = ControllerSettings(dialect="galvoplotter", speed_tick_ms=1.0)

    def said(word):
        return [(*c[:4], word) if c[0] == op.listJumpTo else c for c in ESTIMATE_COMMANDS]

    honest = compiler.estimate_chunk_seconds(ESTIMATE_COMMANDS, settings_)
    assert compiler.estimate_chunk_seconds(said(0), settings_) == honest
    assert compiler.estimate_chunk_seconds(said(5000), settings_) == pytest.approx(
        honest + 0.003, abs=1e-12
    )


def test_estimate_counts_a_negative_laser_on_delay_as_time():
    # The sign word says "negative"; the estimate still adds the 100 us, never less.
    positive = [*ESTIMATE_COMMANDS]
    positive[4] = (op.listLaserOnDelay, 100, 0)
    settings_ = ControllerSettings(dialect="galvoplotter", speed_tick_ms=1.0)
    assert compiler.estimate_chunk_seconds(positive, settings_) == compiler.estimate_chunk_seconds(
        ESTIMATE_COMMANDS, settings_
    )


def test_estimate_refuses_a_move_before_its_speed():
    with pytest.raises(PlanError):
        compiler.estimate_chunk_seconds([(op.listJumpTo, 1, 1, 0, 1)], GALVO)
    with pytest.raises(PlanError):
        compiler.estimate_chunk_seconds(
            [(op.listJumpSpeed, 10), (op.listMarkTo, 1, 1, 0, 1)], GALVO
        )


@pytest.mark.parametrize("opcode", [op.listLaserOnPoint, op.listWaitForInput, op.EnableLaser])
def test_estimate_refuses_commands_a_mark_list_never_holds(opcode):
    with pytest.raises(PlanError):
        compiler.estimate_chunk_seconds([(opcode, 100)], GALVO)


# =========================================================================== chunking


def rows(count):
    """``count`` 10 mm lines, 1 mm apart, from y = 1 mm up, each drawn left to right."""
    return tuple(MarkPath(((0.0, 1.0 + row), (10.0, 1.0 + row))) for row in range(count))


def limit_for_first_paths(settings_, paths, count):
    """The exact estimate of a first chunk holding the first ``count`` of ``paths``.

    Taken from a compile with no practical limit (one chunk), cut after the ``count``-th
    path's mark, then closed as the compiler must close it: the end delay (and in
    galvoplotter the oscillator-off) and the jump home, which every chunk ends with.
    """
    plan = make_plan(passes=(PlanPass(name="fill", params=FILL, paths=paths),))
    roomy = replace(settings_, max_chunk_s=100.0)
    (chunk,) = compiler.compile_mark(plan, FIELD, roomy).chunks
    commands = chunk_commands(chunk)
    # Each path here is one mark: cut just after the ``count``-th.
    marks = [index for index, command in enumerate(commands) if command[0] == op.listMarkTo]
    prefix = commands[: marks[count - 1] + 1]
    assert prefix[-1][0] == op.listMarkTo
    end = (prefix[-1][1], prefix[-1][2])
    closing = [*dialect.oscillator_close(settings_), *dialect.chunk_tail(settings_, end)]
    return compiler.estimate_chunk_seconds([*prefix, *closing], settings_)


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_a_chunk_that_lands_exactly_on_the_limit_is_kept(settings_):
    paths = rows(6)
    limit = limit_for_first_paths(settings_, paths, 3)
    tight = replace(settings_, max_chunk_s=limit)
    job = compiler.compile_mark(make_plan(passes=(PlanPass("fill", FILL, paths),)), FIELD, tight)
    assert job.chunks[0].marks == 3
    assert all(chunk.est_seconds <= limit for chunk in job.chunks)
    assert sum(chunk.marks for chunk in job.chunks) == 6
    assert job.chunks[0].est_seconds == limit  # exactly on it


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_one_step_over_the_limit_starts_a_new_chunk(settings_):
    paths = rows(6)
    limit = math.nextafter(limit_for_first_paths(settings_, paths, 3), 0.0)
    tight = replace(settings_, max_chunk_s=limit)
    job = compiler.compile_mark(make_plan(passes=(PlanPass("fill", FILL, paths),)), FIELD, tight)
    assert job.chunks[0].marks == 2
    assert all(chunk.est_seconds <= limit for chunk in job.chunks)


def test_the_jump_home_never_takes_the_last_ezcad_chunk_over_the_limit():
    # A limit that holds three paths and the closing commands, but not the jump home after
    # them. If the compiler forgot the jump home when packing, the job's one chunk would run
    # over; instead the third path goes to a chunk of its own. (Every chunk of both dialects
    # now ends with the jump home; the ezcad dialect stands for both here.)
    plan = make_plan(passes=(PlanPass("fill", FILL, rows(3)),))
    (roomy,) = compiler.compile_mark(plan, FIELD, replace(EZCAD, max_chunk_s=100.0)).chunks
    commands = chunk_commands(roomy)
    assert commands[-1][0] == op.listJumpTo  # the jump home
    limit = compiler.estimate_chunk_seconds(commands[:-1], EZCAD)
    assert compiler.estimate_chunk_seconds(commands, EZCAD) > limit
    job = compiler.compile_mark(plan, FIELD, replace(EZCAD, max_chunk_s=limit))
    assert [chunk.marks for chunk in job.chunks] == [2, 1]
    assert all(chunk.est_seconds <= limit for chunk in job.chunks)


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_every_chunk_is_a_complete_list_that_closes_the_oscillator(settings_):
    tight = replace(settings_, max_chunk_s=0.05)
    job = compiler.compile_mark(make_plan(passes=(PlanPass("fill", FILL, rows(12)),)), FIELD, tight)
    assert len(job.chunks) > 2
    if settings_.dialect == "ezcad":
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): an ezcad list no longer
        # switches the oscillator. The host opens it with chunk_open just before each chunk
        # runs and closes it with chunk_after once the chunk has ended, as EZCAD2 does on
        # this B4 (A12). The old counts (one oscillator-on, one oscillator-off, every mark
        # between) give way to exact places, which is as strict: no FiberOpenMO at all; the
        # open-oscillator wait right after ReadyMark and before the first jump; only the
        # marks can emit; after the last mark the end delay, then the jump home, last.
        assert dialect.chunk_open(tight) == ((op.Fiber_SetMo, 1),)
        assert dialect.chunk_after(tight) == ((op.Fiber_SetMo, 0),)
        for chunk in job.chunks:
            commands = chunk_commands(chunk)
            assert commands[0] == full((op.listReadyMark,))
            assert all(c[0] != op.listFiberOpenMO for c in commands)
            assert commands[1] == full((op.listDelayTime, 800))  # 8 ms
            waits = [index for index, c in enumerate(commands) if c[0] == op.listDelayTime]
            assert waits == [1, len(commands) - 2]  # the wait and the end delay, no other
            jumps = [index for index, c in enumerate(commands) if c[0] == op.listJumpTo]
            marks = [index for index, c in enumerate(commands) if c[0] == op.listMarkTo]
            assert 1 < jumps[0] < marks[0]
            emitting = [
                index
                for index, c in enumerate(commands)
                if op.classify(c[0], c[1:]).emission_capable
            ]
            assert emitting == marks
            assert commands[marks[-1] + 1 :] == [
                full((op.listDelayTime, 30)),
                full((op.listJumpTo, 0x8000, 0x8000, 0, commands[-1][4])),
            ]
        return
    for chunk in job.chunks:
        commands = chunk_commands(chunk)
        assert commands[0] == full((op.listReadyMark,))
        oscillator = [index for index, c in enumerate(commands) if c[0] == op.listFiberOpenMO]
        assert commands[oscillator[-1]] == full((op.listFiberOpenMO, 0))
        assert all(c[0] != op.listMarkTo for c in commands[oscillator[-1] :])
        # One oscillator-on and one oscillator-off for each chunk (ruling 6), in the list
        # (ruling 1), and every mark between the two.
        assert [commands[index][1] for index in oscillator] == [1, 0]
        marks = [index for index, c in enumerate(commands) if c[0] == op.listMarkTo]
        assert oscillator[0] < marks[0]
        assert marks[-1] < oscillator[1]
        # Every chunk ends with the jump home, after its oscillator-off (ruling 5).
        assert commands[-1] == full((op.listJumpTo, 0x8000, 0x8000, 0, commands[-1][4]))


def test_a_new_pass_starts_a_new_chunk():
    job = compiler.compile_mark(make_plan(), FIELD, EZCAD)  # max_chunk_s 1 s, plenty
    assert len(job.chunks) == 2


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_a_path_too_long_for_one_chunk_is_refused(settings_):
    # Every chunk waits 8 ms for the oscillator, so 5 ms cannot hold any path at all.
    tight = replace(settings_, max_chunk_s=0.005)
    with pytest.raises(PlanError):
        compiler.compile_mark(make_plan(), FIELD, tight)


def test_the_chunk_count_limit():
    passes = tuple(PlanPass(f"p{n}", FILL, rows(1)) for n in range(3))
    assert (
        len(
            compiler.compile_mark(
                make_plan(passes=passes), FIELD, ControllerSettings(max_job_chunks=3)
            ).chunks
        )
        == 3
    )
    with pytest.raises(PlanError):
        compiler.compile_mark(make_plan(passes=passes), FIELD, ControllerSettings(max_job_chunks=2))


def zigzag(count):
    return MarkPath(tuple((0.01 * index, float(index % 2)) for index in range(count)))


def test_the_packet_limit_per_chunk():
    # 300 points: 12 head commands, a jump, 299 marks, 2 closing commands and the jump home
    # in galvoplotter, 315 in all, which needs two packets.
    plan = make_plan(passes=(PlanPass("fill", FILL, (zigzag(300),)),))
    roomy = {"dialect": "galvoplotter", "max_chunk_s": 10.0, "speed_tick_ms": 1.0}
    job = compiler.compile_mark(plan, FIELD, ControllerSettings(**roomy, max_chunk_packets=2))
    (chunk,) = job.chunks
    assert len(chunk.packets) == 2
    assert len(chunk_commands(chunk)) == 315
    with pytest.raises(PlanError):
        compiler.compile_mark(plan, FIELD, ControllerSettings(**roomy, max_chunk_packets=1))


def test_a_plan_with_nothing_to_mark_is_refused():
    with pytest.raises(PlanError):
        compiler.compile_mark(make_plan(passes=()), FIELD, EZCAD)
    with pytest.raises(PlanError):
        compiler.compile_mark(make_plan(passes=(PlanPass("fill", FILL, ()),)), FIELD, EZCAD)


@pytest.mark.parametrize("points", [(), ((1.0, 1.0),)])
def test_a_path_with_nothing_to_mark_is_refused(points):
    # A path of one point would open the oscillator for a chunk that marks nothing.
    plan = make_plan(passes=(PlanPass("fill", FILL, (MarkPath(points),)),))
    with pytest.raises(PlanError):
        compiler.compile_mark(plan, FIELD, EZCAD)


def test_a_point_outside_the_window_is_refused():
    outside = (MarkPath(((0.0, 0.0), (46.0, 0.0))),)
    with pytest.raises(PlanError):
        compiler.compile_mark(make_plan(passes=(PlanPass("fill", FILL, outside),)), FIELD, EZCAD)


# ------------------------------------------------------- random plans (contract test 4)

coordinates = st.floats(min_value=-40.0, max_value=40.0, allow_nan=False)
points = st.tuples(coordinates, coordinates)
paths = st.lists(points, min_size=2, max_size=6).map(lambda p: MarkPath(tuple(p)))
pass_paths = st.lists(paths, min_size=1, max_size=8)


def decoded_marks(job):
    """Every mark as (current, period, mark speed, start words, end words), chunk by chunk."""
    marks = []
    for chunk in job.chunks:
        block = {}
        position = None
        for command in chunk_commands(chunk):
            opcode, word1, word2 = command[0], command[1], command[2]
            if opcode in (op.listMarkCurrent, op.listQSwitchPeriod, op.listMarkSpeed):
                assert opcode not in block, "one parameter block per chunk"
                block[opcode] = word1
            elif opcode == op.listJumpTo:
                position = (word1, word2)
            elif opcode == op.listMarkTo:
                assert position is not None, "a mark never comes before the chunk's first jump"
                params = (
                    block[op.listMarkCurrent],
                    block[op.listQSwitchPeriod],
                    block[op.listMarkSpeed],
                )
                marks.append((*params, position, (word1, word2)))
                position = (word1, word2)
    return marks


@settings(max_examples=60, deadline=None)
@given(
    dialect_name=st.sampled_from(["ezcad", "galvoplotter"]),
    passes_paths=st.lists(pass_paths, min_size=1, max_size=3),
    max_chunk_s=st.sampled_from([0.3, 0.5, 1.0]),
)
def test_random_plans_chunk_correctly(dialect_name, passes_paths, max_chunk_s):
    # Each pass gets its own power, so every mark can be traced back to its pass.
    passes = tuple(
        PlanPass(f"p{n}", LaserParams(10.0 + 10 * n, 3000.0, 40.0), tuple(found))
        for n, found in enumerate(passes_paths)
    )
    settings_ = ControllerSettings(dialect=dialect_name, max_chunk_s=max_chunk_s)

    # What the plan marks: each path's points as wire positions, a point that lands on the
    # position before it left out (a mark of no length is never sent).
    expected = []
    for plan_pass in passes:
        params = (
            dialect.power_word(plan_pass.params.power_pct),
            dialect.qswitch_period(plan_pass.params.frequency_khz),
            dialect.speed_word(plan_pass.params.speed_mm_s, FIELD, settings_),
        )
        for path in plan_pass.paths:
            words = [dialect.to_galvo(p, FIELD) for p in path.points]
            expected.extend((*params, a, b) for a, b in pairwise(words) if a != b)
    if not expected:
        with pytest.raises(PlanError):
            compiler.compile_mark(make_plan(passes=passes), FIELD, settings_)
        return

    job = compiler.compile_mark(make_plan(passes=passes), FIELD, settings_)
    for chunk in job.chunks:
        assert chunk.est_seconds <= max_chunk_s
        assert chunk.est_seconds == compiler.estimate_chunk_seconds(
            chunk_commands(chunk), settings_
        )
        moves = [c for c in chunk_commands(chunk) if c[0] in (op.listJumpTo, op.listMarkTo)]
        assert moves[0][0] == op.listJumpTo  # a chunk jumps before it marks
        assert (moves[-1][0], moves[-1][1], moves[-1][2]) == (op.listJumpTo, *HOME)
        # Every length word is true, the first jump's from the centre.
        position = HOME
        for move in moves:
            assert move[4] == min(
                math.isqrt((move[1] - position[0]) ** 2 + (move[2] - position[1]) ** 2), 0xFFFF
            )
            position = (move[1], move[2])
    assert decoded_marks(job) == expected
    assert job.marks == len(expected)


# ============================================================================ preview
#
# Since 2026-11-19 a preview is two lists (owner requirement: the red box must not go
# back to the centre every second, which EZCAD2's does not in the A12 recording): the
# lead-in, from the centre to the outline's first point and round it, and the loop list,
# which begins and ends on that first point. Neither jumps home. Until then the preview was
# one list that began with a jump from the centre and ended with a jump back to it, and the
# tests below said so; each was changed to the new rule, and none was dropped.


def list_jumps(chunk):
    assert len(chunk.packets) == 1
    return [c for c in chunk_commands(chunk) if c[0] == op.listJumpTo]


def preview_jumps(job):
    """The jumps of a preview's two lists: the lead-in's, then the loop list's."""
    lead_in, loop = job.chunks
    return list_jumps(lead_in), list_jumps(loop)


@pytest.mark.parametrize(
    ("speed", "seconds", "lead_in_loops", "loops"),
    # The square is 80 mm around. 3000 mm/s for 1 s is 37.5 loops: 37 whole ones. The
    # lead-in's jump from the centre to the first corner (14.1 mm) counts in its own time,
    # which shows at 3200 mm/s: 40 loops exactly in the loop list, 39 in the lead-in.
    [
        (3000.0, 1.0, 37, 37),
        (3000.0, 0.5, 18, 18),
        (1000.0, 1.0, 12, 12),
        (3200.0, 1.0, 39, 40),
        # A slow red dot: one loop takes 0.8 s, longer than the 0.5 s asked for. Still one.
        # (Until 2026-11-19 this case asked for 1 ms at 3000 mm/s; a list of 27 ms is now
        # refused as too short to be seen running, MIN_PREVIEW_LIST_S.)
        (100.0, 0.5, 1, 1),
    ],
)
def test_preview_traces_as_many_whole_loops_as_fit(speed, seconds, lead_in_loops, loops):
    settings_ = ControllerSettings(dialect="galvoplotter", preview_speed_mm_s=speed)
    job = compiler.compile_preview(make_plan(), FIELD, settings_, seconds=seconds)
    lead_in, loop = preview_jumps(job)
    # The lead-in: the jump to the first corner, then its loops. The loop list: its loops.
    # No jump home in either.
    assert len(lead_in) == 1 + 4 * lead_in_loops
    assert len(loop) == 4 * loops


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_preview_lead_in_starts_from_the_centre_and_both_lists_end_on_the_first_corner(settings_):
    # Each list's first jump must be true. The lead-in begins at the centre: (10, 10) mm
    # from it is sqrt(2 * 5120^2) = 7240. The loop list begins where the lead-in ended, on
    # the first corner, so its first jump is one side of the square, 10240 units. Both end
    # on the first corner, so the loop list can follow either. (Until 2026-11-19: one list
    # that ended with a jump home, 7240, after which it was run again.)
    lead_in, loop = preview_jumps(compiler.compile_preview(make_plan(), FIELD, settings_))
    first_corner = (32768 - 5120, 32768 - 5120)
    assert lead_in[0] == full((op.listJumpTo, *first_corner, 0, 7240))
    assert lead_in[1] == full((op.listJumpTo, 32768 + 5120, 32768 - 5120, 0, 10240))
    assert loop[0] == lead_in[1]
    assert lead_in[-1][1:3] == first_corner  # whole loops: back at the first corner
    assert loop[-1][1:3] == first_corner
    assert lead_in[-1] == loop[-1] == full((op.listJumpTo, *first_corner, 0, 10240))
    # The red dot leaves the centre once and never goes back.
    assert all(jump[1:3] != HOME for jump in [*lead_in, *loop])


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_preview_lists_are_a_second_each_at_most_and_the_estimates_are_true(settings_):
    # The S9-like property of the red box: if the host stops, the dot stops within one
    # list, so no list may take longer than the time asked for (a little over by the
    # speed word being cut to a whole count and by the jump delays).
    job = compiler.compile_preview(make_plan(), FIELD, settings_, seconds=1.0)
    lead_in, loop = job.chunks
    assert 0.9 < lead_in.est_seconds < 1.05
    assert 0.9 < loop.est_seconds < 1.05
    assert job.est_seconds == lead_in.est_seconds + loop.est_seconds
    assert job.commands == len(chunk_commands(lead_in)) + len(chunk_commands(loop))
    # The lead-in begins at the centre, as estimate_chunk_seconds takes every list to.
    assert lead_in.est_seconds == compiler.estimate_chunk_seconds(
        chunk_commands(lead_in), settings_
    )
    # The loop list's time is its jumps' own lengths: it begins on the first corner.
    speed = dialect.speed_word(settings_.preview_speed_mm_s, FIELD, settings_)
    delay = chunk_commands(loop)[len(dialect.preview_head(settings_, FIELD)) - 1][1] * 10e-6
    jumps = list_jumps(loop)
    assert all(jump[4] == 10240 for jump in jumps)  # every side of the square, true
    travel = 10240 * len(jumps) * settings_.speed_tick_ms / speed / 1000
    assert loop.est_seconds == pytest.approx(travel + len(jumps) * delay, rel=1e-9)


def test_preview_is_refused_when_the_centre_is_outside_the_window():
    # The lead-in begins at the centre, and SafeLink brings the beam there before it; every
    # position must be inside the window.
    field = FieldCalibration(
        field_size_mm=128.0, swap_xy=False, window_mm=(-45.0, -45.0, 45.0, -1.0)
    )
    plan = make_plan(preview=((-10.0, -10.0), (10.0, -10.0), (10.0, -5.0)))
    with pytest.raises(PlanError, match="centre"):
        compiler.compile_preview(plan, field, EZCAD)


def test_preview_loops_are_capped_by_one_packet():
    # 100 points: 255 commands fit with the padding; 4 head commands leave 251 for the
    # loop list and, with its first jump, 250 for the lead-in: 2 loops of 100 jumps each.
    # (Rings of 40 mm radius since 2026-11-19, 10 mm before: two loops of the small ring
    # lasted 58 ms, under the 60 ms a preview list must now last.)
    ring = tuple(
        (40 * math.cos(2 * math.pi * k / 100), 40 * math.sin(2 * math.pi * k / 100))
        for k in range(100)
    )
    job = compiler.compile_preview(make_plan(preview=ring), FIELD, GALVO, seconds=10.0)
    lead_in, loop = preview_jumps(job)
    assert len(lead_in) == 1 + 2 * 100
    assert len(loop) == 2 * 100
    # 125 points: 2 loops fill the lead-in's 250 exactly; 126 leave room for one.
    for points, loops in ((125, 2), (126, 1)):
        ring = tuple((40 * math.cos(k / 50), 40 * math.sin(k / 50)) for k in range(points))
        job = compiler.compile_preview(make_plan(preview=ring), FIELD, GALVO, seconds=10.0)
        assert len(preview_jumps(job)[0]) == 1 + loops * points
    # 251 points would fit the loop list once but not the lead-in with its first jump.
    for points in (251, 300):
        big = tuple((10 * math.cos(k / 50), 10 * math.sin(k / 50)) for k in range(points))
        with pytest.raises(PlanError):
            compiler.compile_preview(make_plan(preview=big), FIELD, GALVO)


def test_preview_lists_galvoplotter_by_hand():
    # (1, 0), (5, 0), (5, 4) mm -> (33280, 32768), (35328, 32768), (35328, 34816). From the
    # centre: 512, 2048, 2048, then back to the first point sqrt(2 * 2048^2) = 2896.3,
    # where the lead-in ends. The loop list begins there: 2048, 2048, 2896. 13.66 mm around
    # at 3000 mm/s is 4.55 ms, so 70 ms holds 15 whole loops in each list (the lead-in's
    # first millimetre from the centre takes none of them away).
    # (Until 2026-11-19 the one list ended with a jump home to the centre, 512. Until
    # 2026-11-19 this test asked for 4 ms and got one loop in each list; a list that short
    # is now refused, MIN_PREVIEW_LIST_S, so it asks for 70 ms.)
    triangle = ((1.0, 0.0), (5.0, 0.0), (5.0, 4.0))
    job = compiler.compile_preview(make_plan(preview=triangle), FIELD, GALVO, seconds=0.07)
    lead_in, loop = job.chunks
    head = [
        (op.listReadyMark,),
        (op.listWritePort, 0x0100),
        (op.listJumpSpeed, 1536),
        (op.listJumpDelay, 8),
    ]
    round_once = [
        (op.listJumpTo, 35328, 32768, 0, 2048),
        (op.listJumpTo, 35328, 34816, 0, 2048),
        (op.listJumpTo, 33280, 32768, 0, 2896),
    ]
    assert chunk_commands(lead_in) == [
        full(c) for c in [*head, (op.listJumpTo, 33280, 32768, 0, 512), *round_once * 15]
    ]
    assert chunk_commands(loop) == [full(c) for c in [*head, *round_once * 15]]
    assert job.kind == "preview"
    assert job.marks == lead_in.marks == loop.marks == 0
    assert job.commands == (4 + 1 + 45) + (4 + 45)
    assert lead_in.est_seconds == compiler.estimate_chunk_seconds(chunk_commands(lead_in), GALVO)
    # 2048 + 2048 + 2896.3 units (a move counts by the longer of its word and its true
    # length) at 1536 units per 1 ms tick, and three jump delays of 8 counts of 10 us, 15
    # times: 71.9 ms.
    travel = 2048 + 2048 + math.hypot(2048, 2048)
    assert loop.est_seconds == pytest.approx(15 * (travel / 1536 / 1000 + 3 * 80e-6), rel=1e-12)
    assert loop.est_seconds >= compiler.MIN_PREVIEW_LIST_S
    assert job.digest == compiler.job_digest("preview", "galvoplotter", job.chunks)


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_preview_of_a_design_too_small_to_be_traced_is_refused_in_plain_words(settings_):
    # Added 2026-11-19. A 0.1 mm box: a packet holds some 60 loops of it, 8 ms at
    # 3000 mm/s. SafeLink must see the board running each list, so the compiler refuses a
    # list under MIN_PREVIEW_LIST_S (60 ms; the verifier's own floor is 50 ms) and says
    # what to do about it. No speed is changed to stretch the list.
    assert compiler.MIN_PREVIEW_LIST_S == 0.06
    tiny = ((1.0, 1.0), (1.1, 1.0), (1.1, 1.1), (1.0, 1.1))
    with pytest.raises(PlanError) as refused:
        compiler.compile_preview(make_plan(preview=tiny), FIELD, settings_)
    sentence = str(refused.value)
    assert sentence.startswith("The design is too small for the red box to be traced")
    # Named since 2026-11-19 (re-review): a preview speed set very high can be the cause.
    assert "Make the design larger, or the red box slower (preview_speed_mm_s, now " in sentence
    assert f"now {settings_.preview_speed_mm_s:g} mm/s)." in sentence
    assert "60 ms" in sentence
    # A box of 2 mm is traced: 62 loops of 8 mm, 165 ms.
    small = ((1.0, 1.0), (3.0, 1.0), (3.0, 3.0), (1.0, 3.0))
    job = compiler.compile_preview(make_plan(preview=small), FIELD, settings_)
    assert all(chunk.est_seconds >= compiler.MIN_PREVIEW_LIST_S for chunk in job.chunks)
    # And a time asked for that is itself under the floor is refused as such.
    with pytest.raises(PlanError, match=r"shorter than the 0\.06 s a list must last"):
        compiler.compile_preview(make_plan(), FIELD, settings_, seconds=0.05)


def test_preview_lists_ezcad_hold_only_preview_commands():
    job = compiler.compile_preview(make_plan(), FIELD, EZCAD)
    assert len(job.chunks) == 2
    for chunk in job.chunks:
        commands = chunk_commands(chunk)
        assert commands[:7] == [full(c) for c in dialect.preview_head(EZCAD, FIELD)]
        assert all(c[0] == op.listJumpTo for c in commands[7:])
        assert all(c[0] in op.LIST_PREVIEW for c in commands)
        # No list ends at the centre: each ends on the outline's first point.
        assert commands[-1][:3] == (op.listJumpTo, 32768 - 5120, 32768 - 5120)
        assert all(c[1:3] != HOME for c in commands[7:])


def test_preview_points_are_trimmed_for_the_red_pointer():
    field = FieldCalibration(field_size_mm=128.0, swap_xy=False, red_offset_mm=(1.0, 0.0))
    job = compiler.compile_preview(make_plan(), field, GALVO)
    lead_in, loop = preview_jumps(job)
    first = lead_in[0]
    assert (first[1], first[2]) == (32768 + 512 * -9, 32768 + 512 * -10)
    # The loop list is trimmed the same: it ends on that very point.
    assert loop[-1][1:3] == first[1:3]
    assert (loop[0][1], loop[0][2]) == (32768 + 512 * 11, 32768 + 512 * -10)


def test_preview_digest_covers_both_lists():
    job = compiler.compile_preview(make_plan(), FIELD, EZCAD)
    lead_in, loop = job.chunks
    hasher = hashlib.sha256(b"preview")
    hasher.update(b"ezcad")
    hasher.update(lead_in.packets[0])
    hasher.update(loop.packets[0])
    assert job.digest == hasher.hexdigest()
    assert compiler.job_digest("preview", "ezcad", (lead_in,)) != job.digest
    assert compiler.job_digest("preview", "ezcad", (loop, lead_in)) != job.digest


def test_preview_refuses_nothing_to_trace_and_a_bad_duration():
    with pytest.raises(PlanError):
        compiler.compile_preview(make_plan(preview=()), FIELD, GALVO)
    for seconds in (0.0, -1.0, math.nan, math.inf):
        with pytest.raises(PlanError):
            compiler.compile_preview(make_plan(), FIELD, GALVO, seconds=seconds)


# ================================================================ determinism, digest


@pytest.mark.parametrize("settings_", [EZCAD, GALVO])
def test_compiling_twice_gives_identical_bytes(settings_):
    assert compiler.compile_mark(make_plan(), FIELD, settings_) == compiler.compile_mark(
        make_plan(), FIELD, settings_
    )
    assert compiler.compile_preview(make_plan(), FIELD, settings_) == compiler.compile_preview(
        make_plan(), FIELD, settings_
    )


def test_digest_is_sha256_of_kind_dialect_and_every_packet_in_order():
    job = compiler.compile_mark(make_plan(), FIELD, EZCAD)
    hasher = hashlib.sha256(b"mark")
    hasher.update(b"ezcad")
    for chunk in job.chunks:
        for packet in chunk.packets:
            hasher.update(packet)
    assert job.digest == hasher.hexdigest()
    assert compiler.job_digest("mark", "ezcad", job.chunks) == job.digest


def test_digest_changes_with_any_byte():
    job = compiler.compile_mark(make_plan(), FIELD, EZCAD)
    seen = {job.digest}
    for chunk_number, chunk in enumerate(job.chunks):
        for packet_number, packet in enumerate(chunk.packets):
            for offset in (0, 1, 12 * 9 + 2, 1500, LIST_BYTES - 1):
                changed = bytearray(packet)
                changed[offset] ^= 0x01
                packets = list(chunk.packets)
                packets[packet_number] = bytes(changed)
                chunks = list(job.chunks)
                chunks[chunk_number] = compiler.Chunk(
                    tuple(packets), chunk.est_seconds, chunk.marks
                )
                seen.add(compiler.job_digest("mark", "ezcad", chunks))
    assert len(seen) == 1 + 5 * sum(len(chunk.packets) for chunk in job.chunks)
    assert compiler.job_digest("preview", "ezcad", job.chunks) != job.digest
    assert compiler.job_digest("mark", "galvoplotter", job.chunks) != job.digest


def test_a_moved_point_changes_the_digest():
    moved = (
        TWO_PASSES[0],
        PlanPass("outline", OUTLINE, (MarkPath(((-5.0, -5.0), (5.0, -4.999))),)),
    )
    assert (
        compiler.compile_mark(make_plan(passes=moved), FIELD, EZCAD).digest
        != compiler.compile_mark(make_plan(), FIELD, EZCAD).digest
    )


# ================================================== galvoplotter as the oracle (test 2)


class RecordingConnection:
    """Stands in for galvoplotter's USB connection: records every write, answers idle."""

    def __init__(self):
        self.writes = []

    def is_open(self, index=0):
        return True

    def open(self, index=0):
        return 0

    def close(self, index=0):
        return None

    def write(self, index=0, packet=None):
        self.writes.append(bytes(packet))

    def read(self, index=0):
        return struct.pack("<4H", 0, 0, 0, 0x0220)  # idle and ready

    def singles(self):
        """The single commands written, without galvoplotter's GetVersion status polls."""
        return [w for w in self.writes if len(w) == 12 and w[:2] != b"\x07\x00"]

    def packets(self):
        return [w for w in self.writes if len(w) == LIST_BYTES]


def encoded(commands):
    return [encode_command(*command) for command in commands]


def test_galvoplotter_dialect_marks_with_galvoplotters_own_bytes():
    galvo_controller = pytest.importorskip("galvo.controller")
    plan = make_plan(
        passes=(
            PlanPass(
                "fill",
                LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=40.0),
                (
                    MarkPath(((1.0, 0.0), (10.0, 0.0), (10.0, 5.0))),
                    MarkPath(((-5.0, -5.0), (5.0, -5.0))),
                ),
            ),
        )
    )
    # Laser-on delay +100 us; one speed count taken as 1 ms, as galvoplotter takes it.
    settings_ = ControllerSettings(dialect="galvoplotter", speed_tick_ms=1.0)
    (chunk,) = compiler.compile_mark(plan, FIELD, settings_).chunks

    controller = galvo_controller.GalvoController(
        galvos_per_mm=512,  # the same units per mm as FIELD; speeds divide exactly
        mark_speed=500.0,
        travel_speed=2000.0,
        power=50.0,
        frequency=40.0,
        delay_laser_on=100.0,
        delay_laser_off=100.0,
        delay_polygon=100.0,
        delay_open_mo=8.0,
        delay_jump_short=8,
    )
    connection = RecordingConnection()
    controller.connection = connection  # never a real USB connection
    controller.marking_configuration()
    for path in plan.passes[0].paths:
        words = [dialect.to_galvo(p, FIELD) for p in path.points]
        controller.goto(*words[0])
        for word in words[1:]:
            controller.mark(*word)
    # Three of our intended additions, made with galvoplotter's own list calls: the end
    # delay, the oscillator-off, and the jump home that every list of ours ends with.
    controller.list_delay_time(30)
    controller.list_fiber_open_mo(0)
    controller.goto(*HOME)
    controller.initial_configuration()

    # The fourth cannot be made with galvoplotter's calls, because its place is inside what
    # marking_configuration() writes: our list opens the oscillator itself, with
    # listFiberOpenMO(1) straight after listReadyMark, where galvoplotter has opened it
    # with the single command Fiber_SetMo(1) before its list. Apart from that one command
    # the two lists are the same, command for command.
    (theirs,) = connection.packets()
    theirs = [(opcode, *params) for opcode, params in iter_packet(theirs)]
    theirs = [command for command in theirs if command[0] != op.listEndOfList]
    ours = chunk_commands(chunk)
    assert ours == [theirs[0], full((op.listFiberOpenMO, 1)), *theirs[1:]]

    before, after = connection.singles()[:3], connection.singles()[3:]
    # galvoplotter resets, raises output bit 0 and opens the oscillator, all before the
    # upload. Ours: the reset before the upload, bit 0 after it, and never the third (the
    # designer's ruling 1 of 2026-11-16: no single command ever opens the oscillator).
    assert before == encoded(
        [*dialect.chunk_before(settings_), *dialect.chunk_arm(settings_), (op.Fiber_SetMo, 1)]
    )
    # galvoplotter then commits and runs the list (SafeLink's job), and ends with the
    # oscillator off, the outputs off and the mark time. Ours ends with the same three, in
    # another order, and with the harmless list written over the chunk in between (ruling 4).
    assert after[:2] == encoded([(op.SetEndOfList, 0), (op.ExecuteList,)])
    ending = [(op.Fiber_SetMo, 0), (op.WritePort, 0), (op.GetMarkTime, 3)]
    assert after[2:] == encoded(ending)
    ours_after = dialect.after_last_chunk(settings_, FIELD)
    harmless = dialect.harmless_list(settings_, FIELD)
    assert sorted(step for step in ours_after if step not in harmless) == sorted(ending)


def test_galvoplotter_dialect_previews_with_galvoplotters_own_bytes():
    galvo_controller = pytest.importorskip("galvo.controller")
    triangle = ((1.0, 0.0), (5.0, 0.0), (5.0, 4.0))
    settings_ = ControllerSettings(
        dialect="galvoplotter", preview_speed_mm_s=3000.0, speed_tick_ms=1.0
    )
    job = compiler.compile_preview(make_plan(preview=triangle), FIELD, settings_, seconds=0.1)
    lead_in, loop = preview_jumps(job)
    lead_in_loops, loops = (len(lead_in) - 1) // 3, len(loop) // 3
    assert lead_in_loops > 1
    assert loops > 1

    controller = galvo_controller.GalvoController(
        galvos_per_mm=512, light_speed=3000.0, delay_jump_short=8
    )
    connection = RecordingConnection()
    controller.connection = connection
    controller.lighting_configuration()
    words = [dialect.to_galvo(p, FIELD) for p in triangle]
    controller.light(*words[0])
    for _ in range(lead_in_loops):
        for word in [*words[1:], words[0]]:
            controller.light(*word)
    # Until 2026-11-19 our list ended with a jump home here, an addition of ours, so that
    # it could be run again. Since then the lead-in ends on the outline's first point, as
    # galvoplotter's own red light does, and nothing is added.
    controller.initial_configuration()

    assert connection.packets() == list(job.chunks[0].packets)
    assert connection.singles()[:1] == encoded(dialect.preview_before(settings_))

    # The loop list is what galvoplotter writes when it lights on from where it is: it
    # remembers the beam on the outline's first point and measures the next jump from there.
    assert controller.get_last_xy() == words[0]
    before = len(connection.packets())
    controller.lighting_configuration()
    for _ in range(loops):
        for word in [*words[1:], words[0]]:
            controller.light(*word)
    controller.initial_configuration()
    assert connection.packets()[before:] == list(job.chunks[1].packets)


# ======================================================================= imports


@pytest.mark.parametrize("module", [compiler, dialect])
def test_compiler_and_dialect_import_only_what_the_contract_allows(module):
    allowed = {
        "__future__",
        "collections.abc",
        "dataclasses",
        "hashlib",
        "itertools",  # standard library, as the contract allows: pairwise
        "math",
        "typing",
        "laserstation.errors",
        "laserstation.model",
        "laserstation.lmc",
        "laserstation.lmc.corfile",
        "laserstation.lmc.dialect",
        "laserstation.lmc.opcodes",
        "laserstation.lmc.packets",
    }
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module)
    assert found <= allowed, found - allowed
