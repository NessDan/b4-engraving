"""The byte verifier: a second opinion between the compiler and the laser.

A job reaches the controller as list packets of 3,072 bytes. Before any of them may be
sent, the functions here decode every 12-byte record of every packet and check what is
really there against the field calibration, the controller settings, the plan and the
limits. Nothing about how the bytes were made is trusted.

Nothing here is shared with the compiler or the dialect module, on purpose. The conversions
below are private copies, written from the contract (docs/superpowers/specs/contracts/
lmc.md: "verify.py", "Coordinates" and the conversion table). If the compiler's copy and
this one ever disagree, the job is refused.

Every refusal is a ``PlanError`` of one sentence that names the rule and, where there is
one, the chunk and the command. Both are counted from 0, and a command's index runs through
all the packets of its chunk.

Where the contract leaves a choice open, the choice made here is the one that refuses more:

* The job must be in the dialect the settings name. Chunks and packets must be real tuples
  and packets real ``bytes``, so that nothing can change after the check.
* A list must end with listEndOfList, and listReadyMark may stand first and nowhere else.
* Every parameter word a command does not use must be 0 (``_USED_WORDS``).
* The oscillator, by dialect (the contract as amended on 2026-11-18, to
  switch it EZCAD2's way). In ezcad the host opens it just before a chunk runs and closes
  it after, so a chunk holds no listFiberOpenMO at all, whatever its argument, and its
  second command, right after listReadyMark, is the open-oscillator wait. In galvoplotter
  listFiberOpenMO carries 0 or 1, and every chunk opens the oscillator itself, exactly
  once, and closes it itself: once, because SafeLink's way of stopping such a chunk rests
  on it (after the chunk's one oscillator-on is behind it, nothing in the list can open
  the oscillator again). A mark chunk writes nothing to the output port but 0, or bit 0 in
  the galvoplotter dialect.
* A chunk keeps one power, one frequency and one mark speed, and its jump speed is the
  settings'. It sets its jump speed and jump delay before its first jump, not only before
  its first mark.
* Every mark chunk, and every commissioning jump list of one chunk, begins with the beam
  at the centre of the field and ends with a jump back to it. SafeLink brings the beam
  home before any such list whenever the list before it did not run to its own end, or
  ended anywhere else. So the length word of every jump and mark, the first of a list
  included, must be the distance between its two positions, to within 3 units, and every
  move's time is counted.
* A red-dot preview of two lists (since 2026-11-19; owner requirement that the red box
  never goes back to the centre while it traces, as EZCAD2's does not in the A12
  recording) is held to the same rule about lengths, from a start position the caller
  states and this module never guesses (``verify_preview_list``). The first list, the
  lead-in, begins at the centre and nowhere else, and ends with a jump wherever its route
  ends. The second, the loop list, begins where the caller says the beam is, and must
  end, with a jump, on that very position, so that it can be run again; ``verify_preview``
  gives it the lead-in's end. Every length word is worked out again from that start, so a
  loop list checked from a position it does not begin at is refused: by its first length
  word, or because it does not end where it was said to begin. That the beam really is
  there (the list before ran to its own end) is SafeLink's to know, not this module's.
* A chunk jumps before it marks: no mark starts from a position its own chunk has not
  jumped or marked to.
* A line of the plan whose two ends land on one wire position is not marked: a mark of no
  length would hold the gate open on one spot. The compiler leaves it out the same way.
* A mark speed under ``MIN_MARK_SPEED_MM_S`` is refused, and so are settings that let a
  chunk run longer than ``MAX_CHUNK_S``. Neither limit is in the contract or in
  ``MarkLimits``; both are constants here until they are.
* So are a speed tick outside 1.0 to 1.5 ms and an open-oscillator delay under 4 ms
  (``_SPEED_TICK_BAND_MS``, ``_MIN_OPEN_MO_DELAY_MS``; lmc D7 and D4, the designer's
  ruling 4 of 2026-11-16). Every time worked out here rests on the tick.
* A preview that is checked together with its plan (as ``SafeLink.prepare`` checks it)
  must be the two lists, and each must trace that plan's own outline in whole loops.
* The plan must mark something and must not ask for a pulse width.

Times are the contract's estimate: for a jump, distance over jump speed plus the jump
delay; for a mark, distance over mark speed plus the laser-on and laser-off delays; plus
every listDelayTime. Speeds are converted, and times worked out, at the tick measured on
the controller (``settings.speed_tick_ms``) in both dialects. Speed words are cut to a
whole count, not rounded, as both references cut them.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from itertools import chain
from types import MappingProxyType
from typing import NoReturn, Protocol

from laserstation.errors import PlanError
from laserstation.lmc import opcodes as op
from laserstation.lmc.packets import LIST_BYTES, LIST_COMMANDS, Params, iter_packet, signed_delay
from laserstation.model import (
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    MarkLimits,
    Point,
)

CHUNK_TIME_MARGIN = 1.25
"""A chunk may be estimated at up to this many times ``settings.max_chunk_s``. The margin
is the contract's: it allows for the compiler and the verifier estimating a little apart."""

MIN_MARK_SPEED_MM_S = 10.0
"""A plan that marks slower than this is refused: a beam that hardly moves is a fire
(research report 10, hazard H18, "Speed floor"). The contract and ``MarkLimits`` carry no
such floor, so it is a constant here, low enough for any real material profile."""

MAX_CHUNK_S = 2.0
"""``settings.max_chunk_s`` above this is refused. Rule S9 promises that emission ends
about a second after the host stops; that must not rest on a setting alone."""

_SPEED_TICK_BAND_MS = (1.0, 1.5)
"""The speed ticks accepted until the tick is measured on the controller, both ends
included (lmc D7). Every time worked out here scales with how far the real tick is from the
setting. The verifier's own copy; the dialect module has the same band."""

_MIN_OPEN_MO_DELAY_MS = 4.0
"""The shortest open-oscillator wait accepted (lmc D4). The verifier's own copy."""

_MAX_WORD = 0xFFFF
_NO_VALUES: Params = (0, 0, 0, 0, 0)
_CENTRE = (0x8000, 0x8000)
"""The centre of the field, where the beam is when a mark chunk, a jump list of one chunk
or a preview's lead-in begins, and where every mark chunk and jump list must leave it."""

PREVIEW_LISTS = 2
"""The lists of a plan's preview: the lead-in and the loop list."""

STREAM_CHUNKS = 4
"""A preview job that can be streamed holds two more chunks after the two lists: the stream
lead-in (index 2) and the continuation (index 3). Added 2026-11-20."""

MIN_STREAM_PACKET_S = 0.6
MAX_STREAM_PACKET_S = 23.0
"""Each of the two packets of a streamed preview must be estimated to last from the first
to the second of these (2026-11-20). Under the first, the one to two packets SafeLink
keeps waiting behind the one being traced would not outlast a pause of the host that its
stall guard (at most 0.5 s) does not yet count as a stall. Over the second, a host that
stops would leave the red dot tracing for more than about a minute: the board holds up to
three packets. The verifier's own numbers; the compiler stays inside them (0.7 and 20 s)."""

MIN_PREVIEW_LIST_S = 0.05
"""Each list of a two-list preview must be estimated to last at least this long (added
2026-11-19, after review). SafeLink knows where the beam rests only from having seen the
board run a list, so a list must last long enough to be seen: a list of a few milliseconds
could end before the link looks, which is a fault, in the middle of a red box. (On this B4
every ``ExecuteList`` reply already showed BUSY, even for a list of 0.4 ms, so this is
defence in depth.) The verifier's own copy; the compiler refuses a little earlier, with a
constant of its own. A jump list of one chunk has no floor: the link's own harmless list
is such a short list, and the doctor's are long by construction."""

_LENGTH_TOLERANCE = 3
"""How far, in galvo units, the length word of a jump or mark may be from the true distance
between its two positions. Rounding the positions and the length accounts for under 3."""

_SECONDS_PER_DELAY_COUNT = 1e-5
"""listDelayTime counts 10 microseconds. The jump delay is taken to count the same: that is
the unit research report 03 found to fit EZCAD2's own job time best. It is not settled."""

_SECONDS_PER_MICROSECOND = 1e-6

_Words = tuple[int, int]
"""The two position words of a jump or mark."""

_Window = tuple[int, int, int, int]
"""The lowest first word, lowest second word, highest first word and highest second word."""

_Where = tuple[int, int, int]
"""Where a command stands: its chunk, its index in that chunk, and its opcode."""


class ChunkLike(Protocol):
    """What the verifier reads of a compiled chunk."""

    @property
    def packets(self) -> tuple[bytes, ...]: ...


class CompiledJobLike(Protocol):
    """What the verifier reads of a compiled job. The compiler's ``CompiledJob`` fits."""

    @property
    def kind(self) -> str: ...

    @property
    def dialect(self) -> str: ...

    @property
    def chunks(self) -> tuple[ChunkLike, ...]: ...

    @property
    def digest(self) -> str: ...

    @property
    def plan_digest(self) -> str: ...


