"""The streamed preview (lmc.md, "The streamed preview", 2026-11-20): one list that is fed
while it runs, EZCAD2's way, paced two packets ahead by the link's own clock.

Added 2026-11-20 ("a huge QOL upgrade for almost no downside", "two loads
ahead"): with the two lists of 2026-11-19 the red box still paused once a list on its first
corner. What the board does when a fed list runs out of packets is in no recording, so the
simulator has it as a switch (``SimOptions.underrun``: wait, end, replay), and every test
of the link here runs under each of the three.

Everything runs on the simulated controller on its own clock. Nothing touches USB.
"""

from __future__ import annotations

import itertools
import logging
import math
import struct
from dataclasses import replace

import pytest

from laserstation.errors import (
    ConfigError,
    ControllerError,
    ControllerProtocolError,
    InterlockError,
    PlanError,
)
from laserstation.lmc import compiler, dialect, link, verify
from laserstation.lmc import opcodes as op
from laserstation.lmc.link import LinkMode, SafeLink, Stalled, StartRefused
from laserstation.lmc.packets import (
    LIST_BYTES,
    LIST_COMMANDS,
    STATUS_BUSY,
    build_packets,
    encode_command,
    iter_packet,
)
from laserstation.lmc.simlmc import (
    DISTANCE_WORD,
    EXECUTE_WHILE_RUNNING,
    FORBIDDEN_OPCODE,
    OVERFLOW,
    RESET_WHILE_RUNNING,
    WRITE_NOT_READY,
    SimClock,
    SimFaults,
    SimLmc,
    SimOptions,
)
from laserstation.model import (
    Activity,
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    LaserParams,
    MarkLimits,
    MarkPath,
    Permit,
    PlanPass,
)

UNDERRUNS = ("wait", "end", "replay")
# 65536 / 128 = 512 galvo units per mm; FIELD x goes in the first position word.
FIELD = FieldCalibration(field_size_mm=128.0, swap_xy=False)
LIMITS = MarkLimits()
PEDAL = 14
CENTRE = (0x8000, 0x8000)
HEAD = 7  # the ezcad preview head

FILL = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=40.0)
# 40 mm round. At 3000 mm/s one loop takes 13.3 ms and a continuation (64 loops) 0.853 s.
SQUARE = ((-5.0, -5.0), (5.0, -5.0), (5.0, 5.0), (-5.0, 5.0))
CORNERS = tuple((0x8000 + round(x * 512), 0x8000 + round(y * 512)) for x, y in SQUARE)
C0 = CORNERS[0]
PACKET_S = 64 * 40.0 / 3000.0
LEAD_IN_S = (7.0711 + 62 * 40.0) / 3000.0


def make_plan(preview=SQUARE, digest="ab" * 32) -> CompiledPlan:
    rows = tuple(MarkPath(((0.0, 0.2 * row), (5.0, 0.2 * row))) for row in range(6))
    return CompiledPlan(
        job_id="job-1",
        attempt=1,
        material="gold",
        passes=(PlanPass("fill", FILL, rows),),
        preview=tuple(preview),
        bounds_mm=(-10.0, -10.0, 10.0, 10.0),
        mark_length_mm=0.0,
        jump_length_mm=0.0,
        est_seconds=0.0,
        digest=digest,
    )


PLAN = make_plan()


def settings_for(mode: str = "stream", **changes) -> ControllerSettings:
    values = {
        "dialect": "ezcad",
        "pedal_bit": PEDAL,
        "pedal_pressed_level": 0,
        "idle_input_word": 0xFFFA,
        "max_chunk_s": 0.05,
        "preview_speed_mm_s": 3000.0,
        "preview_mode": mode,
    }
    values.update(changes)
    return ControllerSettings(**values)


STREAM = settings_for()
TWO_LIST = settings_for("two-list")


def commands_of(packet: bytes) -> list[tuple[int, ...]]:
    return [(opcode, *params) for opcode, params in iter_packet(packet)]


def jumps_of(packet: bytes) -> list[tuple[int, int]]:
    return [(c[1], c[2]) for c in commands_of(packet) if c[0] == op.listJumpTo]


def packet_of(commands) -> bytes:
    assert len(commands) == LIST_COMMANDS
    return b"".join(encode_command(*command) for command in commands)


def rehashed(job, chunks):
    chunks = tuple(chunks)
    return replace(job, chunks=chunks, digest=compiler.job_digest("preview", job.dialect, chunks))


def with_packet(job, index: int, commands):
    """The job with chunk ``index`` replaced by one packet of these commands (256 of them
    make a packet with no end marker; fewer are padded, as build_packets pads)."""
    commands = list(commands)
    packets = (packet_of(commands),) if len(commands) == LIST_COMMANDS else build_packets(commands)
    chunks = list(job.chunks)
    chunks[index] = replace(job.chunks[index], packets=packets)
    return rehashed(job, chunks)


def swapped(commands, position: int, command):
    return [*commands[:position], command, *commands[position + 1 :]]


def stream_job(plan=PLAN, settings_=STREAM):
    job = compiler.compile_preview(plan, FIELD, settings_)
    assert len(job.chunks) == 4
    return job


# ================================================================== the compiler


def test_stream_job_is_the_two_lists_and_two_full_packets_by_hand():
    two = compiler.compile_preview(PLAN, FIELD, TWO_LIST)
    job = stream_job()
    # The two lists are today's, byte for byte.
    assert len(two.chunks) == 2
    assert [chunk.packets for chunk in job.chunks[:2]] == [chunk.packets for chunk in two.chunks]
    assert job.est_seconds == two.est_seconds
    lead_in, continuation = (chunk.packets for chunk in job.chunks[2:])
    assert len(lead_in) == len(continuation) == 1
    lead, cont = commands_of(lead_in[0]), commands_of(continuation[0])
    # Exactly 256 commands each and no end marker anywhere: the filler would end the list.
    assert len(lead_in[0]) == len(continuation[0]) == LIST_BYTES
    assert all(command[0] != op.listEndOfList for command in [*lead, *cont])
    head = [tuple(c) + (0,) * (6 - len(c)) for c in dialect.preview_head(STREAM, FIELD)]
    assert lead[:HEAD] == head
    # From the centre to the first corner (5, 5 mm: 3620 units), then 62 loops.
    assert lead[HEAD] == (op.listJumpTo, *C0, 0, 3620, 0)
    loop = [*CORNERS[1:], C0]
    assert [c[1:3] for c in lead[HEAD + 1 :]] == loop * 62
    assert all(c == (op.listJumpTo, c[1], c[2], 0, 5120, 0) for c in lead[HEAD + 1 :])
    # The continuation: 256 jumps and nothing else, 64 loops from the first corner to it.
    assert [c[1:3] for c in cont] == loop * 64
    assert all(c == (op.listJumpTo, c[1], c[2], 0, 5120, 0) for c in cont)
    assert job.chunks[2].est_seconds == pytest.approx(LEAD_IN_S, rel=2e-3)
    assert job.chunks[3].est_seconds == pytest.approx(PACKET_S, rel=2e-3)
    assert job.digest == compiler.job_digest("preview", "ezcad", job.chunks)
    assert compiler.job_digest("preview", "ezcad", job.chunks[:2]) != job.digest
    assert job.commands == two.commands + 2 * LIST_COMMANDS


def ring(points: int, radius: float = 10.0):
    return tuple(
        (radius * math.cos(2 * math.pi * k / points), radius * math.sin(2 * math.pi * k / points))
        for k in range(points)
    )


@pytest.mark.parametrize(("points", "streams"), [(2, True), (4, True), (8, True), (16, False)])
@pytest.mark.parametrize("extra", [(3, False), (5, False), (10, False), (31, False)])
def test_only_outlines_whose_loops_fill_both_packets_are_streamed(points, streams, extra):
    # n must divide 256 (a continuation of whole loops, no filler) and 248 (the lead-in,
    # filled to its last slot, ends on the first point): 1, 2, 4, 8 in ezcad.
    slow = settings_for(preview_speed_mm_s=1000.0)
    for count, expected in ((points, streams), extra):
        job = compiler.compile_preview(make_plan(preview=ring(count)), FIELD, slow)
        assert (len(job.chunks) == 4) is expected, count
        report = verify.verify_preview(job, FIELD, slow, make_plan(preview=ring(count)))
        assert (report.stream_seconds is not None) is expected


def test_a_one_point_outline_would_stream_but_is_too_small_to_preview_at_all():
    with pytest.raises(PlanError, match="too small for the red box"):
        compiler.compile_preview(make_plan(preview=((3.0, 4.0),)), FIELD, STREAM)


