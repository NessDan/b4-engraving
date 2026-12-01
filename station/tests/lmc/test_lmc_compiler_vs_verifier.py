"""The compiler and the verifier, written apart, must agree: what one makes the other accepts.

``compiler.py`` and ``verify.py`` were written by two authors who could not see each other's
work, and share no code beyond ``opcodes.py`` and ``packets.py``. SafeLink sends only jobs
the verifier accepts, so every place where the two read the contract differently is a job
that can never be engraved. These tests compile plans, by hand and at random, in both
dialects, and run every result through the verifier (contract test 5, first half).

Who checks what:

* The compiler knows the plan, the calibration and the settings. It refuses what cannot be
  put on the wire.
* The verifier also knows the limits (``MarkLimits``), the frequency band, the speed floor
  and the ceiling on a chunk's length. A plan outside those compiles, and the verifier
  refuses it. That is the design, not a disagreement; the last tests here pin it.

Where the two were found to disagree, the test that shows it is marked "found here", with
the reason for the side that was taken.
"""

from __future__ import annotations

import math
from dataclasses import replace

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from laserstation.errors import ConfigError, PlanError
from laserstation.lmc import compiler, dialect, verify
from laserstation.lmc import opcodes as op
from laserstation.lmc.packets import build_packets, iter_packet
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
LIMITS = MarkLimits()

# 65536 / 128 = 512 galvo units per mm; FIELD x goes in the first position word.
FIELD = FieldCalibration(field_size_mm=128.0, swap_xy=False)
B4 = FieldCalibration()  # the defaults: 125 mm, "galvo 2 is X"
TRIMMED = FieldCalibration(
    field_size_mm=110.0,
    scale_x=0.97,
    scale_y=1.04,
    swap_xy=True,
    flip_x=True,
    flip_y=False,
    window_mm=(-20.0, -12.5, 31.0, 40.0),
    red_offset_mm=(0.3, -0.2),
    red_scale=(1.01, 0.99),
)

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
SQUARE = ((-10.0, -10.0), (10.0, -10.0), (10.0, 10.0), (-10.0, 10.0))


def make_plan(passes=TWO_PASSES, preview=SQUARE) -> CompiledPlan:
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
        digest="ab" * 32,
    )


def one_pass(*paths, params=FILL) -> CompiledPlan:
    return make_plan(passes=(PlanPass("fill", params, tuple(MarkPath(tuple(p)) for p in paths)),))


def settings_for(name: str, **changes) -> ControllerSettings:
    return ControllerSettings(dialect=name, **changes)


def rows(count: int, length_mm: float = 10.0, pitch_mm: float = 0.1):
    """``count`` lines, ``pitch_mm`` apart, each drawn left to right."""
    return [((0.0, pitch_mm * row), (length_mm, pitch_mm * row)) for row in range(count)]


def time_tick_ms(settings_: ControllerSettings) -> float:
    """Milliseconds per speed count that both sides must work out times with: the tick
    measured on the controller, which is also the tick both dialects convert speeds with."""
    assert dialect.speed_tick_ms(settings_) == settings_.speed_tick_ms
    return settings_.speed_tick_ms


def one_unit_of_jump_s(field: FieldCalibration, settings_: ControllerSettings) -> float:
    """How long one galvo unit takes at the jump speed."""
    count = dialect.speed_word(settings_.jump_speed_mm_s, field, settings_)
    return time_tick_ms(settings_) / 1000 / count


def assert_mark_agrees(plan, field, settings_, limits=LIMITS):
    """Compile the mark job, verify it, and check that both sides count the same job."""
    job = compiler.compile_mark(plan, field, settings_)
    report = verify.verify_mark(job, plan, field, settings_, limits)
    assert report.chunks == len(job.chunks)
    assert report.commands == job.commands
    assert report.marks == job.marks == sum(chunk.marks for chunk in job.chunks)
    # The times agree. (Until 2026-11-16 the compiler timed a chunk's first jump by its
    # length word alone, which is cut to a whole unit and stops at 0xFFFF, and this check
    # allowed a unit of jump for each chunk. A jump longer than a word can say broke that
    # allowance about once in 27 runs: the verifier attacker's defect V6. Both now time
    # every move by its true length, from the centre, where every list begins.)
    slack = 1e-9
    assert job.est_seconds - slack <= report.est_seconds <= job.est_seconds + slack
    longest = max(chunk.est_seconds for chunk in job.chunks)
    assert longest - slack <= report.longest_chunk_seconds <= longest + slack
    assert longest <= settings_.max_chunk_s
    assert 0.0 <= report.oscillator_on_by_seconds <= report.longest_chunk_seconds
    assert report.lead_in_seconds <= job.chunks[0].est_seconds + slack
    return job, report