@dataclass(frozen=True)
class VerifyReport:
    """What a job that passed holds, counted from its bytes."""

    chunks: int
    commands: int
    """Commands in all chunks. Padding is not counted."""
    marks: int
    jumps: int
    bounds_words: tuple[int, int, int, int]
    """Of every position the job goes to: the lowest first word, the lowest second word,
    the highest first word and the highest second word."""
    est_seconds: float
    longest_chunk_seconds: float
    lead_in_seconds: float = 0.0
    """Of a mark job: the estimated time from the start of its first chunk to that chunk's
    first mark. SafeLink uses it to hold first light to half a second after the permit."""
    oscillator_on_by_seconds: float = 0.0
    """Of a mark job: the longest estimated time, over all its chunks, from a chunk's start
    to its own oscillator-on. 0 when every chunk opens the oscillator before anything in it
    takes time, and always 0 in ezcad, whose host opens it before the chunk starts.
    SafeLink refuses a job for which it is anything else (lmc D1): a stop relies on a
    running chunk having its one oscillator-on behind it."""
    list_starts: tuple[tuple[int, int], ...] = ()
    """Of a preview job: for each list checked, in order, the position its jumps were
    measured from. The first list's is the centre of the field."""
    list_ends: tuple[tuple[int, int], ...] = ()
    """Of a preview job: for each list checked, in order, the position its last jump goes
    to, which is where the beam rests once the list has run to its own end. SafeLink sends
    a list only when it believes the beam is at that list's start."""
    stream_seconds: tuple[float, float] | None = None
    """Of a preview job with the two packets of a stream (and of either checked alone): the
    verifier's time of the stream lead-in and of one continuation, which is what SafeLink
    paces its feeding by. None for a job that cannot be streamed. These two packets are
    not counted in ``est_seconds`` and ``longest_chunk_seconds``, which stay the two
    lists'."""
    first_loop_seconds: float = 0.0
    """Of a stream lead-in: the time from its start until the red dot has been once round
    the outline, that is the jump from the centre and the jumps of one loop, counted and
    not seen by position (``_jumps_to_a_loop``). From then on the outline has been traced
    once (``PumpResult.loops``)."""


# ------------------------------------------------------------------------------ the tables


@dataclass(frozen=True)
class _Dialect:
    """Where the two dialects differ, as far as the verifier needs to know."""

    polygon_delay_is_signed: bool
    """True: listPolygonDelay carries raw microseconds and a sign word. False: it carries
    tens of microseconds."""
    mark_port_words: frozenset[int]
    """What listWritePort may carry inside a mark chunk."""
    host_opens_oscillator: bool
    """True (ezcad, since 2026-11-18): the host opens the oscillator just before a chunk
    runs and closes it after; the chunk holds no listFiberOpenMO, and its second command is
    the open-oscillator wait. False (galvoplotter): the chunk opens it itself, once, and
    closes it itself."""


_DIALECTS: Mapping[str, _Dialect] = MappingProxyType(
    {
        "ezcad": _Dialect(
            polygon_delay_is_signed=False,
            mark_port_words=frozenset({0}),
            host_opens_oscillator=True,
        ),
        "galvoplotter": _Dialect(
            polygon_delay_is_signed=True,
            mark_port_words=frozenset({0, 0x0001}),
            host_opens_oscillator=False,
        ),
    }
)

_USED_WORDS: Mapping[int, tuple[int, ...]] = MappingProxyType(
    {
        op.listReadyMark: (),
        op.listJumpTo: (0, 1, 3),  # first position, second position, length
        op.listMarkTo: (0, 1, 3),
        op.listDelayTime: (0,),
        op.listJumpSpeed: (0,),
        op.listMarkSpeed: (0,),
        op.listLaserOnDelay: (0, 1),  # magnitude, sign
        op.listLaserOffDelay: (0,),
        op.listPolygonDelay: (0, 1),  # magnitude, sign (the sign only in galvoplotter)
        op.listJumpDelay: (0,),
        op.listWritePort: (0,),
        op.listMarkCurrent: (0,),
        op.listQSwitchPeriod: (0,),
        op.listFiberOpenMO: (0,),
    }
)
"""For every command a list may hold: which of its five parameter words (0 to 4) carry
something. Every other word must be 0, because nobody knows what the board does with one
that is not. The third word of a jump or mark is the angle, which the contract fixes at 0."""

_LASER_OPCODES = (op.listMarkCurrent, op.listQSwitchPeriod, op.listMarkSpeed)
"""The three settings a pass of the plan decides, in the order their words are kept."""

_LASER_NAMES: Mapping[int, str] = MappingProxyType(
    {
        op.listMarkCurrent: "power",
        op.listQSwitchPeriod: "Q-switch period",
        op.listMarkSpeed: "mark speed",
    }
)

_DELAY_OPCODES = (
    op.listLaserOnDelay,
    op.listLaserOffDelay,
    op.listPolygonDelay,
    op.listJumpDelay,
)

_PREVIEW_SETTINGS = frozenset({op.listJumpSpeed, op.listMarkSpeed, *_DELAY_OPCODES})
"""Speeds and delays. A preview may set them to anything: none of them can emit."""

_JUMP_NEEDS = (op.listJumpSpeed, op.listJumpDelay)
"""What a mark chunk must have set, itself, before it may jump."""

_MARK_NEEDS = (*_LASER_OPCODES, op.listJumpSpeed, *_DELAY_OPCODES)
"""What a mark chunk must have set, itself, before it may mark: a chunk never relies on
what an earlier one left behind."""


# -------------------------------------------------------------------------------- refusing


def _refuse(sentence: str) -> NoReturn:
    raise PlanError(sentence)


def _refuse_at(where: _Where, what: str) -> NoReturn:
    chunk, index, opcode = where
    raise PlanError(f"Chunk {chunk}, command {index} ({op.opcode_name(opcode)}) {what}.")


def _bad_setting(settings: ControllerSettings, name: str) -> NoReturn:
    _refuse(f"The controller settings are not usable: {name} is {getattr(settings, name)!r}.")


def _is_finite(value: object) -> bool:
    """True for a real number (never a bool) that is not infinite and not NaN."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _is_positive(value: object) -> bool:
    """True for a finite real number above 0."""
    return _is_finite(value) and value > 0


def _is_word(value: object) -> bool:
    """True for a plain int (never a bool) from 0 to 0xFFFF."""
    return type(value) is int and 0 <= value <= _MAX_WORD


# ----------------------------------------- the contract's conversions, restated privately


def _galvo(point: Point, field: FieldCalibration) -> _Words:
    """The contract's map from a FIELD point in millimetres to the two position words.

    Written in the contract's own order of operations, and with no checks: the callers
    make them.
    """
    x, y = point
    u = 65536 / field.field_size_mm
    gx = x * u * field.scale_x
    gy = y * u * field.scale_y
    if field.flip_x:
        gx = -gx
    if field.flip_y:
        gy = -gy
    first = round(0x8000 + (gy if field.swap_xy else gx))
    second = round(0x8000 + (gx if field.swap_xy else gy))
    return first, second


def _speed_word(mm_s: float, field: FieldCalibration, tick_ms: float) -> int:
    """The speed conversion: galvo units per speed tick, cut to a whole count, at least 1.

    Cut, where the contract's table says round: galvoplotter cuts (``int()``), and cutting
    gives every speed count in EZCAD2's recorded traffic exactly, where rounding misses two
    of six by one."""
    units_per_mm = 65536 / field.field_size_mm
    count = math.floor(mm_s * units_per_mm * tick_ms / 1000)
    return min(max(count, 1), _MAX_WORD)


def _power_word(pct: float) -> int:
    """The contract's power conversion, into listMarkCurrent: 4095 is 100 %."""
    return round(pct * 4095 / 100)


def _period_word(khz: float) -> int:
    """The contract's frequency conversion, into listQSwitchPeriod: counts of 50 ns."""
    return round(20000 / khz)


def _tick_ms(settings: ControllerSettings) -> float:
    """Milliseconds per speed count: the tick measured on the controller. Speed words are
    made with it and times are worked out with it, in both dialects, so a plan's speed is
    the speed the board runs at. (galvoplotter itself assumes 1 ms; on a board that counts
    1.28 ms its speed words would mark 28 % slower than the plan says.)"""
    if not _is_positive(settings.speed_tick_ms):
        _bad_setting(settings, "speed_tick_ms")
    low, high = _SPEED_TICK_BAND_MS
    if not low <= settings.speed_tick_ms <= high:
        _refuse(
            f"The controller settings are not usable: the speed tick of "
            f"{settings.speed_tick_ms!r} ms is outside {low} to {high} ms, the band accepted "
            "until the tick has been measured on the controller."
        )
    return settings.speed_tick_ms


