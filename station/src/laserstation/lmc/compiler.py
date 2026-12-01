"""Turns a plan into the exact list packets the controller will receive. Untrusted.

The verifier (``verify.py``) decodes these bytes and checks them against the plan without
trusting anything about how they were made; SafeLink sends only bytes that passed it. The
contract is ``docs/superpowers/specs/contracts/lmc.md``, section "compiler.py".

**Chunks (rule S9).** A mark job is a sequence of chunks. Each chunk is a complete list
that marks, jumps back to the centre of the field and ends by itself, so if the host stops
talking, emission ends with the chunk that is running. Who switches the oscillator depends
on the dialect (``dialect.py``): in ``ezcad`` the host, with ``Fiber_SetMo(1)`` just before
the chunk runs and ``Fiber_SetMo(0)`` after it (owner decision of 2026-11-18), and the
list holds no oscillator command; in ``galvoplotter`` the list opens and closes it itself.
The rule:

* Passes are walked in order, and each pass's paths in order. A chunk holds paths of one
  pass only, so it carries one parameter block.
* A path is added to the current chunk if the chunk's estimated time, with the path and the
  chunk's closing commands (the end delay, the oscillator-off in ``galvoplotter``, and the
  jump home), stays at or under ``settings.max_chunk_s``; otherwise a new chunk starts with
  it.
* A path that does not fit even in a chunk of its own is refused with ``PlanError``.
* A chunk may be several packets; more than ``settings.max_chunk_packets`` packets, or more
  than ``settings.max_job_chunks`` chunks, is a ``PlanError``.
* Every pass must have parameters that can be sent, a pass with no paths included, and the
  centre of the field must be inside the window, because every list ends there. The
  verifier refuses a job that breaks either rule, so the compiler does not make one.
  (``tests/lmc/test_lmc_compiler_vs_verifier.py`` holds the two to each other.)

Inside a chunk each path is a jump to its first point (left out when the beam is already
there) and a mark to each further point. Every chunk begins with a jump to its first point,
even when that is the centre, and sets its own jump delay: a chunk relies on nothing an
earlier list left behind. One open-oscillator wait at its head and one end delay at its
end for each chunk, and in ``galvoplotter`` one oscillator-on and one oscillator-off: a
chunk is a run of hatch lines, as one EZCAD2 list is. How the commands are put together is
in the "mark chunks" section of ``dialect.py``.

**A point that lands on the wire position before it is left out**, as galvoplotter's
``mark()`` leaves it out: a mark of no length would hold the gate open on one spot for the
laser-on and laser-off delays. A path that is all one position marks nothing and is left
out whole. The verifier maps the plan the same way.

**Where the beam is when a list begins.** A jump's fourth word is its length from the
position before it, so the first jump of a list needs to know where the beam is. The rule:
every mark chunk begins with the beam at the centre of the field and ends with a jump back
to it. SafeLink makes the beginning true: whenever the list before did not run to its own
end (after connecting, after anything was stopped), or ended anywhere but the centre, it
runs the harmless list, which jumps home from wherever the beam is, before any list that
begins at the centre.

**The red-dot preview is two lists** (since 2026-11-19, owner requirement: the red box
must not go back to the centre every second; EZCAD2's does not, by the A12 recording). The
lead-in begins at the centre, jumps to the outline's first point and traces whole loops,
ending on that first point. The loop list begins on that first point and ends on it.
SafeLink runs the lead-in once and then the loop list each time the list before it has
run to its own end, so the dot never leaves the outline. Neither list jumps home: bringing
the beam home after a preview is SafeLink's work, with the harmless list.

Deterministic: the same inputs give the same bytes.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from laserstation.errors import ConfigError, PlanError
from laserstation.lmc import dialect
from laserstation.lmc import opcodes as op
from laserstation.lmc.dialect import CENTRE, Command
from laserstation.lmc.packets import LIST_COMMANDS, build_packets, encode_command
from laserstation.model import CompiledPlan, ControllerSettings, FieldCalibration, MarkPath

_TEN_US = 10e-6
_ONE_US = 1e-6

MIN_STREAM_PACKET_S = 0.7
MAX_STREAM_PACKET_S = 20.0
"""``compile_preview`` adds the two packets of a streamed preview only when each would last
between these (2026-11-20). The shortest: the link keeps one to two packets waiting behind
the one being traced, and that queue must outlast a pause of the host that the stall guard
(at most 0.5 s) does not yet count as a stall. The longest: if the host stops, the red dot
keeps tracing what the board holds, up to three packets, with an accepted "up to about a
minute". The compiler's own numbers, inside the verifier's (0.6 s and 23 s). An outline
outside them is simply drawn as two lists."""

MIN_PREVIEW_LIST_S = 0.06
"""``compile_preview`` refuses a preview either list of which would last under this long
(added 2026-11-19, after review): SafeLink must see the board running each list to know
where the beam rests, and a list of a few milliseconds could end before it looks. No speed
is changed to make a short list longer. The compiler's own number, a little above the
verifier's (0.05 s), so that the two estimating a little apart never disagree about a list
the compiler made."""


@dataclass(frozen=True)
class Chunk:
    """One complete list: uploaded whole, then executed."""

    packets: tuple[bytes, ...]
    est_seconds: float
    marks: int


@dataclass(frozen=True)
class CompiledJob:
    kind: Literal["mark", "preview"]
    dialect: str
    chunks: tuple[Chunk, ...]
    """A preview from :func:`compile_preview` has exactly two chunks of one packet each:
    the lead-in, then the loop list. (A commissioning jump list is a preview job of one
    chunk that begins and ends at the centre.)"""
    digest: str
    """See :func:`job_digest`."""
    plan_digest: str
    commands: int
    """List commands written, padding not counted."""
    marks: int
    est_seconds: float


def job_digest(kind: str, dialect_name: str, chunks: Sequence[Chunk]) -> str:
    """Lower-case hex SHA-256 of: ``kind`` in ASCII, then ``dialect_name`` in ASCII, then
    every packet of every chunk, in order, with nothing in between."""
    hasher = hashlib.sha256(kind.encode("ascii"))
    hasher.update(dialect_name.encode("ascii"))
    for chunk in chunks:
        for packet in chunk.packets:
            hasher.update(packet)
    return hasher.hexdigest()


# --------------------------------------------------------------------------- estimate


class _Clock:
    """The time list commands take, given the speeds and delays the list has set so far and
    where the beam is.

    The speed and delay commands change its speeds and delays; a jump or mark changes its
    position; waits change nothing.
    """

    def __init__(self, tick_ms: float) -> None:
        self.tick_ms = tick_ms
        self.jump_speed = 0
        self.mark_speed = 0
        self.jump_delay_s = 0.0
        self.on_delay_s = 0.0
        self.off_delay_s = 0.0
        self.position: tuple[int, int] = (CENTRE, CENTRE)
        """Where the beam is: the centre when the list begins, then where the last jump or
        mark ended."""

    def seconds(self, command: Sequence[int]) -> float:
        opcode = command[0]
        word = command[1] if len(command) > 1 else 0
        if opcode == op.listJumpSpeed:
            self.jump_speed = word
        elif opcode == op.listMarkSpeed:
            self.mark_speed = word
        elif opcode == op.listJumpDelay:
            self.jump_delay_s = word * _TEN_US
        elif opcode == op.listLaserOnDelay:
            self.on_delay_s = word * _ONE_US  # the magnitude: a negative delay is never less
        elif opcode == op.listLaserOffDelay:
            self.off_delay_s = word * _ONE_US
        elif opcode == op.listDelayTime:
            return word * _TEN_US
        elif opcode == op.listJumpTo:
            return self._move(command, self.jump_speed, "jump") + self.jump_delay_s
        elif opcode == op.listMarkTo:
            return self._move(command, self.mark_speed, "mark") + self.on_delay_s + self.off_delay_s
        elif opcode not in op.LIST_MARK:
            raise PlanError(f"{op.opcode_name(opcode)} has no place in a mark list.")
        return 0.0

    def _move(self, command: Sequence[int], speed: int, what: str) -> float:
        """The time one jump or mark travels: the longer of its length word and the true
        distance from where the beam was. The word is cut to a whole unit and stops at
        0xFFFF, so by itself it can say too little.
        """
        if speed <= 0:
            raise PlanError(f"A {what} comes before its speed has been set.")
        words = (*command, 0, 0, 0, 0)
        to = (words[1], words[2])
        true_distance = math.hypot(to[0] - self.position[0], to[1] - self.position[1])
        distance = max(float(words[4]), true_distance)
        self.position = to
        return distance * self.tick_ms / speed / 1000


def estimate_chunk_seconds(
    commands: Sequence[tuple[int, ...]], settings: ControllerSettings
) -> float:
    """How long the controller will take to run these list commands, in seconds.

    Every jump: its distance over the jump speed, plus the jump delay (10 us per count,
    the unit report 03 section 5 fits best). Every mark: its distance over the mark speed,
    plus the laser-on delay (its magnitude) and the laser-off delay. Plus every
    ``listDelayTime`` (10 us per count). Other mark-list commands take no time; anything
    else is refused. A move's distance is the longer of its length word and the true
    distance from the position before, and the list begins at the centre of the field, as
    every list does, so its first move is counted like any other.

    A speed count is one galvo unit per tick, and the tick is the one measured on the
    controller, ``settings.speed_tick_ms``, which is also the one speeds are converted
    with. The verifier works its times out the same way, by itself.
    """
    return _estimate_from(commands, settings, (CENTRE, CENTRE))


# ---------------------------------------------------------------------------- marking


class _ChunkList:
    """One chunk's list as it grows, with its running estimate and the beam's position."""

    def __init__(self, tick_ms: float) -> None:
        self.clock = _Clock(tick_ms)
        self.commands: list[Command] = []
        self.seconds = 0.0
        self.position = self.clock.position  # the centre, where every list begins
        self.marks = 0

    def add(self, commands: Sequence[Command]) -> None:
        for command in commands:
            self.seconds += self.clock.seconds(command)
            self.commands.append(command)
            if command[0] in (op.listJumpTo, op.listMarkTo):
                self.position = (command[1], command[2])
            if command[0] == op.listMarkTo:
                self.marks += 1

    def seconds_with(self, commands: Sequence[Command]) -> float:
        """The estimate if ``commands`` were added. They must not set speeds or delays."""
        total = self.seconds
        position = self.clock.position
        for command in commands:
            total += self.clock.seconds(command)
        self.clock.position = position  # nothing was added: the beam has not moved
        return total


def _path_words(path: MarkPath, field: FieldCalibration) -> list[tuple[int, int]]:
    """The path's points as wire positions, each point that lands on the position before
    it left out. Fewer than two are left if the whole path is one position."""
    if len(path.points) < 2:
        raise PlanError("A path has fewer than two points, so it marks nothing.")
    words: list[tuple[int, int]] = []
    for point in path.points:
        word = dialect.to_galvo(point, field)
        if not words or word != words[-1]:
            words.append(word)
    return words


def _marks(words: list[tuple[int, int]]) -> list[Command]:
    """A mark from each position to the next."""
    return [dialect.mark(to, start) for start, to in pairwise(words)]


def _check_centre_in_window(field: FieldCalibration) -> None:
    """Refuse a list that must jump home when the centre of the field is not in the window.

    Every mark chunk ends with a jump to the centre, and a preview's lead-in begins there.
    That is a position like any other: the verifier holds it to the window, so a list with
    the centre outside could never be sent.
    """
    min_x, min_y, max_x, max_y = field.window_mm
    if not (min_x <= 0.0 <= max_x and min_y <= 0.0 <= max_y):
        raise PlanError(
            "The centre of the field is outside the field window, and the list ends with a "
            "jump to the centre."
        )


def _check_limits(settings: ControllerSettings) -> None:
    limit = settings.max_chunk_s
    if type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0:
        raise ConfigError(f"The longest chunk of {limit!r} s is not a positive number.")
    for name in ("max_chunk_packets", "max_job_chunks"):
        value = getattr(settings, name)
        if type(value) is not int or value < 1:
            raise ConfigError(
                f"The setting {name} of {value!r} is not a whole number of 1 or more."
            )


def compile_mark(
    plan: CompiledPlan, field: FieldCalibration, settings: ControllerSettings
) -> CompiledJob:
    """The plan's mark job, as chunks of list packets. See the module docstring.

    Raises ``PlanError`` for anything that cannot be sent as the plan says: a point outside
    the window, parameters that cannot be represented, a path of fewer than two points, a
    path too long for one chunk, too many packets in a chunk or chunks in the job, or a plan
    with nothing to mark.
    """
    _check_limits(settings)
    _check_centre_in_window(field)
    tick = dialect.speed_tick_ms(settings)
    oscillator_open = dialect.oscillator_open(settings)
    oscillator_close = dialect.oscillator_close(settings)
    home = (CENTRE, CENTRE)

    def closing(end: tuple[int, int]) -> list[Command]:
        """What ends a chunk whose last mark ended at ``end``."""
        return [*oscillator_close, *dialect.chunk_tail(settings, end)]

    def fits(chunk: _ChunkList, path: list[Command], end: tuple[int, int]) -> bool:
        return chunk.seconds_with([*path, *closing(end)]) <= settings.max_chunk_s

    lists: list[_ChunkList] = []
    for plan_pass in plan.passes:
        # Made for every pass, one with no paths included: it refuses parameters that cannot
        # be sent, and the verifier holds every pass of the plan to its rules too.
        head = dialect.chunk_head(plan_pass.params, settings, field)
        chunk: _ChunkList | None = None
        for path in plan_pass.paths:
            words = _path_words(path, field)
            if len(words) < 2:
                continue  # all one wire position: nothing to mark
            marks = _marks(words)
            if chunk is not None:
                # Within a chunk the jump is left out when the beam is already there.
                reach = (
                    [] if words[0] == chunk.position else [dialect.jump(words[0], chunk.position)]
                )
                if fits(chunk, [*reach, *marks], words[-1]):
                    chunk.add([*reach, *marks])
                    continue
                chunk.add(closing(chunk.position))
                lists.append(chunk)
            chunk = _ChunkList(tick)
            chunk.add([*head, dialect.jump(words[0], home), *oscillator_open])
            if not fits(chunk, marks, words[-1]):
                raise PlanError(
                    f"A path takes longer than one chunk may last ({settings.max_chunk_s} s)."
                )
            chunk.add(marks)
        if chunk is not None:
            chunk.add(closing(chunk.position))
            lists.append(chunk)

    if not lists:
        raise PlanError("The plan has nothing to mark.")
    if len(lists) > settings.max_job_chunks:
        raise PlanError(
            f"The job needs {len(lists)} chunks; at most {settings.max_job_chunks} are allowed."
        )

    chunks = tuple(_finish(chunk, settings) for chunk in lists)
    return CompiledJob(
        kind="mark",
        dialect=settings.dialect,
        chunks=chunks,
        digest=job_digest("mark", settings.dialect, chunks),
        plan_digest=plan.digest,
        commands=sum(len(chunk.commands) for chunk in lists),
        marks=sum(chunk.marks for chunk in chunks),
        est_seconds=sum(chunk.est_seconds for chunk in chunks),
    )


def _finish(chunk: _ChunkList, settings: ControllerSettings) -> Chunk:
    """Packets and estimate of one mark chunk, with its limits checked once more."""
    packets = build_packets(chunk.commands)
    if len(packets) > settings.max_chunk_packets:
        raise PlanError(
            f"A chunk needs {len(packets)} list packets; at most "
            f"{settings.max_chunk_packets} are allowed."
        )
    seconds = estimate_chunk_seconds(chunk.commands, settings)
    if seconds > settings.max_chunk_s:  # cannot happen if the packing above is right
        raise PlanError(f"A chunk would take {seconds} s, longer than the limit.")
    return Chunk(packets=packets, est_seconds=seconds, marks=chunk.marks)


# ---------------------------------------------------------------------------- preview


def compile_preview(
    plan: CompiledPlan,
    field: FieldCalibration,
    settings: ControllerSettings,
    *,
    seconds: float = 1.0,
) -> CompiledJob:
    """The red-dot preview: two chunks of one packet each, jumps only.

    The plan's ``preview`` outline, trimmed for the red pointer, is traced as a closed loop
    by two lists (see the module docstring):

    * the **lead-in**: a jump from the centre to the outline's first point, then whole
      loops through the other points and back to the first, where it ends;
    * the **loop list**: it begins on the outline's first point, traces whole loops and
      ends on that point, so that it can follow the lead-in, or itself, with every length
      word true.

    Each list holds as many whole loops as take at most ``seconds`` at
    ``settings.preview_speed_mm_s`` (the trimmed outline's length in mm over that speed; the
    lead-in's jump from the centre counts in its own time), at least one, and no more than
    fit in one packet. An outline too long for even one loop in one packet raises
    ``PlanError``; so does one so small that a list of it, as many loops as a packet holds,
    would last under ``MIN_PREVIEW_LIST_S``, and a ``seconds`` under that. Neither list
    jumps home. ``est_seconds`` of the job is the two lists'
    together; each chunk carries its own.

    **The streamed preview (2026-11-20).** With ``settings.preview_mode == "stream"``, in
    the ``ezcad`` dialect, and for an outline that allows it, two more chunks follow, each
    one packet of exactly 256 commands with no ``listEndOfList`` in it (the filler would
    end a list that is being fed):

    * chunk 2, the **stream lead-in**: the head, the jump from the centre to the outline's
      first point, then whole loops to the packet's last slot, ending on that first point;
    * chunk 3, the **continuation**: 256 jumps and nothing else, whole loops from the
      outline's first point back to it.

    An outline allows it when its jumps to a loop, ``n``, divide 256 (a continuation is
    whole loops with no filler) and divide what is left of the first packet after the
    head and the first jump (so the lead-in ends on the first point too): 1, 2, 4 or 8
    points in ``ezcad``; and when each of the two packets would last from
    ``MIN_STREAM_PACKET_S`` to ``MAX_STREAM_PACKET_S``. Any other outline gets the two
    lists alone, with nothing said: SafeLink then draws it as two lists. The job's
    ``est_seconds`` stays the two lists'; ``commands`` counts every chunk's.
    """
    if not plan.preview:
        raise PlanError("The plan has no outline to preview.")
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise PlanError(f"A preview of {seconds!r} s is not a positive length of time.")
    if seconds < MIN_PREVIEW_LIST_S:
        raise PlanError(
            f"A preview list of {seconds!r} s is shorter than the {MIN_PREVIEW_LIST_S:g} s a "
            "list must last for the station to see it running."
        )
    _check_centre_in_window(field)
    head = dialect.preview_head(settings, field)
    # One padding record ends each list; the lead-in also holds its jump from the centre.
    room = LIST_COMMANDS - 1 - len(head)
    trimmed = [dialect.red_trim(point, field) for point in plan.preview]
    words = [dialect.to_galvo(point, field) for point in trimmed]

    first = words[0]
    once_trimmed = [*trimmed[1:], trimmed[0]]
    once = [*words[1:], first]
    if settings.preview_outline and plan.preview_contours:
        contour_trimmed: list[tuple[float, float]] = []
        contour_words: list[tuple[int, int]] = []
        for ring in plan.preview_contours:
            if not ring:
                continue
            rt = [dialect.red_trim(point, field) for point in ring]
            rw = [dialect.to_galvo(point, field) for point in rt]
            contour_trimmed.extend([*rt, rt[0]])
            contour_words.extend([*rw, rw[0]])
        if contour_words:
            full_trimmed = [*once_trimmed, *contour_trimmed, trimmed[0]]
            full_once = [*once, *contour_words, first]
            if len(full_once) <= min(room - 1, 240):
                once_trimmed = full_trimmed
                once = full_once

    length_mm = sum(math.dist(a, b) for a, b in pairwise([trimmed[0], *once_trimmed]))
    reach_mm = math.dist((0.0, 0.0), trimmed[0])  # the lead-in's jump from the centre

    def loops_for(available: int, travel_mm: float) -> int:
        """How many whole loops a list gets: those that fit in ``available`` records and in
        ``travel_mm`` of travel, at least one."""
        loops_in_packet = available // len(once)
        if loops_in_packet < 1:
            raise PlanError("The preview outline has too many points for one list packet.")
        loops_that_fit: float = loops_in_packet
        if length_mm > 0:
            # A float on purpose: for an outline of almost no length the quotient is infinite.
            # Never below 0: the lead-in's jump from the centre may alone take longer than
            # ``seconds``, and minus infinity cannot be cut to a whole number of loops.
            loops_that_fit = min(loops_in_packet, max(travel_mm, 0.0) / length_mm)
        return max(1, math.floor(loops_that_fit))

    home = (CENTRE, CENTRE)

    def traced(loops: int) -> list[Command]:
        jumps: list[Command] = []
        position = first
        for _ in range(loops):
            for word in once:
                jumps.append(dialect.jump(word, position))
                position = word
        return jumps

    travel_mm = seconds * settings.preview_speed_mm_s
    lead_in: list[Command] = [
        *head,
        dialect.jump(first, home),
        *traced(loops_for(room - 1, travel_mm - reach_mm)),
    ]
    loop: list[Command] = [*head, *traced(loops_for(room, travel_mm))]

    chunks: list[Chunk] = []
    for commands, start in ((lead_in, home), (loop, first)):
        (packet,) = build_packets(commands)
        list_s = _estimate_from(commands, settings, start)
        if list_s < MIN_PREVIEW_LIST_S:
            raise PlanError(
                "The design is too small for the red box to be traced: the red dot would go "
                f"round its outline in lists of only {list_s * 1000:.1f} ms, and the station "
                f"needs lists of at least {MIN_PREVIEW_LIST_S * 1000:g} ms to follow the dot. "
                "Make the design larger, or the red box slower (preview_speed_mm_s, now "
                f"{settings.preview_speed_mm_s:g} mm/s)."
            )
        chunks.append(Chunk(packets=(packet,), est_seconds=list_s, marks=0))
    two_lists_s = sum(chunk.est_seconds for chunk in chunks)
    commands_in_all = len(lead_in) + len(loop)
    stream = _stream_packets(settings, head, first, once, traced)
    if stream is not None:
        chunks.extend(stream)
        commands_in_all += 2 * LIST_COMMANDS
    return CompiledJob(
        kind="preview",
        dialect=settings.dialect,
        chunks=tuple(chunks),
        digest=job_digest("preview", settings.dialect, chunks),
        plan_digest=plan.digest,
        commands=commands_in_all,
        marks=0,
        est_seconds=two_lists_s,
    )


def _stream_packets(
    settings: ControllerSettings,
    head: Sequence[Command],
    first: tuple[int, int],
    once: Sequence[tuple[int, int]],
    traced: Callable[[int], list[Command]],
) -> tuple[Chunk, Chunk] | None:
    """The stream lead-in and the continuation of a streamed preview, or None when this
    preview is not streamed. See :func:`compile_preview`."""
    if settings.preview_mode != "stream" or settings.dialect != "ezcad":
        return None
    points = len(once)
    after_first_jump = LIST_COMMANDS - len(head) - 1
    if LIST_COMMANDS % points or after_first_jump % points or after_first_jump < points:
        return None
    home = (CENTRE, CENTRE)
    lead_in = [*head, dialect.jump(first, home), *traced(after_first_jump // points)]
    continuation = traced(LIST_COMMANDS // points)
    # The continuation is timed as it runs: after the lead-in, whose head set the speed.
    lead_in_s = _estimate_from(lead_in, settings, home)
    continuation_s = _estimate_from([*head, *continuation], settings, first)
    for seconds in (lead_in_s, continuation_s):
        if not MIN_STREAM_PACKET_S <= seconds <= MAX_STREAM_PACKET_S:
            return None
    return (
        Chunk(packets=(_full_packet(lead_in),), est_seconds=lead_in_s, marks=0),
        Chunk(packets=(_full_packet(continuation),), est_seconds=continuation_s, marks=0),
    )


def _full_packet(commands: Sequence[Command]) -> bytes:
    """One list packet of exactly 256 commands and no padding. (``build_packets`` always
    ends a list with ``listEndOfList``; a packet of a list that is fed must hold none.)"""
    if len(commands) != LIST_COMMANDS:
        raise PlanError("A packet of a streamed preview is not exactly 256 commands.")
    return b"".join(encode_command(*command) for command in commands)


def _estimate_from(
    commands: Sequence[tuple[int, ...]], settings: ControllerSettings, start: tuple[int, int]
) -> float:
    """:func:`estimate_chunk_seconds` for a list that begins with the beam at ``start``."""
    clock = _Clock(dialect.speed_tick_ms(settings))
    clock.position = start
    total = 0.0
    for command in commands:
        total += clock.seconds(command)
    return total