def assert_preview_agrees(plan, field, settings_, seconds=1.0):
    """Compile the preview and verify it against its plan, as ``SafeLink.prepare`` does: the
    verifier then holds its jumps to the plan's own outline."""
    job = compiler.compile_preview(plan, field, settings_, seconds=seconds)
    report = verify.verify_preview(job, field, settings_, plan)
    # Two lists since 2026-11-19: the lead-in and the loop list (it was one, centre to centre).
    assert (report.chunks, report.marks) == (2, 0)
    assert report.commands == job.commands
    assert report.est_seconds == pytest.approx(job.est_seconds, rel=1e-9, abs=1e-9)
    assert verify.verify_preview(job, field, settings_).jumps == report.jumps  # and as a jump list
    # Where each list begins and ends, by the compiler's own conversions: the lead-in from
    # the centre to the outline's first point, trimmed for the red pointer; the loop list
    # from that point back to it.
    centre = (dialect.CENTRE, dialect.CENTRE)
    first = dialect.to_galvo(dialect.red_trim(plan.preview[0], field), field)
    assert report.list_starts == (centre, first)
    assert report.list_ends == (first, first)
    # Each list on its own, from the start stated for it, as SafeLink.prepare asks: the
    # two estimate each list alike, and neither list passes from the other's start (unless
    # the outline begins at the centre itself).
    for index, start in enumerate((centre, first)):
        one = verify.verify_preview_list(job, index, start, field, settings_, plan=plan)
        assert one.est_seconds == pytest.approx(job.chunks[index].est_seconds, rel=1e-9, abs=1e-9)
        assert (one.list_starts, one.list_ends) == ((start,), (first,))
        if first != centre:
            other = first if index == 0 else centre
            with pytest.raises(PlanError):
                verify.verify_preview_list(job, index, other, field, settings_, plan=plan)
            with pytest.raises(PlanError):
                verify.verify_preview_list(job, index, other, field, settings_)
    assert report.longest_chunk_seconds == pytest.approx(
        max(chunk.est_seconds for chunk in job.chunks), rel=1e-9, abs=1e-9
    )
    return job, report


# ================================================================== plans made by hand


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("field", [FIELD, B4, TRIMMED], ids=["plain", "b4", "trimmed"])
def test_two_pass_plan_is_accepted(name, field):
    _job, report = assert_mark_agrees(make_plan(), field, settings_for(name))
    assert (report.chunks, report.marks) == (2, 3)
    assert_preview_agrees(make_plan(), field, settings_for(name))


@pytest.mark.parametrize("name", DIALECTS)
def test_job_of_many_chunks_is_accepted(name):
    # 200 lines of 10 mm at 500 mm/s are 20 ms each: about four to a chunk of 0.1 s.
    _job, report = assert_mark_agrees(
        one_pass(*rows(200)), FIELD, settings_for(name, max_chunk_s=0.1)
    )
    assert report.chunks > 40
    assert report.marks == 200


@pytest.mark.parametrize("name", DIALECTS)
def test_chunk_of_several_packets_is_accepted(name):
    # 700 lines of 0.2 mm: one chunk of over 1,400 commands, six packets.
    plan = one_pass(*rows(700, length_mm=0.2, pitch_mm=0.05))
    job, report = assert_mark_agrees(plan, FIELD, settings_for(name))
    assert report.chunks == 1
    assert len(job.chunks[0].packets) == 6


@pytest.mark.parametrize(
    ("name", "marks", "packets"),
    [
        # ezcad: 10 settings (the open-oscillator wait among them), the first jump, the
        # marks, the end delay, the jump home: 13 commands and the marks.
        #
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): an ezcad chunk lost its
        # listFiberOpenMO(1) and listFiberOpenMO(0) (A12: EZCAD2 sends neither to this B4).
        # It is two commands shorter, 13 and the marks where it was 15, so these rows moved
        # up by two marks, from 240, 241 and 242, to stand at the packet's edge again: 242
        # marks are 255 commands, 243 fill the packet, 244 run over it. The test now also
        # checks the count, so that a row cannot drift off the edge unseen, as the 240 row
        # did: it still passed, with 253 commands.
        ("ezcad", 242, 1),  # 255 commands and one end marker
        ("ezcad", 243, 2),  # 256 commands fill the packet, so a packet of padding follows
        ("ezcad", 244, 2),
        # galvoplotter: 12 settings (the oscillator-on among them since 2026-11-16), the
        # first jump, the marks, 2 to close, and the jump home that every chunk now has.
        ("galvoplotter", 239, 1),
        ("galvoplotter", 240, 2),
        ("galvoplotter", 241, 2),
    ],
)
def test_chunk_that_fills_its_packet_exactly_is_accepted(name, marks, packets):
    path = [(0.01 * step, 0.0) for step in range(marks + 1)]
    job, report = assert_mark_agrees(one_pass(path), FIELD, settings_for(name))
    if name == "ezcad":
        assert job.commands == 13 + marks  # see the ezcad rows above (2026-11-18)
    assert report.marks == marks
    assert len(job.chunks) == 1
    assert len(job.chunks[0].packets) == packets
    if packets == 2 and job.commands == 256:
        assert all(
            opcode == op.listEndOfList for opcode, _ in iter_packet(job.chunks[0].packets[1])
        )


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("field", [FIELD, B4, TRIMMED], ids=["plain", "b4", "trimmed"])
def test_points_on_the_edge_of_the_window_are_accepted(name, field):
    low_x, low_y, high_x, high_y = field.window_mm
    corners = [(low_x, low_y), (high_x, low_y), (high_x, high_y), (low_x, high_y), (low_x, low_y)]
    plan = make_plan(passes=(PlanPass("edge", FILL, (MarkPath(tuple(corners)),)),), preview=())
    _job, report = assert_mark_agrees(plan, field, settings_for(name))
    assert report.marks == 4