@pytest.mark.parametrize(
    ("side_mm", "speed", "streams"),
    [
        (5.0, 1000.0, True),  # 1.28 s a packet
        (5.0, 3000.0, False),  # 0.43 s: under 0.7 s. The example configuration's speed
        (10.0, 3000.0, True),  # 0.85 s
        (2.5, 1000.0, False),  # 0.64 s
        (3.0, 1000.0, True),  # 0.77 s
        (78.0, 1000.0, True),  # 19.97 s
        (79.0, 1000.0, False),  # 20.2 s: over 20 s
        (90.0, 1000.0, False),  # the largest box in the window: 23 s
        (35.0, 500.0, True),  # 17.9 s
        (40.0, 500.0, False),  # 20.5 s
    ],
)
def test_a_stream_packet_lasts_from_0_7_to_20_s_or_the_outline_stays_two_lists(
    side_mm, speed, streams
):
    assert (compiler.MIN_STREAM_PACKET_S, compiler.MAX_STREAM_PACKET_S) == (0.7, 20.0)
    assert (verify.MIN_STREAM_PACKET_S, verify.MAX_STREAM_PACKET_S) == (0.6, 23.0)
    half = side_mm / 2
    box = ((-half, -half), (half, -half), (half, half), (-half, half))
    settings_ = settings_for(preview_speed_mm_s=speed)
    job = compiler.compile_preview(make_plan(preview=box), FIELD, settings_)
    assert (len(job.chunks) == 4) is streams
    # Either way it is a job the verifier takes, and the two lists are there.
    report = verify.verify_preview(job, FIELD, settings_, make_plan(preview=box))
    assert report.chunks == len(job.chunks)
    if streams:
        assert all(0.7 <= chunk.est_seconds <= 20.0 for chunk in job.chunks[2:])
        assert report.stream_seconds == pytest.approx(
            tuple(chunk.est_seconds for chunk in job.chunks[2:]), rel=1e-9
        )


def test_no_stream_packets_in_two_list_mode_or_in_the_galvoplotter_dialect():
    assert len(compiler.compile_preview(PLAN, FIELD, TWO_LIST).chunks) == 2
    galvo = ControllerSettings(dialect="galvoplotter", speed_tick_ms=1.0)
    forced = replace(galvo, preview_mode="stream")
    assert len(compiler.compile_preview(PLAN, FIELD, forced).chunks) == 2


def test_stream_with_the_galvoplotter_dialect_is_a_configuration_error():
    galvo = replace(STREAM, dialect="galvoplotter", speed_tick_ms=1.0)
    with pytest.raises(ConfigError, match="ezcad dialect's only"):
        SafeLink(SimLmc(SimClock()), galvo, FIELD, cor=None, redeem=lambda *_: False)
    with pytest.raises(ConfigError, match="neither 'two-list' nor 'stream'"):
        SafeLink(
            SimLmc(SimClock()),
            replace(STREAM, preview_mode="fast"),
            FIELD,
            cor=None,
            redeem=lambda *_: False,
        )


# ================================================================== the verifier


def test_verifier_takes_the_stream_job_with_its_plan_and_without():
    job = stream_job()
    for plan in (PLAN, None):
        report = verify.verify_preview(job, FIELD, STREAM, plan)
        assert report.chunks == 4
        assert report.list_starts == (CENTRE, C0, CENTRE, C0)
        assert report.list_ends == (C0, C0, C0, C0)
        assert report.stream_seconds == pytest.approx((LEAD_IN_S, PACKET_S), rel=2e-3)
        # The jump from the centre and one loop: 47.07 mm at 3000 mm/s.
        assert report.first_loop_seconds == pytest.approx(47.07 / 3000, rel=5e-3)
        # The two lists' times, not the stream's: the watchdog of a list goes by them.
        two = verify.verify_preview(rehashed(job, job.chunks[:2]), FIELD, STREAM, plan)
        assert report.est_seconds == two.est_seconds
        assert report.longest_chunk_seconds == two.longest_chunk_seconds
        assert report.jumps == two.jumps + 249 + 256
    # Each stream packet by itself, from the start SafeLink states.
    lead = verify.verify_preview_list(job, 2, CENTRE, FIELD, STREAM, plan=PLAN)
    cont = verify.verify_preview_list(job, 3, C0, FIELD, STREAM, plan=PLAN)
    assert (lead.list_ends, cont.list_starts, cont.list_ends) == ((C0,), (C0,), (C0,))
    assert (lead.est_seconds, cont.est_seconds) == pytest.approx((LEAD_IN_S, PACKET_S), rel=2e-3)
    assert verify.verify_preview(job, FIELD, TWO_LIST, PLAN).stream_seconds is not None


def refused(job, match: str, *, plan=PLAN) -> None:
    with pytest.raises(PlanError, match=match):
        verify.verify_preview(job, FIELD, STREAM, plan)
    if plan is not None:
        with pytest.raises(PlanError):
            verify.verify_preview(job, FIELD, STREAM)


def test_preview_job_is_one_two_or_four_chunks():
    job = stream_job()
    refused(rehashed(job, job.chunks[:3]), "has 3 chunks; it must have 1, 2 or 4")
    refused(rehashed(job, [*job.chunks, job.chunks[3]]), "has 5 chunks")
    refused(rehashed(job, [job.chunks[0], job.chunks[1], job.chunks[3], job.chunks[2]]), "Chunk 2")


@pytest.mark.parametrize(
    ("record", "why"),
    [
        ((op.listEndOfList,), "would end a list that is being fed"),
        ((op.listReadyMark,), "is not a jump"),
        ((op.listJumpSpeed, 1966), "is not a jump"),
        ((op.listJumpDelay, 0), "is not a jump"),
        ((op.listDelayTime, 10), "is not a jump"),
        ((op.listWritePort, 0x0100), "is not a jump"),
        ((op.listWritePort, 0x0001), "is not a jump"),
        ((op.listMarkTo, *C0, 0, 0), "is not a jump"),
        ((op.listFiberOpenMO, 1), "is not a jump"),
        ((op.listLaserOnPoint, 100), "is not a jump"),
        ((0x8050, 1), "is not a jump"),
    ],
)
@pytest.mark.parametrize("position", [0, 100, 255])
def test_anything_but_a_jump_in_a_continuation_is_refused(record, why, position):
    job = stream_job()
    cont = commands_of(job.chunks[3].packets[0])
    bad = with_packet(job, 3, swapped(cont, position, record))
    refused(bad, f"Chunk 3, command {position} .* {why}")
    with pytest.raises(PlanError, match=why):
        verify.verify_preview_list(bad, 3, C0, FIELD, STREAM)


def test_continuation_is_exactly_256_jumps_true_and_whole():
    job = stream_job()
    cont = commands_of(job.chunks[3].packets[0])
    # 255 commands: build_packets pads it, and the padding would end the list.
    refused(with_packet(job, 3, cont[:255]), "would end a list that is being fed")
    refused(with_packet(job, 3, cont[:4]), "would end a list that is being fed")
    # A false length word: the first, and one in the middle.
    for position, word in ((0, 3620), (0, 0xFFFF), (130, 5116), (255, 0)):
        wrong = swapped(cont, position, (*cont[position][:4], word, 0))
        refused(with_packet(job, 3, wrong), f"Chunk 3, command {position} .* gives its length")
    # An angle word, or the fifth word.
    refused(with_packet(job, 3, swapped(cont, 7, (*cont[7][:3], 1, 5120, 0))), "must be 0")
    refused(with_packet(job, 3, swapped(cont, 7, (*cont[7][:5], 9))), "must be 0")
    # Outside the window.
    out = (op.listJumpTo, 60000, cont[9][2], 0, 5120, 0)
    refused(with_packet(job, 3, swapped(cont, 9, out)), "outside the field window")


def test_continuation_must_end_where_it_begins_and_begin_where_it_is_checked_from():
    job = stream_job()
    cont = commands_of(job.chunks[3].packets[0])
    loop = [*CORNERS[1:], C0]
    assert [c[1:3] for c in cont] == loop * 64
    # Its last jump goes to another corner (with the true length of a diagonal or not).
    ends_elsewhere = [*cont[:255], dialect.jump(CORNERS[2], CORNERS[3])]
    refused(with_packet(job, 3, ends_elsewhere), "gives its length|must end where it begins")
    # From a start it does not have.
    for start in (CENTRE, CORNERS[1], (C0[0] + 4, C0[1])):
        with pytest.raises(PlanError, match="gives its length"):
            verify.verify_preview_list(job, 3, start, FIELD, STREAM)
        with pytest.raises(PlanError, match="continuation begins on the outline's first point"):
            verify.verify_preview_list(job, 3, start, FIELD, STREAM, plan=PLAN)
    # A point as far from the second corner as the first is: the length fits, the end
    # does not.
    mirror = (CORNERS[1][0], CORNERS[1][1] + 5120)
    with pytest.raises(PlanError, match=r"continuation begins at .* but ends at"):
        verify.verify_preview_list(job, 3, mirror, FIELD, STREAM)
    # Whole loops of another route (backwards) are fine jumps, but not this plan's outline.
    back = [CORNERS[3], CORNERS[2], CORNERS[1], C0] * 64
    backwards = [dialect.jump(to, start) for start, to in zip([C0, *back], back, strict=False)]
    with pytest.raises(PlanError, match="continuation does not trace this plan's outline"):
        verify.verify_preview(with_packet(job, 3, backwards), FIELD, STREAM, PLAN)
    assert verify.verify_preview(with_packet(job, 3, backwards), FIELD, STREAM).chunks == 4
    for index in (2, -1, 4, True):
        with pytest.raises(PlanError):
            verify.verify_preview_list(job, index, "c0", FIELD, STREAM)