def _light_word(settings: ControllerSettings) -> int:
    """The output port word with only the red pointer's bit set. Bit 0 is never the
    pointer: galvoplotter raises it to mark, and nobody knows what it drives on a B4."""
    bit = settings.red_light_bit
    if type(bit) is not int or not 1 <= bit <= 15:
        _bad_setting(settings, "red_light_bit")
    return 1 << bit


def _window_words(field: FieldCalibration) -> _Window:
    """The field window as the range each position word may take.

    The window's two opposite corners are mapped exactly as a point is. The map never
    turns back along an axis, so no point inside the window lands outside these words, and
    a word one beyond them is a point outside the window.
    """
    window = field.window_mm
    usable = (
        _is_positive(field.field_size_mm)
        and _is_positive(field.scale_x)
        and _is_positive(field.scale_y)
        and len(window) == 4
        and all(_is_finite(edge) for edge in window)
        and window[0] <= window[2]
        and window[1] <= window[3]
    )
    if not usable:
        _refuse(
            "The field calibration is not usable: the field size and the scales must be above "
            "0, and the window four finite numbers with each minimum before its maximum."
        )
    one = _galvo((window[0], window[1]), field)
    other = _galvo((window[2], window[3]), field)
    return (
        min(one[0], other[0]),
        min(one[1], other[1]),
        max(one[0], other[0]),
        max(one[1], other[1]),
    )


def _signed_words(settings: ControllerSettings, name: str) -> tuple[int, int]:
    """A delay setting as its magnitude and its sign word, 0x8000 if negative."""
    try:
        return signed_delay(getattr(settings, name))
    except ValueError:
        _bad_setting(settings, name)


def _settings_words(
    settings: ControllerSettings, field: FieldCalibration, dialect: _Dialect, tick_ms: float
) -> Mapping[int, Params]:
    """The exact words the settings give listJumpSpeed and the four delay commands."""
    if not _is_positive(settings.jump_speed_mm_s):
        _bad_setting(settings, "jump_speed_mm_s")
    if not _is_word(settings.laser_off_delay_us):
        _bad_setting(settings, "laser_off_delay_us")
    if not _is_word(settings.jump_delay):
        _bad_setting(settings, "jump_delay")
    on = _signed_words(settings, "laser_on_delay_us")
    if dialect.polygon_delay_is_signed:
        polygon = _signed_words(settings, "polygon_delay_us")
    else:
        if not _is_word(settings.polygon_delay_us):
            _bad_setting(settings, "polygon_delay_us")
        polygon = (round(settings.polygon_delay_us / 10), 0)
    jump_speed = _speed_word(settings.jump_speed_mm_s, field, tick_ms)
    return {
        op.listJumpSpeed: (jump_speed, 0, 0, 0, 0),
        op.listLaserOnDelay: (on[0], on[1], 0, 0, 0),
        op.listLaserOffDelay: (settings.laser_off_delay_us, 0, 0, 0, 0),
        op.listPolygonDelay: (polygon[0], polygon[1], 0, 0, 0),
        op.listJumpDelay: (settings.jump_delay, 0, 0, 0, 0),
    }


def _pass_words(
    plan: CompiledPlan,
    field: FieldCalibration,
    settings: ControllerSettings,
    limits: MarkLimits,
) -> tuple[tuple[int, int, int], ...]:
    """For each pass of the plan: its power, Q-switch period and mark speed on the wire.

    Each pass is first held to the limits: power above 0 and at most
    ``limits.max_power_pct``, frequency inside the settings' band, a speed of at least
    ``MIN_MARK_SPEED_MM_S``, and no pulse width, which this station has no command for.
    """
    tick_ms = _tick_ms(settings)
    low, high = settings.min_frequency_khz, settings.max_frequency_khz
    if not (_is_positive(low) and _is_positive(high) and low <= high):
        _refuse(f"The controller settings are not usable: the band is {low!r} to {high!r} kHz.")
    words = []
    for index, plan_pass in enumerate(plan.passes):
        laser = plan_pass.params
        asks = f"Pass {index} of the plan asks for"
        if not (_is_positive(laser.power_pct) and laser.power_pct <= limits.max_power_pct):
            _refuse(
                f"{asks} {laser.power_pct!r} % power; it must be above 0 and at most "
                f"{limits.max_power_pct!r} %."
            )
        if not (_is_positive(laser.frequency_khz) and low <= laser.frequency_khz <= high):
            _refuse(
                f"{asks} {laser.frequency_khz!r} kHz, outside the band of {low!r} to {high!r} kHz."
            )
        if not (_is_positive(laser.speed_mm_s) and laser.speed_mm_s >= MIN_MARK_SPEED_MM_S):
            _refuse(
                f"{asks} a mark speed of {laser.speed_mm_s!r} mm/s; it must be at least "
                f"{MIN_MARK_SPEED_MM_S!r} mm/s, so that the beam never stands nearly still."
            )
        if laser.pulse_width_ns is not None:
            _refuse(f"{asks} a pulse width, which this station never sets.")
        words.append(
            (
                _power_word(laser.power_pct),
                _period_word(laser.frequency_khz),
                _speed_word(laser.speed_mm_s, field, tick_ms),
            )
        )
    return tuple(words)


def _plan_lines(
    plan: CompiledPlan, field: FieldCalibration
) -> Iterator[tuple[_Words, _Words, int]]:
    """Every line the plan marks, in the plan's order: the wire position it starts at, the
    one it ends at, and the index of its pass.

    A path marks one line from each of its points to the next. Its points are mapped one by
    one, as they are needed. A point outside the field window, or one that no position word
    can hold, is refused: nothing is clamped. A line whose two ends land on one wire
    position is left out: it has no length, and marking it would hold the gate open on one
    spot.
    """
    min_x, min_y, max_x, max_y = field.window_mm
    for pass_index, plan_pass in enumerate(plan.passes):
        for path_index, path in enumerate(plan_pass.paths):
            previous = None
            for point_index, point in enumerate(path.points):
                x, y = point
                if not (min_x <= x <= max_x and min_y <= y <= max_y):
                    _refuse_point(pass_index, path_index, point_index, "the field window")
                words = _galvo(point, field)
                if not (0 <= words[0] <= _MAX_WORD and 0 <= words[1] <= _MAX_WORD):
                    _refuse_point(pass_index, path_index, point_index, "the controller's range")
                if previous is not None and words != previous:
                    yield previous, words, pass_index
                previous = words


def _refuse_point(pass_index: int, path_index: int, point_index: int, outside: str) -> NoReturn:
    raise PlanError(
        f"Point {point_index} of path {path_index} of pass {pass_index} of the plan is outside "
        f"{outside}."
    )


def _outline_words(plan: CompiledPlan, field: FieldCalibration) -> list[_Words]:
    """The plan's preview outline as the wire positions the red dot must visit.

    The contract's red-pointer trim, restated: each point is scaled by ``field.red_scale``
    and shifted by ``field.red_offset_mm``, then mapped as any point is. A trimmed point
    outside the field window, or one no position word can hold, is refused.
    """
    trim = (*field.red_scale, *field.red_offset_mm)
    if len(trim) != 4 or not all(_is_finite(value) for value in trim):
        _refuse("The field calibration is not usable: the red pointer's trim is not four numbers.")
    scale_x, scale_y, offset_x, offset_y = trim
    if not (scale_x > 0 and scale_y > 0):
        _refuse("The field calibration is not usable: the red pointer's scale is not above 0.")
    if not plan.preview:
        _refuse("The plan has no outline for the red dot to trace.")
    min_x, min_y, max_x, max_y = field.window_mm
    outline = []
    for index, (x, y) in enumerate(plan.preview):
        point = (x * scale_x + offset_x, y * scale_y + offset_y)
        inside = min_x <= point[0] <= max_x and min_y <= point[1] <= max_y
        words = _galvo(point, field) if inside else (-1, -1)
        if not (0 <= words[0] <= _MAX_WORD and 0 <= words[1] <= _MAX_WORD):
            _refuse(
                f"Point {index} of the plan's outline, trimmed for the red pointer, is outside "
                "the field window."
            )
        outline.append(words)
    return outline


_MAX_OUTLINE_LOOP_JUMPS = 240
"""The most jumps a single box-plus-contours preview loop may hold."""