@pytest.mark.parametrize("name", DIALECTS)
def test_segments_of_no_length_and_paths_that_touch_are_accepted(name):
    plan = make_plan(
        passes=(
            PlanPass(
                "fill",
                FILL,
                (
                    MarkPath(((1.0, 1.0), (1.0, 1.0), (2.0, 1.0), (2.0, 1.0))),  # two of no length
                    MarkPath(((2.0, 1.0), (3.0, 1.0))),  # starts where the last one ended
                    MarkPath(((3.0, 1.0), (3.0, 1.00001))),  # under one galvo unit long
                ),
            ),
            # The next pass starts where the first one ended.
            PlanPass("outline", OUTLINE, (MarkPath(((3.0, 1.00001), (4.0, 2.0))),)),
        )
    )
    job, report = assert_mark_agrees(plan, FIELD, settings_for(name))
    # Until 2026-11-16 this counted 6 marks: three of them had no length. A mark of no
    # length holds the gate open on one spot (the galvoplotter oracle's defect D3), so
    # neither side has one any more: the first path is one line, the third is all one wire
    # position and is left out whole.
    assert report.marks == 3
    assert report.chunks == 2
    for chunk in job.chunks:
        for packet in chunk.packets:
            for opcode, params in iter_packet(packet):
                assert opcode != op.listMarkTo or params[3] > 0


@pytest.mark.parametrize("name", DIALECTS)
def test_plan_that_starts_and_ends_at_the_centre_is_accepted(name):
    _job, report = assert_mark_agrees(
        one_pass([(0.0, 0.0), (5.0, 0.0), (0.0, 0.0)]), FIELD, settings_for(name)
    )
    assert report.marks == 2


@pytest.mark.parametrize("name", DIALECTS)
def test_move_longer_than_a_length_word_can_say_is_accepted(name):
    # With a window of 60 mm each way, corner to corner is 86,889 units: the length word
    # stops at 65,535 and both sides must still time the move by its true length.
    wide = replace(FIELD, window_mm=(-60.0, -60.0, 60.0, 60.0))
    plan = one_pass([(-60.0, -60.0), (-59.0, -60.0)], [(60.0, 60.0), (59.0, 60.0)])
    _job, report = assert_mark_agrees(plan, wide, settings_for(name))
    assert report.jumps >= 2


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    "changes",
    [
        {"laser_on_delay_us": -100},
        {"laser_on_delay_us": 0, "laser_off_delay_us": 0, "polygon_delay_us": 0, "end_delay_us": 0},
        {"polygon_delay_us": 15, "end_delay_us": 5},  # 1.5 and 0.5: halves round to even
        {"polygon_delay_us": 5, "end_delay_us": 15},
        {"open_mo_delay_ms": 4.0},  # lmc D4: the floor (until then 0.0, now refused)
        {"open_mo_delay_ms": 8.005},
        {"open_mo_delay_ms": 7.999},
        {"open_mo_delay_ms": 12.345},
        {"jump_delay": 0},
        {"jump_delay": 1000},
        {"jump_speed_mm_s": 100000.0},  # clamps at the largest speed count
        {"jump_speed_mm_s": 100.0},
        {"speed_tick_ms": 1.0},
        {"speed_tick_ms": 1.35},
        {"red_light_bit": 4},
        {"max_chunk_s": 0.06},
    ],
)
def test_settings_other_than_the_defaults_are_read_alike(name, changes):
    settings_ = settings_for(name, **changes)
    assert_mark_agrees(make_plan(), FIELD, settings_)
    assert_preview_agrees(make_plan(), FIELD, settings_)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("params", [
    LaserParams(power_pct=100.0, speed_mm_s=20000.0, frequency_khz=60.0),
    LaserParams(power_pct=0.001, speed_mm_s=10.0, frequency_khz=30.0),  # power word 0, the floor
    LaserParams(power_pct=33.3, speed_mm_s=123.4, frequency_khz=33.3),
])  # fmt: skip
def test_laser_parameters_at_the_ends_of_their_ranges_are_read_alike(name, params):
    plan = one_pass([(0.0, 0.0), (0.05, 0.0)], [(0.05, 0.05), (0.0, 0.05)], params=params)
    assert_mark_agrees(plan, FIELD, settings_for(name))


# Since 2026-11-19 (after review) a preview list must last long enough for SafeLink to see
# the board running it: the compiler refuses a list under 60 ms (compiler.
# MIN_PREVIEW_LIST_S), the verifier one under 50 ms (verify.MIN_PREVIEW_LIST_S), each with a
# constant of its own. The three tests below accepted previews of 10 ms, of one point and
# of no length at all until then; each now holds the refusal, and that the two agree.


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("seconds", [0.2, 1.0, 30.0])
def test_previews_short_and_long_are_accepted(name, seconds):
    _job, report = assert_preview_agrees(make_plan(), TRIMMED, settings_for(name), seconds=seconds)
    assert report.jumps >= 5
    assert report.longest_chunk_seconds >= compiler.MIN_PREVIEW_LIST_S