def test_stream_lead_in_is_held_to_its_own_rules():
    job = stream_job()
    lead = commands_of(job.chunks[2].packets[0])
    speed = lead[1]
    assert speed[0] == op.listJumpSpeed
    assert lead[6][0] == op.listJumpDelay
    # No end marker, no padding: 255 commands are padded by build_packets.
    refused(with_packet(job, 2, lead[:255]), "would end a list that is being fed")
    refused(
        with_packet(job, 2, swapped(lead, 200, (op.listEndOfList,))),
        "Chunk 2, command 200 .* would end a list that is being fed",
    )
    # The jump speed and the jump delay exactly once, in the head.
    refused(
        with_packet(job, 2, swapped(lead, 2, speed)),
        "Chunk 2, command 2 .* sets it a second time",
    )
    refused(
        with_packet(job, 2, swapped(lead, 5, (op.listJumpDelay, 0))),
        "Chunk 2, command 6 .* sets it a second time",
    )
    refused(
        with_packet(job, 2, swapped(lead, 60, (op.listJumpSpeed, 100))),
        "Chunk 2, command 60 .* after the first jump",
    )
    refused(
        with_packet(job, 2, swapped(lead, 60, (op.listMarkSpeed, 100))),
        "Chunk 2, command 60 .* after the first jump",
    )
    refused(
        with_packet(job, 2, swapped(lead, 1, (op.listMarkSpeed, 100))),
        "jumps before this packet has set listJumpSpeed",
    )
    refused(
        with_packet(job, 2, swapped(lead, 6, (op.listPolygonDelay, 0))),
        "jumps before this packet has set listJumpDelay",
    )
    # No wait, no port write, no mark, and the head starts with listReadyMark.
    for record, why in (
        ((op.listDelayTime, 100), "has no place in a stream lead-in"),
        ((op.listWritePort, 0x0100), "has no place in a stream lead-in"),
        ((op.listMarkTo, *C0, 0, 0), "is not allowed in a preview list"),
        ((op.listFiberOpenMO, 1), "is not allowed in a preview list"),
    ):
        refused(with_packet(job, 2, swapped(lead, 5, record)), f"Chunk 2, command 5 .* {why}")
    refused(with_packet(job, 2, swapped(lead, 0, (op.listJumpDelay, 0))), "must be listReadyMark")
    # Lengths: the first is measured from the centre.
    refused(
        with_packet(job, 2, swapped(lead, HEAD, (op.listJumpTo, *C0, 0, 5120, 0))),
        f"Chunk 2, command {HEAD} .* gives its length",
    )
    # It must end on the first jump's target: here it ends one corner on, all lengths true.
    one_on = [*lead[:255], dialect.jump(CORNERS[1], CORNERS[3])]
    refused(with_packet(job, 2, one_on), "gives its length|does not end on the point")
    # From the centre and from nowhere else.
    for start in (C0, (0x8000, 0x8001)):
        with pytest.raises(PlanError, match="stream lead-in of a preview begins at the centre"):
            verify.verify_preview_list(job, 2, start, FIELD, STREAM)


def hand_stream(plan, settings_):
    """A stream job as the compiler would make it, without the compiler's limits on how
    long a packet lasts: for asking the verifier about packets the compiler refuses."""
    two = compiler.compile_preview(plan, FIELD, replace(settings_, preview_mode="two-list"))
    head = list(dialect.preview_head(settings_, FIELD))
    words = [dialect.to_galvo(dialect.red_trim(point, FIELD), FIELD) for point in plan.preview]
    loop = [*words[1:], words[0]]

    def jumps(start, loops):
        targets = loop * loops
        return [
            dialect.jump(to, begin) for begin, to in zip([start, *targets], targets, strict=False)
        ]

    lead = [*head, dialect.jump(words[0], CENTRE), *jumps(words[0], 62)]
    chunks = [
        *two.chunks,
        compiler.Chunk((packet_of(lead),), 0.0, 0),
        compiler.Chunk((packet_of(jumps(words[0], 64)),), 0.0, 0),
    ]
    return rehashed(two, chunks)


def box(side_mm: float):
    half = side_mm / 2
    return ((-half, -half), (half, -half), (half, half), (-half, half))


@pytest.mark.parametrize(
    ("side_mm", "speed", "match"),
    [
        (5.0, 3000.0, r"Chunk 2 .* would last about 0\.4\d s; it must last from 0\.6 to 23 s"),
        (4.5, 2000.0, r"Chunk 2 .* would last about 0\.56 s"),
        (88.0, 500.0, r"Chunk 2 .* would last about 4\d\.\d\d s; it must last from 0\.6 to 23 s"),
        (88.0, 950.0, r"Chunk [23] .* would last about 23\.\d\d s"),
    ],
)
def test_stream_packet_too_short_or_too_long_is_refused_by_the_verifier(side_mm, speed, match):
    settings_ = settings_for(preview_speed_mm_s=speed)
    plan = make_plan(preview=box(side_mm))
    job = hand_stream(plan, settings_)
    with pytest.raises(PlanError, match=match):
        verify.verify_preview(job, FIELD, settings_, plan)
    first_corner = dialect.to_galvo(plan.preview[0], FIELD)
    with pytest.raises(PlanError, match="it must last from"):
        verify.verify_preview_list(job, 3, first_corner, FIELD, settings_)


def test_hand_made_stream_of_a_box_inside_the_limits_is_the_compilers():
    job = stream_job()
    assert hand_stream(PLAN, STREAM).digest == job.digest


def test_stream_packets_of_another_outline_are_refused_beside_this_plans_lists():
    job = stream_job()
    other_plan = make_plan(preview=tuple((x + 2.0, y) for x, y in SQUARE), digest="cd" * 32)
    other = stream_job(other_plan)
    mixed = rehashed(job, [*job.chunks[:2], *other.chunks[2:]])
    # Without the plan: the stream lead-in ends elsewhere than the loop list begins.
    with pytest.raises(PlanError, match=r"stream lead-in ends at .* but its loop list begins at"):
        verify.verify_preview(mixed, FIELD, STREAM)
    with pytest.raises(PlanError, match="stream lead-in does not trace this plan's outline"):
        verify.verify_preview(mixed, FIELD, STREAM, PLAN)
    # This plan's stream lead-in with the other outline's continuation.
    half = rehashed(job, [*job.chunks[:3], other.chunks[3]])
    refused(half, "Chunk 3, command 0 .* gives its length")


# ================================================================== the rig


class Rig:
    def __init__(self, underrun="wait", *, settings_=STREAM, plan=PLAN, board=SimLmc, **options):
        self.settings = settings_
        self.clock = SimClock()
        self.sim = board(self.clock, SimOptions(underrun=underrun, **options))
        self.redeemed: list = []
        self.link = SafeLink(
            self.sim,
            settings_,
            FIELD,
            cor=None,
            redeem=lambda permit, digest, now: self.redeemed.append(digest) or True,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )
        self.plan = plan
        self.mark = compiler.compile_mark(plan, FIELD, settings_)
        self.preview = compiler.compile_preview(plan, FIELD, settings_)

    def ready(self) -> Rig:
        self.link.open()
        self.link.prepare(self.mark, self.preview, self.plan, LIMITS)
        return self

    def previewing(self) -> Rig:
        self.ready()
        self.link.start_preview()
        return self

    def pump(self, seconds: float, step: float = 0.01) -> list:
        results = []
        end = self.clock.now() + seconds
        while self.clock.now() < end:
            results.append(self.link.pump())
            self.clock.sleep(step)
        return results

    def streaming(self, seconds: float = 0.3) -> Rig:
        self.previewing()
        self.pump(seconds)
        assert self.link.stream_fed is not None
        return self

    def leave_alone(self, seconds: float, step: float = 0.001) -> None:
        for _ in range(round(seconds / step)):
            self.clock.sleep(step)

    def engrave(self) -> None:
        self.sim.set_input(PEDAL, 1)
        permit = Permit(job_digest=self.mark.digest, issued_at=self.clock.now(), nonce="n")
        self.link.start_engrave(permit)

    def finish(self) -> None:
        end = self.clock.now() + 5.0
        while not self.link.pump().finished:
            assert self.clock.now() < end
            self.clock.sleep(0.01)

    @property
    def packets(self) -> tuple[bytes, bytes, bytes, bytes]:
        return tuple(chunk.packets[0] for chunk in self.preview.chunks)  # type: ignore[return-value]

    def held(self) -> int:
        """What the board really holds: packets not yet traced to their end."""
        return self.sim._packets_held()


def wire(sim: SimLmc, start: int = 0) -> list:
    """Every write but the status polls: single commands as six words, packets as bytes."""
    out = []
    for record in sim.records[start:]:
        if record.kind == "list":
            out.append(record.data)
        elif record.opcode != op.ReadPort:
            out.append((record.opcode, *record.data))
    return out


def six(*command: int) -> tuple[int, ...]:
    return (*command, *([0] * (6 - len(command))))