def _preview_route_loop(
    plan: CompiledPlan | None,
    field: FieldCalibration,
    settings: ControllerSettings,
    outline: list[_Words] | None,
) -> list[_Words] | None:
    """The expected single-loop sequence of jump targets starting from ``outline[0]`` and
    ending back on ``outline[0]`` (either box-only, or box plus simplified design contours
    when ``settings.preview_outline`` is true and ``plan.preview_contours`` fits)."""
    if outline is None:
        return None
    box_loop = [*outline[1:], outline[0]]
    if plan is None or not settings.preview_outline or not plan.preview_contours:
        return box_loop
    scale_x, scale_y = field.red_scale
    offset_x, offset_y = field.red_offset_mm
    min_x, min_y, max_x, max_y = field.window_mm
    contour_words: list[_Words] = []
    for ring_index, ring in enumerate(plan.preview_contours):
        if not ring:
            continue
        ring_words: list[_Words] = []
        for point_index, (x, y) in enumerate(ring):
            point = (x * scale_x + offset_x, y * scale_y + offset_y)
            inside = min_x <= point[0] <= max_x and min_y <= point[1] <= max_y
            words = _galvo(point, field) if inside else (-1, -1)
            if not (0 <= words[0] <= _MAX_WORD and 0 <= words[1] <= _MAX_WORD):
                _refuse(
                    f"Point {point_index} of preview contour {ring_index}, trimmed for the red "
                    "pointer, is outside the field window."
                )
            ring_words.append(words)
        contour_words.extend([*ring_words, ring_words[0]])
    if not contour_words:
        return box_loop
    full_loop = [*box_loop, *contour_words, outline[0]]
    return full_loop if len(full_loop) <= _MAX_OUTLINE_LOOP_JUMPS else box_loop


def _check_route(
    visited: list[_Words],
    outline: list[_Words],
    *,
    lead_in: bool,
    route_loop: list[_Words] | None = None,
) -> None:
    """Refuse a preview list whose jumps are not the plan's outline (or box + contours).

    The lead-in: from the centre to the outline's first point, then whole loops through its
    other points and back to the first, at least one, and nothing after. The loop list: the
    same whole loops, at least one, without the first jump, and nothing after. Neither goes
    to the centre, unless the outline itself does."""
    loop = route_loop if route_loop is not None else [*outline[1:], outline[0]]
    reach = [outline[0]] if lead_in else []
    loops = (len(visited) - len(reach)) // len(loop)
    expected = [*reach, *loop * loops]
    if loops < 1 or visited != expected:
        if lead_in:
            _refuse(
                "The preview's first list does not trace this plan's outline: its jumps must "
                "go to the outline's first point and round the outline in whole loops, ending "
                "on that first point."
            )
        _refuse(
            "The preview's loop list does not trace this plan's outline: its jumps must go "
            "round the outline in whole loops, ending on the outline's first point."
        )


# --------------------------------------------------------------------- reading the bytes


def _open_job(
    job: CompiledJobLike, kind: str, settings: ControllerSettings, max_chunks: int, max_packets: int
) -> tuple[_Dialect, tuple[tuple[bytes, ...], ...]]:
    """Check everything about a job that needs no decoding: what it says it is, its shape,
    its size and its digest.

    The digest is the lower-case hex SHA-256 over the kind, then the dialect, then every
    packet of every chunk in order, with nothing in between.

    Returns the job's dialect and its packets, chunk by chunk. The packets returned are the
    very objects the digest was computed over, so what is decoded next is what was hashed.
    Tuples, ``bytes`` and ``str`` are demanded by exact type: anything else could change
    after the check, or answer a comparison as it likes.
    """
    if type(job.kind) is not str or job.kind != kind:
        _refuse(f"This is not a {kind} job: its kind is {job.kind!r}.")
    if type(job.dialect) is not str or job.dialect not in _DIALECTS:
        _refuse(f"The job's dialect, {job.dialect!r}, is not one the verifier knows.")
    if job.dialect != settings.dialect:
        _refuse(
            f"The job is in the {job.dialect} dialect, but the station's settings name the "
            f"dialect {settings.dialect!r}."
        )
    chunks = job.chunks
    if type(chunks) is not tuple:
        _refuse(f"The {kind} job does not hold its chunks in a tuple.")
    if not 1 <= len(chunks) <= max_chunks:
        _refuse(
            f"The {kind} job has {len(chunks)} chunks; it must have at least 1 and at most "
            f"{max_chunks}."
        )
    sha = hashlib.sha256()
    sha.update(kind.encode())
    sha.update(job.dialect.encode())
    packets_by_chunk = []
    for chunk_index, chunk in enumerate(chunks):
        chunk_packets = chunk.packets
        if type(chunk_packets) is not tuple:
            _refuse(f"Chunk {chunk_index} does not hold its packets in a tuple.")
        if not 1 <= len(chunk_packets) <= max_packets:
            _refuse(
                f"Chunk {chunk_index} of the {kind} job has {len(chunk_packets)} packets; it "
                f"must have at least 1 and at most {max_packets}."
            )
        for packet_index, packet in enumerate(chunk_packets):
            if type(packet) is not bytes or len(packet) != LIST_BYTES:
                _refuse(f"Chunk {chunk_index}, packet {packet_index} is not exactly 3072 bytes.")
            sha.update(packet)
        packets_by_chunk.append(chunk_packets)
    if type(job.digest) is not str or job.digest != sha.hexdigest():
        _refuse(f"The {kind} job's digest does not match its bytes.")
    return _DIALECTS[job.dialect], tuple(packets_by_chunk)


def _commands(chunk: int, chunk_packets: tuple[bytes, ...]) -> list[tuple[int, Params]]:
    """Decode one chunk and return its commands, without the padding.

    The list must end: its last packet closes with at least one listEndOfList. Padding may
    stand only there, behind the last command, and it is plain: all five words 0.
    """
    records = [record for packet in chunk_packets for record in iter_packet(packet)]
    opcodes = [opcode for opcode, _ in records]
    if op.listEndOfList not in opcodes:
        _refuse(
            f"Chunk {chunk} does not end with listEndOfList, so the controller would run "
            "past the end of the list."
        )
    end = opcodes.index(op.listEndOfList)
    if end < len(records) - LIST_COMMANDS:
        _refuse_at((chunk, end, op.listEndOfList), "ends the list before the chunk's last packet")
    for index in range(end, len(records)):
        opcode, params = records[index]
        if opcode != op.listEndOfList:
            _refuse_at((chunk, index, opcode), f"comes after the end of the list at command {end}")
        if params != _NO_VALUES:
            _refuse_at((chunk, index, opcode), "is padding that carries a value")
    return records[:end]


def _check_command(here: _Where, params: Params, kind: str) -> None:
    """The checks every command of every list gets, whatever the command is."""
    _, index, opcode = here
    what = op.classify(opcode, params)
    allowed = what.list_mark if kind == "mark" else what.list_preview
    if not allowed:
        if not what.known:
            _refuse_at(here, "is a command this station does not know")
        if what.never:
            _refuse_at(here, "is a command this station never sends")
        _refuse_at(here, f"is not allowed in a {kind} list")
    if index == 0 and opcode != op.listReadyMark:
        _refuse_at(here, "is the first command, which must be listReadyMark")
    if index != 0 and opcode == op.listReadyMark:
        _refuse_at(here, "may only be the first command of a list")
    used = _USED_WORDS.get(opcode)
    if used is None:
        _refuse_at(here, "is a command the verifier has no rule for")
    for word_index, word in enumerate(params):
        if word != 0 and word_index not in used:
            _refuse_at(here, f"carries {word} in parameter {word_index + 1}, which must be 0")
    if opcode in (op.listJumpSpeed, op.listMarkSpeed) and params[0] == 0:
        _refuse_at(here, "sets a speed of 0")


# ----------------------------------------------------------------- following the beam


@dataclass
class _Tally:
    """A running account of one job: where the beam is and what has been counted."""

    position: _Words = _CENTRE
    """Where the beam is: the centre when a mark chunk begins (for a preview list, the
    start its caller stated), then where the last jump or mark ended."""
    last_move: int | None = None
    """The opcode of the list's last jump or mark so far. None before its first."""
    commands: int = 0
    marks: int = 0
    jumps: int = 0
    low_first: int = _MAX_WORD
    low_second: int = _MAX_WORD
    high_first: int = 0
    high_second: int = 0
    seconds: float = 0.0
    longest_chunk_seconds: float = 0.0
    lead_in_seconds: float | None = None
    """Of a mark job: the time from the start of its first chunk to that chunk's first
    mark. None until it is known."""
    oscillator_on_by_seconds: float = 0.0
    """The longest time, over the chunks so far, from a chunk's start to its oscillator-on."""
    list_starts: list[_Words] = dataclass_field(default_factory=list)
    list_ends: list[_Words] = dataclass_field(default_factory=list)
    stream_seconds: tuple[float, float] | None = None
    first_loop_seconds: float = 0.0
    """Of a preview: where each list checked began and where its last jump went."""

    def begin_list(self, start: _Words = _CENTRE) -> None:
        """A new list begins with the beam at ``start``: the centre for every mark chunk,
        where the list before left it."""
        self.position = start
        self.last_move = None

    def ended_at_the_centre(self) -> bool:
        """Whether the list's last move was a jump to the centre of the field."""
        return self.last_move == op.listJumpTo and self.position == _CENTRE

    def report(self, chunks: int) -> VerifyReport:
        return VerifyReport(
            chunks=chunks,
            commands=self.commands,
            marks=self.marks,
            jumps=self.jumps,
            bounds_words=(self.low_first, self.low_second, self.high_first, self.high_second),
            est_seconds=self.seconds,
            longest_chunk_seconds=self.longest_chunk_seconds,
            lead_in_seconds=self.lead_in_seconds or 0.0,
            oscillator_on_by_seconds=self.oscillator_on_by_seconds,
            list_starts=tuple(self.list_starts),
            list_ends=tuple(self.list_ends),
            stream_seconds=self.stream_seconds,
            first_loop_seconds=self.first_loop_seconds,
        )