def test_the_compilers_floor_on_a_preview_list_is_above_the_verifiers():
    assert compiler.MIN_PREVIEW_LIST_S == 0.06
    assert verify.MIN_PREVIEW_LIST_S == 0.05


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("seconds", [0.001, 0.01, 0.059])
def test_preview_shorter_than_a_list_must_last_is_refused_by_the_compiler(name, seconds):
    with pytest.raises(PlanError, match=r"shorter than the 0\.06 s a list must last"):
        compiler.compile_preview(make_plan(), TRIMMED, settings_for(name), seconds=seconds)


def hand_made_preview(plan, field, settings_, loops: int):
    """The two lists the compiler would make of the plan's outline with ``loops`` loops in
    each, made here with the dialect module so that the verifier can be asked about a
    preview the compiler refuses to make."""
    head = dialect.preview_head(settings_, field)
    words = [dialect.to_galvo(dialect.red_trim(point, field), field) for point in plan.preview]
    lists = []
    for start in ((dialect.CENTRE, dialect.CENTRE), None):
        commands, position = list(head), words[0]
        if start is not None:
            commands.append(dialect.jump(words[0], start))
        for _ in range(loops):
            for word in [*words[1:], words[0]]:
                commands.append(dialect.jump(word, position))
                position = word
        lists.append(compiler.Chunk(build_packets(commands), 0.0, 0))
    return compiler.CompiledJob(
        kind="preview",
        dialect=settings_.dialect,
        chunks=tuple(lists),
        digest=compiler.job_digest("preview", settings_.dialect, lists),
        plan_digest=plan.digest,
        commands=0,
        marks=0,
        est_seconds=0.0,
    )


def assert_too_small_for_both(plan, field, settings_, loops: int) -> None:
    with pytest.raises(PlanError, match="The design is too small for the red box to be traced"):
        compiler.compile_preview(plan, field, settings_)
    job = hand_made_preview(plan, field, settings_, loops)
    with pytest.raises(PlanError, match="under the 50 ms a preview list must last"):
        verify.verify_preview(job, field, settings_, plan)
    with pytest.raises(PlanError, match="under the 50 ms a preview list must last"):
        verify.verify_preview(job, field, settings_)


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_of_one_point_is_refused_as_too_small(name):
    # Until 2026-11-19 this was "is accepted": some 250 jumps to one point, which take no
    # time at all (in galvoplotter 20 ms of jump delays).
    assert_too_small_for_both(make_plan(preview=((3.0, 4.0),)), B4, settings_for(name), 240)


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_of_an_outline_of_almost_no_length_is_refused_as_too_small(name):
    """Found here, by the random test below: an outline 2e-311 mm round made the compiler
    divide its way to infinity and raise OverflowError instead of compiling or refusing.
    Until 2026-11-19 it then compiled, as many loops as a packet holds; now it is refused
    with the compiler's own sentence, still never with OverflowError."""
    plan = make_plan(preview=((0.0, 0.0), (0.0, 0.0), (0.0, 2.0e-311)))
    assert_too_small_for_both(plan, B4, settings_for(name), 80)


@pytest.mark.parametrize("name", DIALECTS)
def test_outline_of_almost_no_length_far_from_the_centre_at_a_slow_red_dot_is_refused(name):
    """Found by the random test below on 2026-11-19, in the compiler as committed on
    2026-11-19: the lead-in's jump from the centre alone took longer than the time asked
    for, the travel left for its loops was negative, and over an outline of almost no
    length that made minus infinity loops and an OverflowError. It is a PlanError: the
    outline is too small to be traced."""
    settings_ = replace(settings_for(name), preview_speed_mm_s=1.0)
    plan = make_plan(preview=((30.0, 30.0), (30.0, 30.0), (30.0, 30.0 + 2.0e-311)))
    with pytest.raises(PlanError, match="too small for the red box"):
        compiler.compile_preview(plan, FIELD, settings_, seconds=0.2)
    # And with an outline of a real length the lead-in still gets its one loop.
    plan = make_plan(preview=((30.0, 30.0), (31.0, 30.0), (31.0, 31.0)))
    job, _ = assert_preview_agrees(plan, FIELD, settings_, seconds=0.2)
    assert job.chunks[0].est_seconds > 20.0  # 42 mm from the centre at the slowest speed word


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    ("side_mm", "speed", "accepted"),
    [
        # The reviewer's numbers: at 1000 mm/s a 0.1 mm box gives lists of 25 ms and a
        # 0.01 mm box 2.8 ms. A packet holds 61 or 62 loops of four corners.
        (0.01, 1000.0, False),
        (0.1, 1000.0, False),
        (0.1, 3000.0, False),
        (0.3, 3000.0, False),  # 1.2 mm round: 25 ms (45 ms with galvoplotter's jump delays)
        (1.0, 3000.0, True),  # 4 mm round: 82 ms
        (0.5, 1000.0, True),  # the same box at a slower red dot: 124 ms
        (5.0, 3000.0, True),  # the smallest square the doctor traces
    ],
)
def test_small_boxes_are_refused_by_both_or_accepted_by_both(name, side_mm, speed, accepted):
    settings_ = replace(settings_for(name), preview_speed_mm_s=speed)
    box = ((1.0, 1.0), (1.0 + side_mm, 1.0), (1.0 + side_mm, 1.0 + side_mm), (1.0, 1.0 + side_mm))
    plan = make_plan(preview=box)
    if accepted:
        job, _ = assert_preview_agrees(plan, FIELD, settings_)
        assert min(chunk.est_seconds for chunk in job.chunks) >= compiler.MIN_PREVIEW_LIST_S
        assert verify.verify_preview(
            hand_made_preview(plan, FIELD, settings_, 60), FIELD, settings_
        )
    else:
        assert_too_small_for_both(plan, FIELD, settings_, 60)