COMMIT, EXECUTE, RESET, STOP = (
    six(op.SetEndOfList),
    six(op.ExecuteList),
    six(op.ResetList),
    six(op.StopExecute),
)
BAD_FLAGS = (
    DISTANCE_WORD,
    FORBIDDEN_OPCODE,
    OVERFLOW,
    WRITE_NOT_READY,
    EXECUTE_WHILE_RUNNING,
    RESET_WHILE_RUNNING,
)


def bad_flags(sim: SimLmc) -> list:
    return [flag for flag in sim.flags if flag.kind in BAD_FLAGS]


def harmless(rig: Rig) -> bytes:
    return dialect.harmless_packet(rig.settings, FIELD)


# ================================================================== feeding


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_stream_is_one_list_fed_while_it_runs_and_the_dot_never_stops(underrun):
    rig = Rig(underrun).ready()
    start = len(rig.sim.records)
    lead_in, loop_list, stream_lead, cont = rig.packets
    rig.link.start_preview()
    assert wire(rig.sim, start) == [six(*c) for c in dialect.preview_before(rig.settings)]

    seen = set()
    stopped = 0
    results = []
    for _ in range(6000):  # 6 s in steps of 1 ms, a pump every 10 ms: seven packets
        if _ % 10 == 0:
            results.append(rig.link.pump())
        rig.clock.sleep(0.001)
        if rig.link.stream_fed is not None:
            seen.add(rig.sim.position)
            stopped += not rig.sim.running

    sent = wire(rig.sim, start)[2:]  # after WritePort(light) and ResetList
    # The stream lead-in, one continuation, ONE ExecuteList, then continuations, each with
    # its SetEndOfList straight after it. Nothing else: no reset, no stop, no harmless list.
    assert sent[:5] == [stream_lead, COMMIT, cont, COMMIT, EXECUTE]
    fed = sent[5:]
    assert len(fed) >= 12
    assert fed == [cont, COMMIT] * (len(fed) // 2)
    assert sent.count(EXECUTE) == 1
    assert lead_in not in sent
    assert loop_list not in sent
    # The board: it never stopped, never ran dry, was never at the centre again, and found
    # every length word true.
    assert stopped == 0
    assert rig.sim.underruns == ()
    assert seen == set(CORNERS)
    assert bad_flags(rig.sim) == []
    assert rig.sim.emissions == ()
    assert all(change.value == 0 for change in rig.sim.mo_log)
    assert {result.activity for result in results} == {Activity.PREVIEWING}
    assert [r.loops for r in results] == sorted(r.loops for r in results)


@pytest.mark.parametrize("underrun", UNDERRUNS)
@pytest.mark.parametrize(
    ("step", "transfer_s"), [(0.001, 0.0), (0.01, 0.0), (0.04, 0.0), (0.01, 0.002), (0.2, 0.0)]
)
def test_never_more_than_two_packets_wait_behind_the_one_being_traced(underrun, step, transfer_s):
    """The "two loads ahead" rule: with the one being traced the board holds at most three
    packets, and at least two once the stream runs, at any pump period and bus speed, also
    with a pump as late as the stall guard lets it be (0.2 s here). And it never runs dry."""
    rig = Rig(underrun, transfer_s=transfer_s).previewing()
    most, least = 0, 99
    end = rig.clock.now() + 12.0
    while rig.clock.now() < end:
        rig.link.pump()
        if rig.link.stream_fed is not None:
            most = max(most, rig.held())
            if rig.clock.now() - rig.link.stream_fed[1] > 0.5:
                least = min(least, rig.held())
        rig.clock.sleep(step)
    assert most == 3
    assert least >= 2
    assert rig.sim.underruns == ()
    assert bad_flags(rig.sim) == []
    assert link.STREAM_QUEUE == 2


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_feeding_follows_the_clock_one_packet_for_each_packet_traced(underrun):
    rig = Rig(underrun).previewing()
    rig.pump(8.0, step=0.005)
    _, _, _, cont = rig.packets
    times = [r.time for r in rig.sim.records if r.kind == "list" and r.data == cont]
    executed = next(r.time for r in rig.sim.records if r.opcode == op.ExecuteList and r.time > 0.1)
    # The second continuation goes right after ExecuteList; the next once the lead-in has
    # been traced; then one each continuation's time.
    assert times[1] - executed < 0.011
    assert times[2] - executed == pytest.approx(LEAD_IN_S, abs=0.012)
    gaps = [b - a for a, b in itertools.pairwise(times[2:])]
    assert len(gaps) >= 6
    assert all(gap == pytest.approx(PACKET_S, abs=0.012) for gap in gaps)


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_loops_says_once_round_after_one_loop_not_after_the_whole_first_packet(underrun):
    """The gate lets a press through only after ``loops >= 1`` (interlock row 14: "The red
    outline has not been traced yet."). The stream lead-in is 62 loops, 0.83 s here and 7 s
    for a 35 x 20 mm box: the gate must not wait for that. ``loops`` is 1 as soon as the
    jump from the centre and one loop are over (16 ms here), by the link's clock."""
    rig = Rig(underrun).previewing()
    previewing_since = rig.clock.now()
    first = None
    results = []
    last_pump = previewing_since
    for _ in range(3000):
        last_pump = rig.clock.now()
        result = rig.link.pump()
        results.append(result.loops)
        if first is None and result.loops >= 1:
            first = last_pump
        rig.clock.sleep(0.001)
    assert results[0] == 0
    assert first is not None
    # Counted from the moment the board was seen running the list, which is the link's
    # own record and comes after the upload (two pumps here), not from the first pump.
    began = rig.link.stream_fed[1]
    execute = [r.time for r in rig.sim.records if r.opcode == op.ExecuteList][-1]
    assert began == pytest.approx(execute, abs=1e-9)
    assert began - previewing_since >= 0.001
    first_loop = verify.verify_preview(rig.preview, FIELD, rig.settings, PLAN).first_loop_seconds
    assert first_loop == pytest.approx(0.0157, abs=0.001)
    # The first pump at or after the loop's end says it: never before, at most a pump late.
    assert first_loop <= first - began < first_loop + 0.001 + 1e-9
    assert first - began < 0.05 < LEAD_IN_S
    # Then 1 plus the packets traced: 2 once the lead-in is through, and so on.
    assert results == sorted(results)
    assert results[-1] == 1 + 1 + int((last_pump - began - LEAD_IN_S) // PACKET_S)
    assert results[-1] >= 3


# ================================================================== the host stops


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_host_that_stops_leaves_the_dot_tracing_for_at_most_three_packets(underrun):
    """The cost, as the contract states it: a stream does not end by itself. With the host
    gone the board traces what it holds, between two and three packets, and then does what
    the switch says. Nothing can emit either way."""
    rig = Rig(underrun).streaming(3.0)
    gone_at = rig.clock.now()
    sent = len(rig.sim.records)
    rig.leave_alone(3 * PACKET_S + 0.5)

    assert len(rig.sim.records) == sent
    (dry_at,) = rig.sim.underruns[:1]
    assert 2 * PACKET_S - 0.05 <= dry_at - gone_at <= 3 * PACKET_S + 0.001
    if underrun == "end":
        assert not rig.sim.running
        assert rig.sim.position == C0  # whole loops: it ran out on the first corner
    else:
        assert rig.sim.running  # still BUSY: waiting on the corner, or tracing on
    if underrun == "wait":
        assert rig.sim.position == C0
    if underrun == "replay":
        before = len(rig.sim.underruns)
        rig.leave_alone(2 * PACKET_S + 0.1)
        # It never stops until the laser is switched off or the host comes back: red only.
        assert len(rig.sim.underruns) >= before + 2
        assert rig.sim.running
    assert rig.sim.emissions == ()
    assert not rig.sim.mo_on
    assert rig.sim.memory_can_emit is False
    assert [flag for flag in rig.sim.flags if flag.kind == DISTANCE_WORD] == []


@pytest.mark.parametrize("underrun", UNDERRUNS)
@pytest.mark.parametrize("pause_s", [0.3, 1.0, 5.0])
def test_host_that_wakes_after_a_stall_stops_the_preview_and_feeds_nothing(underrun, pause_s):
    rig = Rig(underrun).streaming(1.2)
    sent = len(rig.sim.records)
    _, _, _, cont = rig.packets

    rig.leave_alone(pause_s)
    with pytest.raises(Stalled, match="stalled while showing the red outline"):
        rig.link.pump()

    after = wire(rig.sim, sent)
    assert cont not in after
    assert after[:2] == [six(op.Fiber_SetMo), STOP]
    assert [step for step in after if isinstance(step, bytes)] == [harmless(rig)]
    assert rig.link.mode is LinkMode.IDLE
    rig.leave_alone(0.2)
    assert rig.sim.position == CENTRE
    assert not rig.sim.running
    # A new tap: a new stream, from the centre.
    again = len(rig.sim.records)
    rig.link.start_preview()
    rig.pump(1.5)
    assert [s for s in wire(rig.sim, again) if isinstance(s, bytes)][:2] == list(rig.packets[2:])
    assert rig.link.stream_fed is not None
    assert [flag for flag in rig.sim.flags if flag.kind in BAD_FLAGS] == []


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_stop_is_the_exit_sequence_and_the_backlog_is_gone(underrun):
    rig = Rig(underrun).streaming(2.0)
    assert rig.held() >= 2
    start = len(rig.sim.records)

    rig.link.stop("the pedal was tapped")

    expected = [
        step if isinstance(step, bytes) else six(*step)
        for step in dialect.exit_sequence(rig.settings, FIELD)
    ]
    assert wire(rig.sim, start) == expected
    rig.leave_alone(0.2)
    assert rig.link.mode is LinkMode.IDLE
    assert not rig.sim.running
    assert rig.sim.position == CENTRE
    assert rig.sim.port_word == 0
    # Only the harmless list is left in the board.
    assert len(rig.sim.memory) == LIST_COMMANDS
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("underrun", UNDERRUNS)
@pytest.mark.parametrize("after_s", [0.02, 0.5, 2.3])
def test_engraving_from_a_stream_parks_at_the_centre_and_marks_the_plan(underrun, after_s):
    """The hand-over is the one of the two lists, word for word: StopExecute (which wipes
    the record), ResetList and the harmless list, then the first chunk, whose first packet
    the allow-list admits only with the beam on record at the centre."""
    rig = Rig(underrun).previewing()
    rig.pump(after_s)
    start = len(rig.sim.records)

    rig.engrave()

    sent = wire(rig.sim, start)
    assert sent[0] == STOP
    assert sent[1:5] == [RESET, harmless(rig), COMMIT, EXECUTE]
    assert [s for s in sent if isinstance(s, bytes)][:2] == [
        harmless(rig),
        rig.mark.chunks[0].packets[0],
    ]
    rig.finish()
    lines = [
        (dialect.to_galvo(a, FIELD), dialect.to_galvo(b, FIELD))
        for path in PLAN.passes[0].paths
        for a, b in zip(path.points, path.points[1:], strict=False)
    ]
    assert [(e.start, e.end) for e in rig.sim.emissions] == lines
    assert bad_flags(rig.sim) == []
    assert rig.redeemed == [rig.mark.digest]
    assert rig.packets[3] not in [s for s in wire(rig.sim, start) if isinstance(s, bytes)]


# ================================================================== running dry


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_a_starved_stream_does_what_the_switch_says_and_the_link_stays_safe(underrun, caplog):
    """The three behaviours of a board whose feed runs dry, and what the link does.

    * ends: the link sees not-BUSY and takes nothing from a list that ran out: the
      ordinary stop (StopExecute, ResetList, the harmless list), then two lists from the
      lead-in for the rest of the preview, with one warning.
    * waits, replays: the board stays BUSY and the link sees nothing. The stop works."""
    rig = Rig(underrun).streaming(2.0)
    lead_in, loop_list, _, cont = rig.packets
    rig.link.starve_trace()
    start = len(rig.sim.records)
    loops_before = rig.link.pump().loops

    with caplog.at_level(logging.WARNING, logger="laserstation.lmc.link"):
        results = rig.pump(3 * PACKET_S + 1.0)

    sent = wire(rig.sim, start)
    assert cont not in sent  # starved: no continuation, whatever the count says
    assert len(rig.sim.underruns) >= 1
    assert [r.loops for r in results] == sorted(r.loops for r in results)
    assert results[0].loops >= loops_before
    if underrun == "end":
        assert rig.link.stream_fed is None
        assert rig.link.mode is LinkMode.PREVIEW
        assert sent[:5] == [STOP, RESET, harmless(rig), COMMIT, EXECUTE]
        assert sent[5:10] == [
            *[six(*c) for c in dialect.preview_before(rig.settings)],
            lead_in,
            COMMIT,
            EXECUTE,
        ]
        lists = [s for s in sent[10:] if isinstance(s, bytes)]
        assert lists
        assert set(lists) == {loop_list}
        assert "fed list was seen to have ended" in caplog.text
        assert caplog.text.count("fed list was seen to have ended") == 1
        assert results[-1].loops > loops_before
    else:
        assert sent == []
        assert rig.link.stream_fed is not None
        assert rig.sim.running
        assert "fed list" not in caplog.text
    assert [flag for flag in rig.sim.flags if flag.kind in BAD_FLAGS] == []
    # Whatever happened, the stop is the ordinary one and the beam goes home.
    rig.link.stop("done")
    rig.leave_alone(0.2)
    assert rig.link.mode is LinkMode.IDLE
    assert rig.sim.position == CENTRE
    assert not rig.sim.running
    assert rig.sim.emissions == ()


def test_fallback_after_a_dry_end_brings_the_beam_home_before_the_lead_in():
    # No position is taken from a fed list that ran out: the record is wiped by the
    # StopExecute and made again by the harmless list.
    rig = Rig("end").streaming(2.0)
    rig.link.starve_trace()
    rig.leave_alone(3 * PACKET_S)  # shorter than the stall limit would allow: step by step
    rig.link._last_transfer_at = rig.clock.now()  # no stall: only the board ran dry
    assert not rig.sim.running
    assert rig.sim.position == C0
    start = len(rig.sim.records)

    rig.link.pump()

    # That one pump stopped, reset and ran the harmless list to its end: the beam is at the
    # centre by the link's record and on the board, nothing runs, and nothing else was
    # loaded. The lead-in follows in the next pump, from the centre.
    assert rig.link._rests_at == CENTRE
    assert not rig.sim.running
    assert rig.sim.position == CENTRE
    sent = wire(rig.sim, start)
    assert [step for step in sent if isinstance(step, bytes)] == [harmless(rig)]
    assert sent[:2] == [STOP, RESET]
    rig.clock.sleep(0.001)
    rig.link.pump()
    packets = [step for step in wire(rig.sim, start) if isinstance(step, bytes)]
    assert packets == [harmless(rig), rig.packets[0]]
    rig.pump(0.5)
    assert rig.link.stream_fed is None
    assert [flag for flag in rig.sim.flags if flag.kind in BAD_FLAGS] == []
    # And an engraving from there still begins from the centre.
    rig.engrave()
    rig.finish()
    assert len(rig.sim.emissions) == 6
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_a_board_stuck_not_ready_while_a_packet_is_due_is_a_fault(underrun):
    rig = Rig(underrun).streaming(1.2)
    rig.sim.faults = SimFaults(never_ready=True)
    # The READY watchdog of the feed; or, on a board that ends a dry list first, the same
    # complaint from the home jump of the fallback. A fault either way.
    with pytest.raises(ControllerError, match=r"not ready for the next list|not become ready"):
        rig.pump(6.0, step=0.01)
    assert rig.link.mode is LinkMode.FAULT


# ================================================================== the allow-list


def refused_write(rig: Rig, data: bytes) -> None:
    before = len(rig.sim.records)
    with pytest.raises(InterlockError):
        rig.link._write(data)
    assert len(rig.sim.records) == before


def fresh(rig: Rig) -> None:
    """A status read in this call, as pump() reads one."""
    rig.link._fresh = False
    rig.link._poll()


def test_stream_packets_go_in_their_order_only_and_execute_list_once_after_both_commits():
    rig = Rig().previewing()
    _, _, lead, cont = rig.packets
    two_list_lead_in, loop_list = rig.packets[:2]
    execute = encode_command(op.ExecuteList)
    # Nothing but the stream lead-in first.
    for packet in (cont, two_list_lead_in, loop_list, bytes(bytearray(lead))):
        refused_write(rig, packet)
    refused_write(rig, execute)
    rig.link._write(lead)
    for packet in (lead, cont):
        refused_write(rig, packet)  # not before the lead-in's SetEndOfList
    refused_write(rig, execute)  # one packet, not committed
    rig.link._command(op.SetEndOfList, 0)
    refused_write(rig, execute)  # one packet committed: a stream starts with two
    refused_write(rig, lead)
    rig.link._write(cont)
    refused_write(rig, cont)
    refused_write(rig, execute)  # the second written, not committed
    rig.link._command(op.SetEndOfList, 0)
    refused_write(rig, cont)  # a third before ExecuteList
    rig.link._command(op.ExecuteList)
    assert rig.sim.running
    refused_write(rig, execute)  # a second ExecuteList into the running list
    rig.link._command(op.SetEndOfList, 0)
    refused_write(rig, execute)
    # Two in all: the harmless list's at connect, and the stream's one.
    assert [r.opcode for r in rig.sim.records].count(op.ExecuteList) == 2


def running_stream(underrun="wait") -> Rig:
    rig = Rig(underrun).streaming(0.3)
    rig.clock.sleep(LEAD_IN_S)  # the lead-in is traced: one packet waits, a second may go
    fresh(rig)
    assert rig.link._view.stream.queued(rig.clock.now()) == 1
    return rig


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_continuation_goes_into_the_running_list_only_under_the_stream_rule(underrun):
    rig = running_stream(underrun)
    cont = rig.packets[3]
    stream = rig.link._view.stream
    # The positive control: it goes, with its SetEndOfList after it.
    rig.link._write(cont)
    refused_write(rig, cont)  # not before the SetEndOfList of the one before
    rig.link._command(op.SetEndOfList, 0)
    assert stream.queued(rig.clock.now()) == 2
    fresh(rig)
    refused_write(rig, cont)  # two already wait: the board would take about 638
    refused_write(rig, bytes(bytearray(cont)))
    # One packet's time later one has been traced, and one more may go.
    rig.clock.sleep(PACKET_S)
    fresh(rig)
    assert rig.link._busy()
    assert rig.link._ready()
    rig.link._fresh = False
    refused_write(rig, cont)  # BUSY and READY, but not read in this call: any time ago
    rig.link._fresh = True
    rig.link._status &= ~0x0020
    refused_write(rig, cont)  # READY clear
    rig.link._status = (rig.link._status | 0x0020) & ~STATUS_BUSY
    refused_write(rig, cont)  # not BUSY: the list is not running
    fresh(rig)
    rig.link._write(cont)
    rig.link._command(op.SetEndOfList, 0)
    # Two packets' time on, none waits: one may go, and a second only once the first has
    # its SetEndOfList, though the count alone would let it.
    rig.clock.sleep(2 * PACKET_S)
    fresh(rig)
    assert stream.queued(rig.clock.now()) == 0
    rig.link._write(cont)
    rig.link._fresh = True
    rig.link._status |= 0x0020 | STATUS_BUSY
    assert stream.queued(rig.clock.now()) == 1
    refused_write(rig, cont)  # the one before is written, not committed
    rig.link._command(op.SetEndOfList, 0)
    rig.clock.sleep(0.001)  # READY is clear for a moment after a commit
    fresh(rig)
    rig.link._write(cont)
    rig.link._command(op.SetEndOfList, 0)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("underrun", UNDERRUNS)
@pytest.mark.parametrize(
    "cut",
    ["StopExecute", "ResetList", "starved", "record wiped", "another row", "idle", "engraving"],
)
def test_continuation_is_refused_after_anything_that_ends_the_stream(underrun, cut):
    rig = running_stream(underrun)
    cont = rig.packets[3]
    assert rig.link._view.stream.sent >= 3
    if cut == "StopExecute":
        rig.link._command(op.StopExecute)
    elif cut == "ResetList":
        with pytest.raises(ControllerProtocolError):
            rig.link._command(op.ResetList)  # answered BUSY: a fault of its own
    elif cut == "starved":
        rig.link.starve_trace()
    elif cut == "record wiped":
        rig.link._rests_at = None
    elif cut == "another row":
        for row in (link._Row.IDLE, link._Row.JUMP_LIST, link._Row.EXIT, link._Row.HARMLESS):
            rig.link._row = row
            refused_write(rig, cont)
        rig.link._row = link._Row.OPENING
    elif cut == "idle":
        rig.link.stop("x")
    else:
        rig.link.stop("x")
        rig.link._begin_job(rig.link._prepared)
        assert rig.link.mode is LinkMode.ENGRAVING
        rig.link._command(op.ResetList)
    fresh(rig) if cut in ("starved", "record wiped") else None
    refused_write(rig, cont)
    assert rig.sim.emissions == ()


@pytest.mark.parametrize("underrun", UNDERRUNS)
@pytest.mark.parametrize("cut", ["ResetList", "StopExecute", "ExecuteList"])
def test_continuation_is_refused_once_the_list_is_no_longer_the_one_this_link_started(
    underrun, cut
):
    """Added after review (2026-11-20). In the test above three or more packets are out
    when the list is cut, and the count of waiting packets alone refuses the next (nothing
    counts as traced once the list is not live). Here exactly two are out, straight after
    the stream's ExecuteList: one waits, the count would let a third go, every other
    condition is met, and only "the list this link started, with no StopExecute, ResetList
    or ExecuteList written since" refuses it."""
    rig = Rig(underrun).previewing()
    for _ in range(50):
        rig.link.pump()
        if rig.link._view.stream.executed:
            break
        rig.clock.sleep(0.001)
    stream = rig.link._view.stream
    assert (stream.sent, stream.committed, stream.live) == (2, 2, True)
    cont = rig.packets[3]
    # The positive control, on a twin: as things stand the third packet may go.
    twin = Rig(underrun).previewing()
    while not twin.link._view.stream.executed:
        twin.link.pump()
        twin.clock.sleep(0.001)
    twin.clock.sleep(0.001)
    fresh(twin)
    twin.link._write(twin.packets[3])

    if cut == "ResetList":
        with pytest.raises(ControllerProtocolError):
            rig.link._command(op.ResetList)  # answered BUSY: a fault of its own
        rig.link._memory = link._Memory.JUMPS  # even were the memory still taken for jumps
    elif cut == "StopExecute":
        rig.link._command(op.StopExecute)
    else:
        stream.live = False  # what the allow-list notes when an ExecuteList is written
    assert stream.live is False
    # Everything else is as the rule wants it: committed, the record, BUSY and READY read in
    # this call, fewer than two waiting.
    rig.clock.sleep(0.001)
    fresh(rig)
    rig.link._status |= STATUS_BUSY | 0x0020
    rig.link._rests_at = stream.plan.end
    assert stream.committed == stream.sent == 2
    assert stream.queued(rig.clock.now()) < link.STREAM_QUEUE
    refused_write(rig, cont)
    assert rig.sim.emissions == ()


def test_continuation_never_goes_in_a_two_list_preview_or_before_a_list_was_seen_running():
    rig = Rig(settings_=TWO_LIST)
    rig.preview = compiler.compile_preview(PLAN, FIELD, STREAM)  # four chunks, two-list mode
    rig.previewing()
    rig.pump(0.5)
    assert rig.link.stream_fed is None
    for packet in rig.packets[2:]:
        fresh(rig)
        refused_write(rig, packet)

    class Ignores(SimLmc):
        ignore = False

        def _execute(self, now: float) -> None:
            if not self.ignore:
                super()._execute(now)  # otherwise the board ignores the ExecuteList

    rig = Rig(board=Ignores).previewing()
    rig.sim.ignore = True
    with pytest.raises(ControllerProtocolError, match="was not seen running"):
        rig.pump(0.5)
    assert rig.link.mode is LinkMode.FAULT
    assert [s for s in wire(rig.sim) if s == rig.packets[3]] == [rig.packets[3]]


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_a_four_chunk_job_in_two_list_mode_runs_as_two_lists(underrun):
    rig = Rig(underrun, settings_=TWO_LIST)
    rig.preview = compiler.compile_preview(PLAN, FIELD, STREAM)
    rig.ready()
    start = len(rig.sim.records)
    rig.link.start_preview()
    rig.pump(2.5)
    lead_in, loop_list, _, _ = rig.packets
    packets = [s for s in wire(rig.sim, start) if isinstance(s, bytes)]
    assert packets[0] == lead_in
    assert set(packets[1:]) == {loop_list}
    rig.link.stop("x")
    # And run_jump_list picks among its two lists, as for any trace.
    rig.link.forget()
    start = len(rig.sim.records)
    rig.link.run_jump_list(rig.preview)
    rig.leave_alone(1.2)
    rig.link.run_jump_list(rig.preview)
    packets = [s for s in wire(rig.sim, start) if isinstance(s, bytes)]
    assert packets == [lead_in, loop_list]
    assert bad_flags(rig.sim) == []


def test_prepare_refuses_a_job_whose_stream_packets_are_not_this_plans():
    rig = Rig()
    rig.link.open()
    other = stream_job(make_plan(preview=tuple((x + 2.0, y) for x, y in SQUARE), digest="cd" * 32))
    for chunks in (
        [*rig.preview.chunks[:2], *other.chunks[2:]],
        [*rig.preview.chunks[:3], other.chunks[3]],
        rig.preview.chunks[:3],
        [*rig.preview.chunks[:2], rig.preview.chunks[3], rig.preview.chunks[2]],
    ):
        with pytest.raises(PlanError):
            rig.link.prepare(rig.mark, rehashed(rig.preview, chunks), PLAN, LIMITS)
        with pytest.raises(ControllerError):
            rig.link.start_preview()
    rig.link.prepare(rig.mark, rig.preview, PLAN, LIMITS)


# ================================================================== start_trace


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_start_trace_streams_a_job_with_no_plan_and_nothing_can_be_engraved_from_it(underrun):
    rig = Rig(underrun, settings_=TWO_LIST)  # whatever the configuration says
    rig.link.open()
    job = compiler.compile_preview(PLAN, FIELD, STREAM)
    rig.link.start_trace(job, stream=True)
    assert rig.link.mode is LinkMode.PREVIEW
    rig.pump(2.0)
    assert rig.link.stream_fed is not None
    assert rig.link.stream_fed[0] >= 3
    assert rig.sim.underruns == ()
    # A permit for anything: there is no prepared job, so the start is refused and the
    # trace stopped. Nothing emits.
    rig.sim.set_input(PEDAL, 1)
    with pytest.raises(StartRefused, match="No job has been prepared"):
        rig.link.start_engrave(Permit(rig.mark.digest, rig.clock.now(), "n"))
    assert rig.link.mode is LinkMode.IDLE
    rig.leave_alone(0.2)
    assert rig.sim.position == CENTRE
    assert rig.sim.emissions == ()
    assert rig.redeemed == []
    assert bad_flags(rig.sim) == []


def test_start_trace_refuses_while_a_job_is_prepared():
    """Otherwise: prepare a job, trace another outline, and a permit would engrave the
    prepared plan from a red box that was never its own (ruling 8)."""
    rig = Rig().ready()
    other = stream_job(make_plan(preview=tuple((x + 2.0, y) for x, y in SQUARE), digest="cd" * 32))
    sent = len(rig.sim.records)
    with pytest.raises(ControllerError, match="A job is prepared"):
        rig.link.start_trace(other, stream=True)
    with pytest.raises(ControllerError, match="A job is prepared"):
        rig.link.start_trace(rig.preview, stream=False)
    assert len(rig.sim.records) == sent
    assert rig.link.mode is LinkMode.IDLE
    rig.link.forget()
    rig.link.start_trace(other, stream=True)
    with pytest.raises(ControllerError):
        rig.link.prepare(rig.mark, rig.preview, PLAN, LIMITS)  # not while tracing


def test_start_trace_and_starve_trace_refuse_what_they_cannot_do():
    rig = Rig()
    two = compiler.compile_preview(PLAN, FIELD, TWO_LIST)
    with pytest.raises(ControllerError):
        rig.link.start_trace(two, stream=False)  # closed
    rig.link.open()
    with pytest.raises(PlanError, match="holds no stream packets"):
        rig.link.start_trace(two, stream=True)
    with pytest.raises(PlanError):
        rig.link.start_trace(rig.mark, stream=False)
    with pytest.raises(ControllerError):
        rig.link.starve_trace()  # idle
    assert rig.link.mode is LinkMode.IDLE
    # A two-list trace through start_trace is the two-list preview.
    start = len(rig.sim.records)
    rig.link.start_trace(two, stream=False)
    with pytest.raises(ControllerError, match="No stream is running"):
        rig.link.starve_trace()
    rig.pump(2.5)
    packets = [s for s in wire(rig.sim, start) if isinstance(s, bytes)]
    assert packets[0] == two.chunks[0].packets[0]
    assert set(packets[1:]) == {two.chunks[1].packets[0]}
    rig.link.stop("x")
    rig.link.start_trace(stream_job(), stream=True)
    with pytest.raises(ControllerError, match="No stream is running"):
        rig.link.starve_trace()  # not yet seen running


# ============================================ found in review (2026-11-20): the start

REMARK = 15


def pulse_remark(rig: Rig) -> None:
    """The board's ReMark input, or the head's Mark button: it runs what it holds."""
    rig.sim.set_input(REMARK, 0)
    rig.clock.sleep(0.002)
    rig.sim.set_input(REMARK, 1)


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_a_list_the_board_starts_itself_between_the_streams_two_packets_is_a_fault(underrun):
    """The stream version of test_board_that_shows_busy_when_a_preview_packet_is_due_...
    (test_lmc_link.py). The first two packets of a stream go in two pump() calls: READY is
    clear for a moment after the lead-in's commit. In between the board holds a committed
    list nobody has started, and a ReMark edge then makes it run the lead-in by itself.
    The link must fault (the board did what nobody asked) and must not write the
    continuation or the ExecuteList into that running list. Until this test both BUSY
    guards before the stream's start could be taken out together and nothing noticed."""
    rig = Rig(underrun, remark_bit=REMARK).previewing()
    rig.link.pump()
    stream = rig.link._view.stream
    assert (stream.sent, stream.committed, stream.executed) == (1, 1, False)
    assert not rig.sim.running
    assert [s for s in wire(rig.sim) if isinstance(s, bytes)][-1] == rig.packets[2]
    executes = [r.opcode for r in rig.sim.records].count(op.ExecuteList)

    pulse_remark(rig)
    assert rig.sim.running  # the committed lead-in, started by the board
    start = len(rig.sim.records)

    with pytest.raises(ControllerProtocolError, match="did not start") as caught:
        rig.pump(0.05, step=0.001)

    assert not isinstance(caught.value, InterlockError)
    assert rig.link.mode is LinkMode.FAULT
    sent = wire(rig.sim, start)
    assert rig.packets[3] not in sent
    assert rig.packets[2] not in sent
    # The fault's exit sequence, and nothing else: its one ExecuteList is the harmless list's.
    assert [step for step in sent if isinstance(step, bytes)] == [harmless(rig)]
    assert sent.count(EXECUTE) == 1
    assert sent.index(STOP) < sent.index(RESET) < sent.index(harmless(rig)) < sent.index(EXECUTE)
    assert [r.opcode for r in rig.sim.records].count(op.ExecuteList) == executes + 1
    assert [f for f in rig.sim.flags if f.kind in (EXECUTE_WHILE_RUNNING, WRITE_NOT_READY)] == []
    rig.leave_alone(0.2)
    assert not rig.sim.running
    assert rig.sim.position == CENTRE
    assert rig.sim.emissions == ()


def test_a_board_that_lies_busy_before_the_streams_second_packet_is_a_fault_not_a_bug():
    # The same guard without a ReMark input: any BUSY shown while the first continuation
    # is due, with no list of the link's running.
    rig = Rig().previewing()
    rig.link.pump()
    assert rig.link._view.stream.sent == 1
    start = len(rig.sim.records)
    rig.sim.faults = SimFaults(busy_forever=True)
    with pytest.raises(ControllerProtocolError, match="did not start") as caught:
        rig.pump(0.05, step=0.001)
    assert not isinstance(caught.value, InterlockError)
    assert rig.link.mode is LinkMode.FAULT
    assert rig.packets[3] not in wire(rig.sim, start)


def test_first_continuation_is_refused_while_the_last_reply_shows_a_list_running():
    # The allow-list's own half of that guard, asked directly.
    rig = Rig().previewing()
    rig.link.pump()
    rig.clock.sleep(0.001)
    fresh(rig)
    rig.link._status |= STATUS_BUSY
    refused_write(rig, rig.packets[3])
    rig.link._status &= ~STATUS_BUSY
    rig.link._write(rig.packets[3])  # the positive control


def without_the_home_jump(rig: Rig) -> None:
    """A link whose home jump is left out whenever it has any record of where the beam
    rests (the reviewer's mutant of 2026-11-19, as in test_lmc_link.py)."""
    real = rig.link._go_home

    def trusting() -> None:
        if rig.link._rests_at is None:
            real()

    rig.link._go_home = trusting


def assert_no_stream_began(rig: Rig, start: int) -> None:
    sent = wire(rig.sim, start)
    assert rig.packets[2] not in sent
    assert rig.packets[3] not in sent
    assert rig.link.stream_fed is None
    assert rig.sim.emissions == ()


def test_stream_lead_in_is_refused_when_the_home_jump_was_left_out_after_a_trace():
    """Added after review (2026-11-20), as ad39030 did for the first chunk of a job. The
    stream lead-in begins with a jump whose length is true only from the centre. After a
    trace the beam rests on the outline's first corner; were the home jump left out, the
    lead-in must not go: the allow-list holds it to the link's record of the centre."""
    rig = Rig().ready()
    rig.link.run_jump_list(rig.preview)
    rig.leave_alone(1.5)
    assert rig.sim.position == C0
    assert rig.link.poll().busy is False
    without_the_home_jump(rig)
    start = len(rig.sim.records)

    rig.link.start_preview()
    with pytest.raises(InterlockError, match="a list packet that is not the one due"):
        rig.pump(0.05, step=0.001)

    assert rig.sim.position == C0  # the beam was never moved
    assert_no_stream_began(rig, start)


def test_no_lead_in_goes_when_no_home_jump_follows_a_dry_end():
    # After a fed list was seen to have ended, the stop wipes the record. With no home jump
    # at all after it, nobody knows where the beam is, and no lead-in goes: neither the
    # two lists' nor, in the next preview, a stream's.
    rig = Rig("end").streaming(2.0)
    rig.link.starve_trace()
    rig.leave_alone(3 * PACKET_S)
    rig.link._last_transfer_at = rig.clock.now()
    assert not rig.sim.running
    rig.link._go_home = lambda: None
    start = len(rig.sim.records)

    with pytest.raises(InterlockError, match="a list packet that is not the one due"):
        rig.pump(0.05, step=0.001)

    # (Only a board that ends a dry list takes this path.) The refusal is a fault, whose
    # exit sequence loads the harmless list; no list of the outline went out.
    assert rig.link.mode is LinkMode.FAULT
    sent = wire(rig.sim, start)
    assert [step for step in sent if isinstance(step, bytes)] == [harmless(rig)]
    assert rig.sim.emissions == ()


def test_stream_lead_in_is_due_only_with_the_beam_on_record_at_the_centre():
    # Each case writes that rig's own lead-in (corrected 2026-11-20, re-review: another
    # rig's packet is refused by identity whatever the record says, so the record was not
    # what refused it).
    for record in (None, C0, (CENTRE[0], CENTRE[1] + 1)):
        rig = Rig().previewing()
        rig.link._rests_at = record
        refused_write(rig, rig.packets[2])
    # The record at the centre is not enough while the last reply shows a list running.
    rig = Rig().previewing()
    rig.link._status |= STATUS_BUSY
    refused_write(rig, rig.packets[2])
    rig = Rig().previewing()
    assert rig.link._rests_at == CENTRE
    rig.link._write(rig.packets[2])
    assert rig.sim.records[-1].data == rig.packets[2]


class StartsLate(SimLmc):
    """A board that answers ExecuteList with its plain status and starts the list 2 ms
    later (as StartsListsWhenItLikes in test_lmc_link.py)."""

    late_s = 0.002

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self._start_at: float | None = None
        self.started: list[float] = []

    def _execute(self, now: float) -> None:
        self._executed_once = True
        self._start_at = now + self.late_s

    def _advance(self, target: float) -> None:
        if self._start_at is not None and target >= self._start_at:
            at, self._start_at = self._start_at, None
            super()._advance(at)
            self._start_run(at)
            self.started.append(at)
        super()._advance(target)


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_packets_count_as_traced_from_the_first_busy_seen_not_from_the_reply(underrun):
    """Changed after review (2026-11-20). On a board whose ExecuteList reply does not yet
    show BUSY, the stream's clock starts when BUSY is first seen: by then the list
    certainly runs, so "once round" is never said before the dot has been round."""
    rig = Rig(underrun, board=StartsLate).previewing()
    loops = {}
    for _ in range(400):
        now = rig.clock.now()
        loops[now] = rig.link.pump().loops
        rig.clock.sleep(0.0005)
    execute = [r.time for r in rig.sim.records if r.opcode == op.ExecuteList][-1]
    board_began = rig.sim.started[-1]
    assert board_began == pytest.approx(execute + 0.002)
    began = rig.link.stream_fed[1]
    assert board_began <= began <= board_began + 0.0011
    first_loop = verify.verify_preview(rig.preview, FIELD, rig.settings, PLAN).first_loop_seconds
    said = min(at for at, count in loops.items() if count >= 1)
    assert said >= board_began + first_loop  # never before the dot has really been round
    assert said < board_began + first_loop + 0.002
    assert bad_flags(rig.sim) == []


FLAT = ((-5.0, -5.0), (-5.0, -5.0), (5.0, 5.0), (5.0, 5.0))
"""A box of no width: its second corner is its first, its fourth is its third."""


@pytest.mark.parametrize("with_plan", [True, False])
def test_once_round_is_counted_in_jumps_not_seen_by_position(with_plan):
    """Found in review (2026-11-20). "Once round" was the first return to the outline's
    first point. An outline that repeats its first point is back on it after one jump of no
    length, long before it is round: the gate would have been told "one loop" about 7 ms
    into a loop of 35 ms. Now the jumps of one loop are counted."""
    slow = settings_for(preview_speed_mm_s=1000.0)
    plan = make_plan(preview=FLAT)
    job = hand_stream(plan, slow)
    report = verify.verify_preview(job, FIELD, slow, plan if with_plan else None)
    out = math.hypot(5.0, 5.0) / 1000.0  # the centre to the first corner
    loop = 2 * math.hypot(10.0, 10.0) / 1000.0  # there and back along the diagonal
    assert report.first_loop_seconds == pytest.approx(out + loop, rel=2e-3)
    assert report.first_loop_seconds > 4 * out
    assert report.stream_seconds[0] == pytest.approx(out + 62 * loop, rel=2e-3)


def test_once_round_of_an_ordinary_box_is_unchanged_with_the_plan_and_without():
    job = stream_job()
    expected = (math.hypot(5.0, 5.0) + 40.0) / 3000.0
    for plan in (PLAN, None):
        report = verify.verify_preview(job, FIELD, STREAM, plan)
        assert report.first_loop_seconds == pytest.approx(expected, rel=2e-3)


# ================================================================== faults, swept


@pytest.mark.parametrize("underrun", UNDERRUNS)
@pytest.mark.parametrize("kind", ["fail_write", "fail_read", "all_ones_reply_at", "short_reply_at"])
def test_a_fault_at_every_transfer_of_a_stream_session_never_emits_and_never_is_a_bug(
    underrun, kind
):
    """Every write, or every read, of a session in turn: preview as a stream for 2.2 s,
    then a hold that engraves to the end. Whatever fails: no mark without the permit having
    been redeemed, no InterlockError (the error for a bug), no continuation after the
    fault, and a link in FAULT or done."""

    def session(rig: Rig) -> None:
        rig.ready()
        rig.link.start_preview()
        rig.pump(2.2)
        rig.engrave()
        rig.finish()

    clean = Rig(underrun)
    session(clean)
    count = clean.sim.write_count if kind == "fail_write" else clean.sim.read_count
    first = Rig(underrun)
    first.link.open()
    opened = first.sim.write_count if kind == "fail_write" else first.sim.read_count
    fed = set()
    for index in range(opened + 1, count + 1):  # every transfer (every third until review)
        rig = Rig(underrun)
        rig.sim.faults = SimFaults(**{kind: index})
        try:
            session(rig)
        except InterlockError as error:  # pragma: no cover - the failure this test is for
            raise AssertionError(f"{kind} at {index}: {error}") from error
        except (ControllerError, StartRefused, Stalled):
            pass
        fed.add(sum(1 for step in wire(rig.sim) if step == rig.packets[3]))
        if rig.sim.emissions:
            assert rig.redeemed == [rig.mark.digest], (kind, index)
        assert all(e.mo_on for e in rig.sim.emissions)
        assert [f for f in rig.sim.flags if f.kind in (FORBIDDEN_OPCODE, OVERFLOW)] == []
        if rig.link.mode is LinkMode.FAULT:
            after = len(rig.sim.records)
            with pytest.raises(ControllerError):
                rig.link.pump()
            assert len(rig.sim.records) == after
    # The faults fell in every stretch of the feed: before the first continuation, after
    # one, after two, and so on to a session that fed them all.
    clean_fed = sum(1 for step in wire(clean.sim) if step == clean.packets[3])
    assert clean_fed >= 4
    assert fed >= set(range(clean_fed + 1))


# ================================================================== the simulator


def test_simulator_counts_only_untraced_packets_against_its_capacity():
    """A12: fed far past what it holds, the board said READY again as it traced. Here the
    count goes down by whole packets; everything stays in ``memory`` for the replays the
    safety tests are about."""
    rig = Rig(capacity_packets=3).streaming(0.3)
    assert rig.held() == 3
    assert not rig.sim.ready  # full: three packets, none traced to its end yet
    assert len(rig.sim.memory) == 3 * LIST_COMMANDS
    freed = False
    for _ in range(600):  # seven more packets through a board that holds three
        rig.link.pump()
        assert rig.held() <= 3
        freed = freed or (rig.held() == 2 and rig.sim.ready)
        rig.clock.sleep(0.01)
    assert freed  # the lead-in was traced, so there was room again
    assert [flag for flag in rig.sim.flags if flag.kind in (OVERFLOW, WRITE_NOT_READY)] == []
    assert len(rig.sim.memory) >= 9 * LIST_COMMANDS
    assert rig.sim.underruns == ()


def test_simulator_replays_the_last_packet_when_the_feed_runs_dry():
    rig = Rig("replay").streaming(1.0)
    rig.leave_alone(3 * PACKET_S)
    first = rig.sim.underruns[0]
    rig.leave_alone(3 * PACKET_S)
    # One pass of the last committed packet for each underrun, from its first command.
    gaps = [b - a for a, b in zip(rig.sim.underruns, rig.sim.underruns[1:], strict=False)]
    assert len(gaps) >= 2
    assert all(gap == pytest.approx(PACKET_S, rel=2e-3) for gap in gaps)
    assert rig.sim.running
    assert rig.sim.underruns[0] == first
    assert [flag for flag in rig.sim.flags if flag.kind == DISTANCE_WORD] == []
    # A packet committed during a replay is run when the pass under way is over.
    held = rig.held()
    rig.link._last_transfer_at = rig.clock.now()
    fresh(rig)
    rig.link._view.stream.started_at = rig.clock.now() - LEAD_IN_S - 50 * PACKET_S
    rig.link._write(rig.packets[3])
    rig.link._command(op.SetEndOfList, 0)
    assert rig.held() == held + 1
    seen = len(rig.sim.underruns)
    rig.leave_alone(2 * PACKET_S + 0.01)
    assert len(rig.sim.underruns) == seen + 1  # the pass, the new packet, then dry again


def test_simulator_refuses_an_unknown_underrun():
    with pytest.raises(ValueError, match="'wait', 'end' or 'replay'"):
        SimOptions(underrun="loop")


def test_status_words_of_a_stream_are_those_a12_shows():
    # BUSY and READY (0x0224) while there is room; READY clear for a moment after a commit.
    rig = Rig().streaming(1.0)
    rig.sim.write(encode_command(op.ReadPort))
    assert struct.unpack("<4H", rig.sim.read())[3] == 0x0224