def _check_inside(here: _Where, params: Params, window: _Window) -> None:
    """Refuse a jump or mark that goes to a position outside the field window."""
    first, second = params[0], params[1]
    if not (window[0] <= first <= window[2] and window[1] <= second <= window[3]):
        _refuse_at(here, f"goes to ({first}, {second}), which is outside the field window")


def _travel(here: _Where, params: Params, tally: _Tally) -> float:
    """Move the beam to where one jump or mark goes. Returns the distance, in galvo units,
    that its time is worked out from.

    The command's own length word must agree with the true distance from the position
    before, to within ``_LENGTH_TOLERANCE``. That holds for every move, a list's first
    included: the tally holds where the list begins (the centre, or for a preview list the
    start its caller stated). The distance returned is the longer of the word and the true
    distance, so the time is never guessed too short.
    """
    opcode = here[2]
    first, second, length = params[0], params[1], params[3]
    true_length = math.hypot(first - tally.position[0], second - tally.position[1])
    if abs(length - min(true_length, _MAX_WORD)) > _LENGTH_TOLERANCE:
        _refuse_at(
            here,
            f"gives its length as {length}, but it is {true_length:.0f} units from the "
            "position before it",
        )
    tally.position = (first, second)
    tally.last_move = opcode
    tally.low_first = min(tally.low_first, first)
    tally.low_second = min(tally.low_second, second)
    tally.high_first = max(tally.high_first, first)
    tally.high_second = max(tally.high_second, second)
    return max(float(length), true_length)


def _jump_seconds(distance: float, set_here: Mapping[int, int], tick_ms: float) -> float:
    """The contract's estimate for one jump: distance over jump speed, plus the jump delay.

    A jump delay the list has not set counts as 0. Only a preview can get here without one.
    """
    travel = distance * tick_ms / set_here[op.listJumpSpeed] / 1000
    return travel + set_here.get(op.listJumpDelay, 0) * _SECONDS_PER_DELAY_COUNT


def _mark_seconds(distance: float, set_here: Mapping[int, int], tick_ms: float) -> float:
    """The contract's estimate for one mark: distance over mark speed, plus the laser-on
    delay (by its magnitude) and the laser-off delay, both in microseconds."""
    travel = distance * tick_ms / set_here[op.listMarkSpeed] / 1000
    delays = set_here[op.listLaserOnDelay] + set_here[op.listLaserOffDelay]
    return travel + delays * _SECONDS_PER_MICROSECOND


# ---------------------------------------------------------------------------------- preview


def _preview_plan_outline(
    job: CompiledJobLike, plan: CompiledPlan | None, field: FieldCalibration, lists: int
) -> list[_Words] | None:
    """The outline a preview must trace when it is checked with its plan; None without one.

    With a plan the job must be the two lists and carry the plan's digest."""
    if plan is None:
        return None
    if lists not in (PREVIEW_LISTS, STREAM_CHUNKS):
        _refuse(
            f"The preview of a plan must be two lists, the lead-in and the loop list (and, "
            f"after them, the two packets of a stream or none); this job has {lists}."
        )
    digests = (job.plan_digest, plan.digest)
    if type(digests[0]) is not str or type(digests[1]) is not str or digests[0] != digests[1]:
        _refuse(
            "The preview's plan digest is not this plan's digest: it was compiled from "
            "another plan."
        )
    return _outline_words(plan, field)


def _check_start(index: int, start: object, outline: list[_Words] | None) -> _Words:
    """Refuse a start position a preview list cannot have. Returns it as two words.

    A stated start is a tuple of two plain whole numbers that position words can hold. The
    first list begins at the centre of the field and nowhere else. With a plan, the loop
    list begins on the outline's first point and nowhere else."""
    if not (type(start) is tuple and len(start) == 2 and all(_is_word(word) for word in start)):
        _refuse(f"The start position {start!r} of a preview list is not two position words.")
    words: _Words = (start[0], start[1])
    if index == 0 and words != _CENTRE:
        _refuse(
            f"The first list of a preview begins at the centre of the field; it was to be "
            f"checked from {words}."
        )
    if index == _STREAM_LEAD_IN and words != _CENTRE:
        _refuse(
            f"The stream lead-in of a preview begins at the centre of the field; it was to be "
            f"checked from {words}."
        )
    if index == _CONTINUATION and outline is not None and words != outline[0]:
        _refuse(
            f"The preview's continuation begins on the outline's first point, {outline[0]}; "
            f"it was to be checked from {words}."
        )
    if index == 1 and outline is not None and words != outline[0]:
        _refuse(
            f"The preview's loop list begins on the outline's first point, {outline[0]}; it "
            f"was to be checked from {words}."
        )
    return words


_STREAM_LEAD_IN = 2
_CONTINUATION = 3
"""The chunks of the two packets of a stream, after the lead-in (0) and the loop list (1)."""


def _stream_records(index: int, chunk_packets: tuple[bytes, ...]) -> list[tuple[int, Params]]:
    """The 256 commands of one packet of a stream. It holds no listEndOfList at all: the
    list it belongs to is fed while it runs, and the filler would end it."""
    records = [record for packet in chunk_packets for record in iter_packet(packet)]
    if len(records) != LIST_COMMANDS:
        _refuse(f"Chunk {index} of the preview is not one packet of 256 commands.")
    for position, (opcode, _) in enumerate(records):
        if opcode == op.listEndOfList:
            _refuse_at(
                (index, position, opcode),
                "would end a list that is being fed: a packet of a stream holds 256 "
                "commands and no end marker or padding",
            )
    return records


def _check_stream_seconds(index: int, seconds: float) -> None:
    if not MIN_STREAM_PACKET_S <= seconds <= MAX_STREAM_PACKET_S:
        _refuse(
            f"Chunk {index} of the preview, a packet of a stream, would last about "
            f"{seconds:.2f} s; it must last from {MIN_STREAM_PACKET_S:g} to "
            f"{MAX_STREAM_PACKET_S:g} s."
        )


@dataclass(frozen=True)
class _LeadInFacts:
    """What a checked stream lead-in passes on: where it ends, and the one jump speed and
    jump delay its head set, which the continuation runs with."""

    end: _Words
    jump_speed: int
    jump_delay: int
    seconds: float
    first_loop_seconds: float


def _jumps_to_a_loop(visited: list[_Words], outline: list[_Words] | None) -> int:
    """How many jumps go once round the outline, counted and not seen by position
    (changed after review, 2026-11-20). An outline may come back to its first point
    before it is round, as a box of no width does when its second corner is its first:
    "back on the first point" then says "once round" after one jump. With the plan it is
    the outline's own number of points. Without one (the doctor's traces) it is the
    shortest run of jumps that the jumps after the first repeat from end to end."""
    if outline is not None:
        return len(outline)
    loops = visited[1:]
    for period in range(1, len(loops) + 1):
        if len(loops) % period == 0 and loops[period:] == loops[:-period]:
            return period
    return len(loops)