# ============================================================ disagreements found here


@pytest.mark.parametrize("name", DIALECTS)
def test_ezcad_job_with_the_centre_outside_the_window_is_refused_by_the_compiler(name):
    """Found here. The ``ezcad`` dialect ended a job with a jump home to the centre. The
    verifier holds every position to the window, as the contract says; the compiler jumped
    home without looking. The verifier is right, so the compiler now refuses such a job
    itself instead of making one that can never be sent. Since the designer's ruling 5 of
    2026-11-16 every chunk of both dialects ends with that jump, so the name says less than
    the test: both dialects, marks and previews. (Since 2026-11-19 a preview no longer ends
    with a jump home, but its lead-in begins at the centre, where SafeLink brings the beam
    first, so the compiler still refuses a preview with the centre outside the window.)"""
    away = replace(FIELD, window_mm=(5.0, 5.0, 30.0, 30.0))
    plan = one_pass([(6.0, 6.0), (20.0, 6.0)])

    with pytest.raises(PlanError, match="centre"):
        compiler.compile_mark(plan, away, settings_for(name))
    with pytest.raises(PlanError, match="centre"):
        compiler.compile_preview(
            make_plan(preview=((6.0, 6.0), (20.0, 6.0))), away, settings_for(name)
        )


def test_galvoplotter_job_with_the_centre_outside_the_window_is_accepted():
    # The name is from when a galvoplotter job never jumped home, so that a window without
    # the centre was fine there. Every list now ends at the centre (ruling 5), and the
    # harmless list jumps there too: a window that leaves the centre out is not a window
    # the station can work in. The verifier refuses such a job by itself as well, whoever
    # made it: here the compiler's job for a good window, checked against the bad one.
    away = replace(FIELD, window_mm=(5.0, 5.0, 30.0, 30.0))
    plan = one_pass([(6.0, 6.0), (20.0, 6.0)])
    job = compiler.compile_mark(plan, FIELD, settings_for("galvoplotter"))

    with pytest.raises(PlanError, match="outside the field window"):
        verify.verify_mark(job, plan, away, settings_for("galvoplotter"), LIMITS)


@pytest.mark.parametrize("name", DIALECTS)
def test_window_whose_edge_is_the_centre_is_accepted(name):
    edge = replace(FIELD, window_mm=(0.0, 0.0, 30.0, 30.0))
    assert_mark_agrees(one_pass([(6.0, 6.0), (20.0, 6.0)]), edge, settings_for(name))


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("tick_ms", [0.5, 0.8, 1.0, 1.15, 1.28, 1.5, 2.0])
def test_both_work_out_times_with_the_same_tick(name, tick_ms):
    """Found here. In the ``galvoplotter`` dialect speeds went out as if one count were
    1 ms. The compiler timed its chunks with the measured tick (``settings.speed_tick_ms``);
    the verifier with 1 ms, as the contract's words say. With a measured tick of 1.28 ms the
    verifier therefore passed chunks that would run 28 % longer than it thought (rule S9),
    and with a tick under 0.8 ms it refused what the compiler made. Since 2026-11-16 the
    dialect converts its speeds at the measured tick too, so there is one tick for both.

    Changed by lmc D7: a tick outside 1.0 to 1.5 ms is now refused, and the two agree on
    that too: the compiler raises ConfigError and the verifier PlanError, for the same
    settings. (Until D7 they agreed on a job at every tick here.)"""
    settings_ = settings_for(name, speed_tick_ms=tick_ms, max_chunk_s=0.1)
    plan = one_pass(*rows(100))
    if not 1.0 <= tick_ms <= 1.5:
        good = compiler.compile_mark(plan, FIELD, settings_for(name, max_chunk_s=0.1))
        with pytest.raises(ConfigError, match="speed tick"):
            compiler.compile_mark(plan, FIELD, settings_)
        with pytest.raises(PlanError, match="speed tick"):
            verify.verify_mark(good, plan, FIELD, settings_, LIMITS)
        return
    _job, report = assert_mark_agrees(plan, FIELD, settings_)
    assert report.chunks > 10