def _check_stream_lead_in(
    chunk_packets: tuple[bytes, ...], start: object, rules: _PreviewRules, tally: _Tally
) -> _LeadInFacts:
    """Chunk 2, the first packet of a streamed preview, checked from the centre.

    Exactly 256 commands with no end marker: listReadyMark, then a head of speeds and
    delays in which listJumpSpeed and listJumpDelay each stand exactly once, then jumps
    and nothing but jumps to the packet's last slot. No port write and no wait. The first
    jump is measured from the centre; the last ends on the first jump's target, so that
    the continuation, and the loop list, can begin there. With the plan: the first jump
    goes to the outline's first point and the rest are whole loops of the outline."""
    index = _STREAM_LEAD_IN
    begins = _check_start(index, start, rules.outline)
    records = _stream_records(index, chunk_packets)
    tally.begin_list(begins)
    visited: list[_Words] = []
    after: list[float] = []
    set_here: dict[int, int] = {}
    seconds = 0.0
    for position, (opcode, params) in enumerate(records):
        here = (index, position, opcode)
        _check_command(here, params, "preview")
        if opcode == op.listReadyMark:
            continue
        if opcode == op.listJumpTo:
            for needed in _JUMP_NEEDS:
                if needed not in set_here:
                    _refuse_at(here, f"jumps before this packet has set {op.opcode_name(needed)}")
            _check_inside(here, params, rules.window)
            distance = _travel(here, params, tally)
            seconds += _jump_seconds(distance, set_here, rules.tick_ms)
            tally.jumps += 1
            visited.append((params[0], params[1]))
            after.append(seconds)
        elif opcode in _PREVIEW_SETTINGS:
            if visited:
                _refuse_at(
                    here,
                    "sets a speed or a delay after the first jump; a stream lead-in sets "
                    "them once, in its head",
                )
            if opcode in _JUMP_NEEDS and opcode in set_here:
                _refuse_at(here, "sets it a second time; a stream lead-in sets it exactly once")
            set_here[opcode] = params[0]
        else:
            _refuse_at(here, "has no place in a stream lead-in: no port write and no wait")
    if len(visited) < 2 or tally.position != visited[0]:
        _refuse(
            "The preview's stream lead-in does not end on the point its first jump goes to "
            "after at least one loop, where the continuation begins."
        )
    if rules.outline is not None:
        loop = rules.route_loop or [*rules.outline[1:], rules.outline[0]]
        loops, rest = divmod(len(visited) - 1, len(loop))
        if rest or loops < 1 or visited != [rules.outline[0], *loop * loops]:
            _refuse(
                "The preview's stream lead-in does not trace this plan's outline: its jumps "
                "must go to the outline's first point and round the outline in whole loops."
            )
    _check_stream_seconds(index, seconds)
    tally.commands += len(records)
    tally.list_starts.append(begins)
    tally.list_ends.append(tally.position)
    return _LeadInFacts(
        end=tally.position,
        jump_speed=set_here[op.listJumpSpeed],
        jump_delay=set_here[op.listJumpDelay],
        seconds=seconds,
        first_loop_seconds=after[_jumps_to_a_loop(visited, rules.route_loop or rules.outline)],
    )


def _check_continuation(
    chunk_packets: tuple[bytes, ...],
    start: object,
    lead_in: _LeadInFacts,
    rules: _PreviewRules,
    tally: _Tally,
) -> float:
    """Chunk 3, the packet a streamed preview is fed with, checked from ``start``.

    Exactly 256 listJumpTo and no other command of any kind: no listReadyMark, no head, no
    end marker. Every unused word is 0, every jump lies inside the window, and every
    length word is true, the first from ``start``. It ends on ``start``, so that it can
    follow the stream lead-in and itself. With the plan: ``start`` is the outline's first
    point and the jumps are whole loops of the outline. Its time is worked out with the
    jump speed and jump delay of the stream lead-in of the same job: that, and the beam's
    position, is all it takes from the packet before it. Returns its time."""
    index = _CONTINUATION
    begins = _check_start(index, start, rules.outline)
    records = _stream_records(index, chunk_packets)
    tally.begin_list(begins)
    carried = {op.listJumpSpeed: lead_in.jump_speed, op.listJumpDelay: lead_in.jump_delay}
    visited: list[_Words] = []
    seconds = 0.0
    for position, (opcode, params) in enumerate(records):
        here = (index, position, opcode)
        if opcode != op.listJumpTo:
            _refuse_at(here, "is not a jump: a continuation holds 256 jumps and no other command")
        for word_index in (2, 4):
            if params[word_index] != 0:
                _refuse_at(
                    here,
                    f"carries {params[word_index]} in parameter {word_index + 1}, which must be 0",
                )
        _check_inside(here, params, rules.window)
        distance = _travel(here, params, tally)
        seconds += _jump_seconds(distance, carried, rules.tick_ms)
        tally.jumps += 1
        visited.append((params[0], params[1]))
    if tally.position != begins:
        _refuse(
            f"The preview's continuation begins at {begins} but ends at {tally.position}: it "
            "must end where it begins, so that the next one can follow it."
        )
    if rules.outline is not None:
        loop = rules.route_loop or [*rules.outline[1:], rules.outline[0]]
        loops, rest = divmod(len(visited), len(loop))
        if rest or visited != loop * loops:
            _refuse(
                "The preview's continuation does not trace this plan's outline: its 256 "
                "jumps must go round the outline in whole loops."
            )
    _check_stream_seconds(index, seconds)
    tally.commands += len(records)
    tally.list_starts.append(begins)
    tally.list_ends.append(tally.position)
    return seconds


def _check_chunk_count(lists: int) -> None:
    if lists not in (1, PREVIEW_LISTS, STREAM_CHUNKS):
        _refuse(f"The preview job has {lists} chunks; it must have 1, 2 or 4.")


@dataclass(frozen=True)
class _PreviewRules:
    """What every list of one preview job is held to, worked out once."""

    lists: int
    """How many lists the job holds: 1 (a jump list, centre to centre) or 2."""
    window: _Window
    tick_ms: float
    light: int
    """The output port word with only the red pointer's bit."""
    outline: list[_Words] | None
    """The plan's outline as wire positions, when the preview is checked with its plan."""
    route_loop: list[_Words] | None = None
    """The expected single-loop jump sequence (box alone or box + contours)."""


def _preview_rules(
    job: CompiledJobLike,
    field: FieldCalibration,
    settings: ControllerSettings,
    plan: CompiledPlan | None,
    lists: int,
) -> _PreviewRules:
    outline = _preview_plan_outline(job, plan, field, lists)
    return _PreviewRules(
        lists=lists,
        window=_window_words(field),
        tick_ms=_tick_ms(settings),
        light=_light_word(settings),
        outline=outline,
        route_loop=_preview_route_loop(plan, field, settings, outline),
    )


def _walk_preview_list(
    index: int,
    commands: list[tuple[int, Params]],
    start: _Words,
    rules: _PreviewRules,
    tally: _Tally,
) -> tuple[list[_Words], float]:
    """Check the commands of one preview list, with the beam at ``start`` when it begins.

    Returns the positions its jumps go to, in order, and its estimated time. The list sets
    its own jump speed before it jumps: it relies on nothing an earlier list left behind
    but the beam's position."""
    tally.begin_list(start)
    visited: list[_Words] = []
    seconds = 0.0
    set_here: dict[int, int] = {}  # what the list has set so far: opcode -> first word
    for position, (opcode, params) in enumerate(commands):
        here = (index, position, opcode)
        _check_command(here, params, "preview")
        if opcode == op.listReadyMark:
            continue
        if opcode == op.listWritePort:
            if params[0] not in (0, rules.light):
                _refuse_at(
                    here,
                    f"writes 0x{params[0]:04X} to the output port, where a preview may only "
                    f"write 0 or the light bit, 0x{rules.light:04X}",
                )
        elif opcode == op.listDelayTime:
            seconds += params[0] * _SECONDS_PER_DELAY_COUNT
        elif opcode == op.listJumpTo:
            if op.listJumpSpeed not in set_here:
                _refuse_at(here, "jumps before this chunk has set listJumpSpeed")
            _check_inside(here, params, rules.window)
            distance = _travel(here, params, tally)
            seconds += _jump_seconds(distance, set_here, rules.tick_ms)
            tally.jumps += 1
            visited.append((params[0], params[1]))
        elif opcode in _PREVIEW_SETTINGS:
            set_here[opcode] = params[0]
        else:
            _refuse_at(here, "is a command the verifier has no rule for")
    return visited, seconds


def _check_preview_list(
    index: int,
    commands: list[tuple[int, Params]],
    start: object,
    rules: _PreviewRules,
    tally: _Tally,
) -> None:
    """One list of a preview job, checked from ``start``; its counts, its time, its start
    and its end are added to ``tally``."""
    begins = _check_start(index, start, rules.outline)
    visited, seconds = _walk_preview_list(index, commands, begins, rules, tally)
    if not visited:
        if rules.lists == 1:
            _refuse("The preview holds no jump, so the red dot would not move.")
        _refuse(f"List {index} of the preview holds no jump, so the red dot would not move.")
    if rules.lists == 1:
        # A jump list of one chunk (commissioning): centre to centre, as every list was
        # before the preview became two.
        if not tally.ended_at_the_centre():
            _refuse(
                "The preview does not end with a jump to the centre of the field, where the "
                "next list begins."
            )
    elif index != 0 and tally.position != begins:
        _refuse(
            f"The preview's loop list begins at {begins} but ends at {tally.position}: it "
            "must end where it begins, so that it can be run again."
        )
    if rules.outline is not None:
        _check_route(visited, rules.outline, lead_in=index == 0, route_loop=rules.route_loop)
    if rules.lists != 1 and not seconds >= MIN_PREVIEW_LIST_S:
        _refuse(
            f"List {index} of the preview would last about {seconds * 1000:.1f} ms, under the "
            f"{MIN_PREVIEW_LIST_S * 1000:g} ms a preview list must last for the station to see "
            "it running."
        )
    tally.commands += len(commands)
    tally.seconds += seconds
    tally.longest_chunk_seconds = max(tally.longest_chunk_seconds, seconds)
    tally.list_starts.append(begins)
    tally.list_ends.append(tally.position)