@pytest.mark.parametrize(("tick_ms", "word"), [(1.0, 256), (1.28, 327), (1.5, 384)])
def test_galvoplotter_marks_take_the_plans_time_at_any_measured_tick(tick_ms, word):
    # Changed by lmc D7: a tick of 0.5 ms (word 128) is now refused; 1.5 ms, the top of the
    # band, takes its place.
    # Until 2026-11-16: test_galvoplotter_times_are_never_shorter_than_the_measured_tick_says.
    # The dialect made its speed words for 1 ms whatever the board, so at 1.28 ms a 10 mm
    # line planned at 500 mm/s took 25.6 ms, and the material got 28 % more energy than its
    # profile asks for (the verifier attacker's defect V7). The words are now made at the
    # measured tick (cut, as galvoplotter cuts): 500 mm/s x 512 x tick / 1000. One line of
    # 10 mm more is 5,120 units more of mark and of the jump home; the difference between
    # the two estimates is those two moves.
    settings_ = settings_for("galvoplotter", speed_tick_ms=tick_ms)
    short = one_pass([(0.0, 0.0), (10.0, 0.0)])
    long = one_pass([(0.0, 0.0), (20.0, 0.0)])
    reports = [assert_mark_agrees(plan, FIELD, settings_)[1] for plan in (short, long)]
    extra = reports[1].est_seconds - reports[0].est_seconds
    jump_word = dialect.speed_word(2000.0, FIELD, settings_)
    assert extra == pytest.approx(5120 * tick_ms / word / 1000 + 5120 * tick_ms / jump_word / 1000)
    more_mark = extra - 5120 * tick_ms / jump_word / 1000
    assert more_mark == pytest.approx(10.0 / 500.0, rel=0.003)  # the plan's 20 ms, to a count


@pytest.mark.parametrize("name", DIALECTS)
def test_both_time_a_move_by_its_true_length_not_its_cut_length_word(name):
    """Found here. A length word is the distance cut to a whole unit: a step of one unit
    each way is 1.41 units long and its word says 1. The compiler timed moves by the word
    and the verifier by the true length, so a staircase of such steps at the slowest speed
    filled a chunk to 1.0 s by the compiler's count and 1.4 s by the verifier's, which
    refused it. The verifier's is the time the mirrors need; the compiler now counts the
    same."""
    # The slowest speed there is, a count of 1, is no longer reached by a slow plan: under
    # 10 mm/s the verifier refuses the plan (the speed floor). It still is on a field so
    # large that 60 mm/s is under one unit a tick: 20 m across, 3.2768 units per mm.
    field = FieldCalibration(
        field_size_mm=20000.0, swap_xy=False, window_mm=(-1.0, -1.0, 600.0, 600.0)
    )
    unit = 20000.0 / 65536  # mm
    stairs = [
        [((10 * path + step) * unit, (10 * path + step) * unit) for step in range(11)]
        for path in range(150)
    ]
    slow = LaserParams(power_pct=50.0, speed_mm_s=60.0, frequency_khz=40.0)  # speed count 1
    settings_ = settings_for(
        name, laser_on_delay_us=0, laser_off_delay_us=0, jump_speed_mm_s=20000.0
    )
    assert dialect.speed_word(slow.speed_mm_s, field, settings_) == 1
    _job, report = assert_mark_agrees(one_pass(*stairs, params=slow), field, settings_)
    assert report.marks == 1500
    assert report.chunks >= 3
    assert report.longest_chunk_seconds <= settings_.max_chunk_s + 0.001


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("params", [
    LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=40.0, pulse_width_ns=200),
    LaserParams(power_pct=0.0, speed_mm_s=500.0, frequency_khz=40.0),
    LaserParams(power_pct=50.0, speed_mm_s=0.0, frequency_khz=40.0),
    LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=0.0),
])  # fmt: skip
def test_pass_with_no_paths_must_still_have_usable_parameters(name, params):
    """Found here. The verifier holds every pass of the plan to the rules, a pass with no
    paths included. The compiler skipped an empty pass without looking at it, so a plan
    whose empty pass asked for a pulse width compiled and was then refused. The verifier's
    reading refuses more, so the compiler now looks at every pass."""
    plan = make_plan(passes=(*TWO_PASSES, PlanPass("empty", params, ())))

    with pytest.raises(PlanError):
        compiler.compile_mark(plan, FIELD, settings_for(name))
    job = compiler.compile_mark(make_plan(), FIELD, settings_for(name))
    with pytest.raises(PlanError):
        verify.verify_mark(job, plan, FIELD, settings_for(name), LIMITS)


@pytest.mark.parametrize("name", DIALECTS)
def test_pass_with_no_paths_and_good_parameters_is_accepted(name):
    plan = make_plan(passes=(PlanPass("empty", OUTLINE, ()), *TWO_PASSES))
    _job, report = assert_mark_agrees(plan, FIELD, settings_for(name))
    assert report.chunks == 2


# ================================================================== plans made at random
#
# Every drawn case is built so that it should compile: the window holds the centre, a
# path's own time is a small part of a chunk, and a jump across the window is fast. A case
# the compiler still refuses is thrown away; Hypothesis fails the test if that is common.