def _check_two_lists_and_stream(
    packets_by_chunk: tuple[tuple[bytes, ...], ...], rules: _PreviewRules, tally: _Tally
) -> None:
    """A preview job of four chunks: the two lists as ever, then the two packets of a
    stream. The stream lead-in is checked from the centre and must end where the loop list
    begins, so that SafeLink can go on with the loop list from the same record of the
    beam; the continuation is checked from there."""
    start = _CENTRE
    for index in (0, 1):
        _check_preview_list(index, _commands(index, packets_by_chunk[index]), start, rules, tally)
        start = tally.position
    facts = _check_stream_lead_in(packets_by_chunk[_STREAM_LEAD_IN], _CENTRE, rules, tally)
    if facts.end != tally.list_starts[1]:
        _refuse(
            f"The preview's stream lead-in ends at {facts.end}, but its loop list begins at "
            f"{tally.list_starts[1]}: the two must be the same point."
        )
    continuation_s = _check_continuation(
        packets_by_chunk[_CONTINUATION], facts.end, facts, rules, tally
    )
    tally.stream_seconds = (facts.seconds, continuation_s)
    tally.first_loop_seconds = facts.first_loop_seconds


def verify_preview_list(
    job: CompiledJobLike,
    index: int,
    start: tuple[int, int],
    field: FieldCalibration,
    settings: ControllerSettings,
    *,
    plan: CompiledPlan | None = None,
) -> VerifyReport:
    """Check one list of a red-dot preview job, with the beam at ``start`` when it begins.
    Raises ``PlanError`` at the first fault.

    ``start`` is stated by the caller and never guessed here: SafeLink gives the position
    it believes the beam is at. Every jump's length word is worked out again from it and
    must be true to within 3 units, the first included.

    The whole job is opened first (its kind, dialect, shape and digest), so one list is
    never accepted out of a job whose bytes do not match its digest. A preview job is one
    or two chunks of one packet each. Every list starts with listReadyMark, holds nothing
    but the commands of ``LIST_PREVIEW``, writes nothing to the output port but 0 or the
    light bit, jumps only inside the field window, sets its own jump speed before it
    jumps, and has its padding at the end and nowhere else. A list that passes cannot emit.

    * A job of one list (a commissioning jump list): it begins at the centre of the field
      and ends with a jump back to it.
    * A job of two lists. List 0, the lead-in, begins at the centre and nowhere else, and
      ends wherever its last jump goes. List 1, the loop list, must end, with a jump, on
      the very position it was checked from, so that it can be run again from there.

    With ``plan`` the job must be the two lists and carry the plan's digest, and the list
    must trace the plan's ``preview`` outline, trimmed for the red pointer: the lead-in
    from the centre to the outline's first point and round it in whole loops; the loop
    list, from the outline's first point and nowhere else, round it in whole loops.

    The report is of this one list; ``list_starts`` and ``list_ends`` hold its start and
    where it leaves the beam.
    """
    _, packets_by_chunk = _open_job(
        job, "preview", settings, max_chunks=STREAM_CHUNKS, max_packets=1
    )
    lists = len(packets_by_chunk)
    _check_chunk_count(lists)
    if type(index) is not int or not 0 <= index < lists:
        holds = "1 list" if lists == 1 else f"{lists} lists"
        _refuse(f"The preview job has {holds}; there is no list {index!r}.")
    rules = _preview_rules(job, field, settings, plan, lists)
    tally = _Tally()
    if index == _STREAM_LEAD_IN:
        facts = _check_stream_lead_in(packets_by_chunk[index], start, rules, tally)
        tally.seconds = tally.longest_chunk_seconds = facts.seconds
        tally.first_loop_seconds = facts.first_loop_seconds
    elif index == _CONTINUATION:
        # Its time rests on the stream lead-in's one jump speed and jump delay, so that
        # packet is checked first, from the centre, on a tally of its own.
        facts = _check_stream_lead_in(packets_by_chunk[_STREAM_LEAD_IN], _CENTRE, rules, _Tally())
        tally.seconds = tally.longest_chunk_seconds = _check_continuation(
            packets_by_chunk[index], start, facts, rules, tally
        )
    else:
        _check_preview_list(index, _commands(index, packets_by_chunk[index]), start, rules, tally)
    return tally.report(chunks=1)


def verify_preview(
    job: CompiledJobLike,
    field: FieldCalibration,
    settings: ControllerSettings,
    plan: CompiledPlan | None = None,
) -> VerifyReport:
    """Check every list of a red-dot preview job, in the order SafeLink runs them. Raises
    ``PlanError`` at the first fault.

    The first list is checked from the centre of the field, and the loop list, if there is
    one, from where the first list's last jump goes: the beam is there once that list has
    run to its own end, and only then does SafeLink send the loop list. Each list is held
    to everything ``verify_preview_list`` says. A preview that passes cannot emit.

    With ``plan`` (as ``SafeLink.prepare`` calls it) the preview is also held to that plan,
    so that the outline the operator watches is the outline of what will be marked. Without
    ``plan`` (a commissioning jump list or trace) the jumps may go anywhere inside the
    window.

    The report counts both lists; ``est_seconds`` is their times together,
    ``longest_chunk_seconds`` the longer one's, and ``list_starts`` and ``list_ends`` say
    where each begins and leaves the beam.
    """
    _, packets_by_chunk = _open_job(
        job, "preview", settings, max_chunks=STREAM_CHUNKS, max_packets=1
    )
    lists = len(packets_by_chunk)
    _check_chunk_count(lists)
    rules = _preview_rules(job, field, settings, plan, lists)
    tally = _Tally()
    if lists == STREAM_CHUNKS:
        _check_two_lists_and_stream(packets_by_chunk, rules, tally)
        return tally.report(chunks=lists)
    start = _CENTRE
    for index, chunk_packets in enumerate(packets_by_chunk):
        _check_preview_list(index, _commands(index, chunk_packets), start, rules, tally)
        start = tally.position
    return tally.report(chunks=lists)


# ------------------------------------------------------------------------------------ mark


@dataclass(frozen=True)
class _MarkRules:
    """What every mark chunk of one job is held to, worked out once from the plan, the
    calibration, the settings and the limits."""

    dialect: _Dialect
    tick_ms: float
    """Milliseconds per speed count. See ``_tick_ms``."""
    window: _Window
    fixed: Mapping[int, Params]
    """listJumpSpeed and the four delay commands: the exact words the settings give them."""
    passes: tuple[tuple[int, int, int], ...]
    """For each pass of the plan: its power, Q-switch period and mark speed words."""
    open_mo_wait: int
    """How long the oscillator must have been on before a mark, in counts of 10 us."""
    chunk_seconds: float
    """The longest one chunk may be estimated to take."""


def _mark_rules(
    plan: CompiledPlan,
    field: FieldCalibration,
    settings: ControllerSettings,
    limits: MarkLimits,
    dialect: _Dialect,
) -> _MarkRules:
    window = _window_words(field)
    tick_ms = _tick_ms(settings)
    if not (_is_positive(settings.max_chunk_s) and settings.max_chunk_s <= MAX_CHUNK_S):
        _bad_setting(settings, "max_chunk_s")
    if not (_is_finite(settings.open_mo_delay_ms) and settings.open_mo_delay_ms >= 0):
        _bad_setting(settings, "open_mo_delay_ms")
    if settings.open_mo_delay_ms < _MIN_OPEN_MO_DELAY_MS:
        _refuse(
            f"The controller settings are not usable: the open-oscillator delay of "
            f"{settings.open_mo_delay_ms!r} ms is under the {_MIN_OPEN_MO_DELAY_MS:g} ms "
            "accepted."
        )
    limits_usable = (
        _is_positive(limits.max_power_pct)
        and limits.max_power_pct <= 100
        and _is_positive(limits.max_seconds)
    )
    if not limits_usable:
        _refuse(
            f"The mark limits are not usable: {limits.max_power_pct!r} % power and "
            f"{limits.max_seconds!r} s."
        )
    return _MarkRules(
        dialect=dialect,
        tick_ms=tick_ms,
        window=window,
        fixed=_settings_words(settings, field, dialect, tick_ms),
        passes=_pass_words(plan, field, settings, limits),
        # Whole counts only: the settings give milliseconds, and a compiler that rounds and
        # one that truncates must both be able to meet this.
        open_mo_wait=math.floor(settings.open_mo_delay_ms * 100),
        chunk_seconds=CHUNK_TIME_MARGIN * settings.max_chunk_s,
    )


def _need(here: _Where, needed: tuple[int, ...], set_here: Mapping[int, int], verb: str) -> None:
    """Refuse a jump or mark that comes before its chunk has made the settings it needs."""
    missing = [op.opcode_name(code) for code in needed if code not in set_here]
    if missing:
        _refuse_at(here, f"{verb} before this chunk has set {', '.join(missing)}")


def _agrees(set_here: Mapping[int, int], pass_words: tuple[int, int, int]) -> bool:
    """True if every laser setting the chunk has made so far is this pass's."""
    return all(
        set_here.get(opcode, word) == word
        for opcode, word in zip(_LASER_OPCODES, pass_words, strict=True)
    )


def _walk_mark_chunk(
    chunk: int,
    commands: list[tuple[int, Params]],
    rules: _MarkRules,
    lines: Iterator[tuple[_Words, _Words, int]],
    tally: _Tally,
) -> float:
    """Check one mark chunk on its own, and each of its marks against the plan's next line.

    Returns the chunk's estimated time in seconds. Only one thing is carried in from the
    chunks before: how far through the plan the marks have come. The beam begins at the
    centre, where every list leaves it.
    """
    dialect = rules.dialect
    host_opens = dialect.host_opens_oscillator
    tally.begin_list()
    set_here: dict[int, int] = {}  # what this chunk has set so far: opcode -> first word
    # In ezcad the host opened the oscillator just before the chunk began; in galvoplotter
    # the chunk must open it itself.
    oscillator_on = host_opens
    opened_at: float | None = None  # when, in the chunk's own time, its own oscillator-on came
    last_oscillator: int | None = None
    waited = 0  # counts of 10 us since the oscillator came on
    jumped = False
    seconds = 0.0
    for index, (opcode, params) in enumerate(commands):
        here = (chunk, index, opcode)
        _check_command(here, params, "mark")
        value = params[0]
        if host_opens and index == 1 and (opcode != op.listDelayTime or value < rules.open_mo_wait):
            _refuse_at(
                here,
                f"stands where the open-oscillator wait of at least {rules.open_mo_wait} "
                "counts of 10 us must stand, right after listReadyMark: the host opens the "
                "oscillator just before the chunk runs",
            )
        if opcode == op.listReadyMark:
            continue
        if opcode in rules.fixed:
            expected = rules.fixed[opcode]
            if params != expected:
                _refuse_at(
                    here, f"carries {params[:2]} where the controller settings give {expected[:2]}"
                )
            set_here[opcode] = value
        elif opcode in _LASER_NAMES:
            name = _LASER_NAMES[opcode]
            if set_here.get(opcode, value) != value:
                _refuse_at(here, f"changes the {name} inside a chunk, to {value}")
            set_here[opcode] = value
            if not any(_agrees(set_here, pass_words) for pass_words in rules.passes):
                _refuse_at(
                    here,
                    f"sets the {name} to {value}, which no pass of the plan asks for together "
                    "with this chunk's other laser settings",
                )
        elif opcode == op.listWritePort:
            if value not in dialect.mark_port_words:
                _refuse_at(
                    here,
                    f"writes 0x{value:04X} to the output port, which a mark chunk in this "
                    "dialect may not",
                )
        elif opcode == op.listDelayTime:
            waited += value
            seconds += value * _SECONDS_PER_DELAY_COUNT
        elif opcode == op.listFiberOpenMO:
            if host_opens:
                _refuse_at(
                    here,
                    "switches the oscillator inside the list, which a chunk in this dialect may "
                    "not: the host opens it just before the chunk runs and closes it after",
                )
            if value not in (0, 1):
                _refuse_at(here, f"carries {value}, where only 0 or 1 is allowed")
            if value == 1:
                if opened_at is not None:
                    _refuse_at(
                        here,
                        "switches the oscillator on a second time in one chunk; a chunk opens "
                        "it once and closes it once",
                    )
                opened_at = seconds
            oscillator_on = value == 1
            last_oscillator = value
            waited = 0
        elif opcode == op.listJumpTo:
            _need(here, _JUMP_NEEDS, set_here, "jumps")
            _check_inside(here, params, rules.window)
            distance = _travel(here, params, tally)
            seconds += _jump_seconds(distance, set_here, rules.tick_ms)
            jumped = True
            tally.jumps += 1
        elif opcode == op.listMarkTo:
            _need(here, _MARK_NEEDS, set_here, "marks")
            if not oscillator_on:
                _refuse_at(here, "marks while the oscillator is off")
            if waited < rules.open_mo_wait:
                _refuse_at(
                    here,
                    f"marks {waited} counts of 10 us after the oscillator came on, short of the "
                    f"open-MO delay of {rules.open_mo_wait} counts",
                )
            if not jumped:
                _refuse_at(
                    here,
                    "marks before this chunk has jumped: a chunk never relies on where an "
                    "earlier list left the beam",
                )
            start = tally.position
            _check_inside(here, params, rules.window)
            end = (params[0], params[1])
            line = next(lines, None)
            if line is None:
                _refuse_at(here, "marks a line, but the plan has no more lines")
            if (start, end) != (line[0], line[1]):
                _refuse_at(
                    here,
                    f"marks from {start} to {end}, but the plan's next line runs from {line[0]} "
                    f"to {line[1]}",
                )
            if tuple(set_here[code] for code in _LASER_OPCODES) != rules.passes[line[2]]:
                _refuse_at(
                    here,
                    f"marks a line of pass {line[2]} of the plan with the laser settings of "
                    "another pass",
                )
            if chunk == 0 and tally.lead_in_seconds is None:
                tally.lead_in_seconds = seconds
            distance = _travel(here, params, tally)
            seconds += _mark_seconds(distance, set_here, rules.tick_ms)
            tally.marks += 1
        else:
            _refuse_at(here, "is a command the verifier has no rule for")
    if host_opens and len(commands) < 2:
        _refuse(f"Chunk {chunk} holds no open-oscillator wait after its listReadyMark.")
    if not host_opens and last_oscillator != 0:
        _refuse(
            f"Chunk {chunk} does not end with the oscillator switched off: its last "
            "listFiberOpenMO must be 0."
        )
    if not tally.ended_at_the_centre():
        _refuse(
            f"Chunk {chunk} does not end with a jump to the centre of the field, where the "
            "next list begins."
        )
    if opened_at is not None:
        tally.oscillator_on_by_seconds = max(tally.oscillator_on_by_seconds, opened_at)
    tally.commands += len(commands)
    return seconds


def verify_mark(
    job: CompiledJobLike,
    plan: CompiledPlan,
    field: FieldCalibration,
    settings: ControllerSettings,
    limits: MarkLimits,
    *,
    on_chunk: Callable[[], None] | None = None,
) -> VerifyReport:
    """Check the bytes of a mark job against the plan. Raises ``PlanError`` at the first fault.

    Every chunk, on its own: starts with listReadyMark and holds nothing but the commands of
    ``LIST_MARK``; has padding only at the end of its last packet; makes all its own settings
    before it moves or marks; jumps before it marks, with every length word true from the
    centre on; stays inside the field window; carries the power, frequency and mark speed of
    one pass of the plan, inside the limits, and the delays and jump speed of the settings;
    marks only with the oscillator on and the open-MO delay waited out (in ezcad the host
    opens it, the chunk holds no listFiberOpenMO and begins with the wait; in galvoplotter
    the chunk opens it once and closes it); ends with a jump to the centre; and is
    estimated at no more than 1.25 times ``settings.max_chunk_s``.

    The job as a whole: the lines it marks, in order, are the plan's lines, word for word,
    each with its own pass's laser settings in force; its chunk and packet counts and its
    total time are inside the limits; its digest is the digest of its bytes; and its plan
    digest is this plan's.
    """
    dialect, packets_by_chunk = _open_job(
        job, "mark", settings, settings.max_job_chunks, settings.max_chunk_packets
    )
    digests = (job.plan_digest, plan.digest)
    if type(digests[0]) is not str or type(digests[1]) is not str or digests[0] != digests[1]:
        _refuse(
            "The mark job's plan digest is not this plan's digest: it was compiled from "
            "another plan."
        )
    rules = _mark_rules(plan, field, settings, limits, dialect)
    lines = _plan_lines(plan, field)
    first_line = next(lines, None)
    if first_line is None:
        _refuse("The plan marks nothing.")
    lines = chain([first_line], lines)

    tally = _Tally()
    for chunk, chunk_packets in enumerate(packets_by_chunk):
        if on_chunk is not None:
            on_chunk()
        seconds = _walk_mark_chunk(chunk, _commands(chunk, chunk_packets), rules, lines, tally)
        if chunk == 0 and tally.lead_in_seconds is None:
            tally.lead_in_seconds = seconds  # the first chunk marks nothing
        if not seconds <= rules.chunk_seconds:
            _refuse(
                f"Chunk {chunk} would take about {seconds:.3f} s, over the limit of "
                f"{rules.chunk_seconds:.3f} s for one chunk."
            )
        tally.seconds += seconds
        tally.longest_chunk_seconds = max(tally.longest_chunk_seconds, seconds)
    if next(lines, None) is not None:
        _refuse(
            f"The mark job stops before the plan does: after its {tally.marks} marks the plan "
            "has more lines."
        )
    if not tally.seconds <= limits.max_seconds:
        _refuse(
            f"The mark job would take about {tally.seconds:.1f} s, over the limit of "
            f"{limits.max_seconds!r} s."
        )
    return tally.report(chunks=len(packets_by_chunk))