@st.composite
def cases(draw):
    name = draw(st.sampled_from(DIALECTS))
    size = draw(st.sampled_from([70.0, 110.0, 125.0, 128.0, 300.0]))
    # Half the window's width in mm: from a few galvo units to nearly the whole field.
    half = size / 2 / 1.05 * draw(st.sampled_from([0.0002, 0.01, 0.1, 0.7, 0.99]))
    field = FieldCalibration(
        field_size_mm=size,
        scale_x=draw(st.sampled_from([1.0, 0.97, 1.04])),
        scale_y=draw(st.sampled_from([1.0, 1.02, 0.96])),
        swap_xy=draw(st.booleans()),
        flip_x=draw(st.booleans()),
        flip_y=draw(st.booleans()),
        window_mm=(-half, -half * draw(st.sampled_from([0.0, 0.5, 1.0])), half, half),
        red_offset_mm=(half * draw(st.sampled_from([0.0, 0.05, -0.05])), 0.0),
        red_scale=(draw(st.sampled_from([1.0, 1.02, 0.98])), 1.0),
    )
    low_x, low_y, high_x, high_y = field.window_mm
    max_chunk_s = draw(st.sampled_from([0.05, 0.3, 1.0, 2.0]))  # 2 s is the verifier's ceiling
    slowest_jump = max(60 * half / max_chunk_s, 0.05)
    settings_ = ControllerSettings(
        dialect=name,
        laser_on_delay_us=draw(st.sampled_from([100, -100, 0, 300, -300])),
        laser_off_delay_us=draw(st.sampled_from([100, 0, 300])),
        polygon_delay_us=draw(st.sampled_from([100, 0, 5, 15, 250])),
        end_delay_us=draw(st.sampled_from([300, 0, 5, 15, 320])),
        # Changed by lmc D4 and D7: an open-oscillator wait of 0.0 and ticks of 0.5, 0.8 and
        # 2.0 ms are now refused by both (test_lmc_link.py tests that); 4.0 and the band's
        # ends take their place.
        open_mo_delay_ms=draw(st.sampled_from([8.0, 4.0, 8.005, 7.999])),
        jump_delay=draw(st.sampled_from([8, 0, 100])),
        jump_speed_mm_s=slowest_jump * draw(st.sampled_from([1.0, 3.0, 50.0])),
        preview_speed_mm_s=draw(st.sampled_from([3000.0, 1.0, 100.0, 60000.0])),
        speed_tick_ms=draw(st.sampled_from([1.0, 1.1, 1.28, 1.35, 1.5])),
        max_chunk_s=max_chunk_s,
    )

    def inside(x, y):
        return (min(max(x, low_x), high_x), min(max(y, low_y), high_y))

    def point():
        return (
            draw(st.floats(min_value=low_x, max_value=high_x)),
            draw(st.floats(min_value=low_y, max_value=high_y)),
        )

    passes = []
    last = None
    for index in range(draw(st.integers(min_value=1, max_value=3))):
        # From the verifier's speed floor, 10 mm/s, up.
        speed = draw(st.sampled_from([10.0, 50.0, 500.0, 1000.0, 20000.0]))
        params = LaserParams(
            power_pct=draw(st.floats(min_value=0.01, max_value=100.0)),
            speed_mm_s=speed,
            frequency_khz=draw(st.floats(min_value=30.0, max_value=60.0)),
        )
        step = speed * max_chunk_s / 60  # seven of these take under an eighth of a chunk
        paths = []
        for _ in range(draw(st.integers(min_value=0 if index else 1, max_value=10))):
            here = last if last is not None and draw(st.booleans()) else point()
            points = [here]
            for _ in range(draw(st.integers(min_value=1, max_value=7))):
                move = draw(st.sampled_from([(1, 0), (0, 1), (1, 1), (-1, 1), (-1, -1), (0, 0)]))
                share = draw(st.sampled_from([1.0, 0.5, 0.01]))
                here = inside(here[0] + move[0] * step * share, here[1] + move[1] * step * share)
                points.append(here)
            last = here
            paths.append(MarkPath(tuple(points)))
        passes.append(PlanPass(f"pass-{index}", params, tuple(paths)))
    # The red pointer's trim must not push the outline out of the window.
    preview = [(x * 0.9, y * 0.9) for x, y in (point() for _ in range(draw(st.integers(1, 6))))]
    return make_plan(passes, preview), field, settings_


@settings(max_examples=300, deadline=None)
@given(case=cases())
def test_every_mark_job_the_compiler_makes_is_accepted(case):
    plan, field, settings_ = case
    try:
        compiler.compile_mark(plan, field, settings_)
    except PlanError:
        assume(False)
    assert_mark_agrees(plan, field, settings_)


@settings(max_examples=300, deadline=None)
@given(case=cases(), seconds=st.sampled_from([0.2, 0.3, 1.0, 10.0]))
def test_every_preview_the_compiler_makes_is_accepted(case, seconds):
    plan, field, settings_ = case
    try:
        compiler.compile_preview(plan, field, settings_, seconds=seconds)
    except PlanError:
        assume(False)
    assert_preview_agrees(plan, field, settings_, seconds=seconds)


# ======================================= what only the verifier knows: limits and the band


@pytest.mark.parametrize("name", DIALECTS)
def test_power_over_the_limit_compiles_and_the_verifier_refuses_it(name):
    plan = make_plan()
    job = compiler.compile_mark(plan, FIELD, settings_for(name))

    assert verify.verify_mark(job, plan, FIELD, settings_for(name), MarkLimits(max_power_pct=50.0))
    with pytest.raises(PlanError, match="power"):
        verify.verify_mark(job, plan, FIELD, settings_for(name), MarkLimits(max_power_pct=49.9))


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("khz", [29.9, 60.1])
def test_frequency_outside_the_band_compiles_and_the_verifier_refuses_it(name, khz):
    plan = one_pass([(0.0, 0.0), (5.0, 0.0)], params=replace(FILL, frequency_khz=khz))
    job = compiler.compile_mark(plan, FIELD, settings_for(name))

    with pytest.raises(PlanError, match="kHz"):
        verify.verify_mark(job, plan, FIELD, settings_for(name), LIMITS)
    wider = settings_for(name, min_frequency_khz=20.0, max_frequency_khz=100.0)
    assert_mark_agrees(plan, FIELD, wider)


@pytest.mark.parametrize("name", DIALECTS)
def test_job_longer_than_the_limit_compiles_and_the_verifier_refuses_it(name):
    plan = one_pass(*rows(200))  # 200 lines of 20 ms and more
    job = compiler.compile_mark(plan, FIELD, settings_for(name))
    assert 4.0 < job.est_seconds < 30.0

    assert verify.verify_mark(job, plan, FIELD, settings_for(name), MarkLimits(max_seconds=30.0))
    with pytest.raises(PlanError, match="over the limit"):
        verify.verify_mark(job, plan, FIELD, settings_for(name), MarkLimits(max_seconds=4.0))


def test_job_compiled_for_one_dialect_is_refused_under_the_other():
    plan = make_plan()
    for made_in, station in (("ezcad", "galvoplotter"), ("galvoplotter", "ezcad")):
        job = compiler.compile_mark(plan, FIELD, settings_for(made_in))
        with pytest.raises(PlanError, match="dialect"):
            verify.verify_mark(job, plan, FIELD, settings_for(station), LIMITS)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("mm_s", [0.5, 9.0])
def test_speed_under_the_floor_compiles_and_the_verifier_refuses_it(name, mm_s):
    # A beam that hardly moves is a fire (research report 10, hazard H18). The floor is the
    # verifier's, like the power limit: the compiler has no opinion on it.
    plan = one_pass([(0.0, 0.0), (0.05, 0.0)], params=replace(FILL, speed_mm_s=mm_s))
    job = compiler.compile_mark(plan, FIELD, settings_for(name))

    with pytest.raises(PlanError, match=r"at least 10\.0 mm/s"):
        verify.verify_mark(job, plan, FIELD, settings_for(name), LIMITS)
    at_the_floor = one_pass([(0.0, 0.0), (0.05, 0.0)], params=replace(FILL, speed_mm_s=10.0))
    assert_mark_agrees(at_the_floor, FIELD, settings_for(name))


@pytest.mark.parametrize("name", DIALECTS)
def test_chunks_longer_than_the_ceiling_compile_and_the_verifier_refuses_them(name):
    # Rule S9 promises about a second; the verifier does not take more than 2 s from the
    # settings, whatever they say.
    plan = make_plan()
    long_chunks = settings_for(name, max_chunk_s=3.0)
    job = compiler.compile_mark(plan, FIELD, long_chunks)

    with pytest.raises(PlanError, match="max_chunk_s"):
        verify.verify_mark(job, plan, FIELD, long_chunks, LIMITS)
    assert_mark_agrees(plan, FIELD, settings_for(name, max_chunk_s=2.0))


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_relabelled_for_another_plan_is_refused(name):
    """Found by the verifier's attacker (V2). Nothing tied the red-dot outline to the plan
    that would be marked: the preview's plan digest is a label outside its own digest. The
    verifier is now given the plan and holds the jumps to its outline (ruling 8)."""
    plan = make_plan()
    elsewhere = make_plan(preview=tuple((x + 25.0, y + 25.0) for x, y in SQUARE))
    wrong = compiler.compile_preview(elsewhere, FIELD, settings_for(name))
    assert wrong.plan_digest == plan.digest  # make_plan gives every plan the same digest

    with pytest.raises(PlanError, match="does not trace this plan's outline"):
        verify.verify_preview(wrong, FIELD, settings_for(name), plan)


def test_the_two_agree_on_what_one_speed_count_is_worth():
    # Not a rule of its own: a guard for the helper these tests use. (Changed by lmc D7:
    # 1.5 in place of 0.5, which is now outside the band and refused.)
    assert time_tick_ms(settings_for("ezcad", speed_tick_ms=1.5)) == 1.5
    assert time_tick_ms(settings_for("galvoplotter", speed_tick_ms=1.5)) == 1.5
    assert time_tick_ms(settings_for("galvoplotter", speed_tick_ms=1.28)) == 1.28
    # Both cut: 2000 mm/s x 512 x 1.28 / 1000 = 1310.72.
    for name in DIALECTS:
        assert math.isclose(one_unit_of_jump_s(FIELD, settings_for(name)), 1.28 / 1000 / 1310)
