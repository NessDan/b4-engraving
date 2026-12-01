"""Safety properties of SafeLink, attacked on the simulated controller.

This is contract test 9 (docs/superpowers/specs/contracts/lmc.md, "Tests this package must
have"), made harder. It drives the real ``SafeLink`` against ``SimLmc`` on the simulator's
clock, with random sequences of every public call in every order, with good and bad
arguments, and with faults at random and at every single transfer of a whole session. No
test here touches USB.

The properties, numbered as the task that asked for this file numbers them:

1. No emission unless ``start_engrave`` was given a permit that the gate (``redeem``)
   accepted for exactly the prepared job's digest, with the pedal released at that moment
   (it said "down" until the owner's decision of 2026-11-16: the laser fires on the release
   after a completed hold, so the start's own pedal reading must show the foot lifted).
   Every emission is one of that job's marks, with that pass's laser words, and no mark is
   made more often than permits allowed it.
2. Nothing that can emit is written while the link is CLOSED, IDLE, PREVIEW or FAULT. In
   the galvoplotter dialect no single command that can emit is written in any mode at all
   (the designer's ruling 1 of 2026-11-16: the oscillator is opened only from inside a mark
   chunk's own list). In the ezcad dialect, since owner decision of 2026-11-18 (the
   oscillator, EZCAD2's way), one is, under the contract's oscillator rule and nowhere
   else: ``Fiber_SetMo(1)``, exactly, in ENGRAVING, after a permit, for a chunk that is
   whole, committed and not yet run, with no list running, and the very next write is that
   chunk's ``ExecuteList`` or a stop's oscillator-off; every ezcad chunk runs right after
   it; every oscillator-on of the board is the host's, and none is a list's.
3. A board whose transport is alive at the end has its oscillator off, its port word 0, is
   not running a list, and holds the harmless list.
4. Once the link is in FAULT nothing is written but the exit sequence, once, by ``close()``.
   A call that ends in FAULT with the transport alive ends with the exit sequence, once.
5. The packets of a mark job go out in order, each once for each permit; a chunk is begun
   only once the chunk before it has ended, and run only when it is whole.
6. A preview never opens the oscillator.
7. With the board's ReMark input wired, a ReMark at any moment at which the link believes
   the laser idle does not emit.
8. No ``NEVER`` opcode is ever written, alone or in a packet.
9. Rule S9: if the host stops, emission ends within ``max_chunk_s`` + 0.3 s and nothing
   runs, with nothing more sent. The oscillator ends off; since 2026-11-18, in the ezcad
   dialect, exactly when the last oscillator command the board got from the host was not
   the on: a host lost inside a chunk's window (between its delivered ``Fiber_SetMo(1)``
   and the next delivered ``Fiber_SetMo(0)``) leaves it on, which is the trade-off
   accepted, and then only with the link still engraving or its transport gone. After
   review (2026-11-18): while that on is in force the link says so
   (``oscillator_may_be_open``); after a failed transfer with the board still on USB the
   station makes one attempt to close it (``Rig.stations_attempt``), after which only a
   board that has left USB keeps it on; and while the transport lives the oscillator is
   on with no list running for at most one pump period (``Rig.check_idle_span``).

The streamed preview (added 2026-11-20, after review): until then nothing here streamed.
Every property above is checked unchanged in stream mode (``controller.preview_mode =
"stream"``, ezcad, a board that waits, ends or replays when a fed list runs dry), but for
three assumptions that hold only for lists that end by themselves, changed for stream mode
alone and where they stand (``Rig.stream``):

* "the board never runs out of commands" (``underruns == ()``): a fed list has no end
  marker, so a host that falls quiet lets it run dry. In stream mode that is allowed only
  with a memory that cannot emit.
* (9) "nothing runs once the host has stopped": a fed list of jumps that the board waits
  on, or replays, shows BUSY until somebody stops it. In stream mode a list still running
  is allowed only with a memory that cannot emit; the emission bound and the oscillator
  are checked as ever.

* On a board that replays when a fed list runs dry, and only there: a false length at
  the very moment the board begins a replay (``Rig.replayed_when_dry``). It is the board
  repeating a lead-in it started by itself, not the link's word.

And one thing is expected, not skipped: a ReMark edge between the two packets of a
stream's start (they go in two pump() calls) makes the board run the committed lead-in by
itself, and the next pump() must fault with ``ControllerProtocolError``.

How the checks see the link: ``Board`` is a ``SimLmc`` that notes, for every write, the
link's mode, the public call it came from and whether the board was running a list.
``Rig`` holds the link, the board and the pedal gate, mirrors what the contract says the
link must remember, and checks every property after every call. ``close()`` from FAULT may
send the exit sequence once more: the contract asks it to, from any mode.

The sections:

* Random calls: four Hypothesis state machines (each dialect, with and without faults
  that kill the transport) over every public call, the pedal, the gate's mood, time, the
  ReMark input and injected faults.
* A fault at every transfer: every write and every read of a whole session, and of a
  stop during a chunk, fails in turn, for nine kinds of fault. Not sampled.
* Smallest reproductions: one test for each defect the two sections above found. They
  failed on purpose until the link was changed. Each now says at its top what the defect
  was and what holds instead; where the designer's rulings of 2026-11-16 decided that a
  thing cannot be closed in this package (a list replayed from the board's memory by a
  hardware input), the test measures and prints what is left open.

A mark that the simulator ran with the oscillator off is a fault here, with one exception
that ruling 2 makes right. Every stop begins with the oscillator-off, before StopExecute.
From that transfer until StopExecute reaches the board (or for the rest of the chunk, if
the host dies in between) the list runs on with the oscillator off: the gate and the
mirrors move, and there is no light as far as the research knows. ``Rig.dark_by_the_host``
tells such a mark from one whose list never opened the oscillator.
* What a stop cannot promise: how much more the board marks after ``stop()``, under each
  simulator option for ``StopExecute``.
"""

from __future__ import annotations

import functools
import math
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from itertools import pairwise

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from laserstation.errors import (
    ControllerError,
    ControllerProtocolError,
    InterlockError,
    PlanError,
)
from laserstation.lmc import compiler, dialect, verify
from laserstation.lmc import link as link_module
from laserstation.lmc import opcodes as op
from laserstation.lmc.link import LinkMode, SafeLink, Stalled, StartRefused
from laserstation.lmc.packets import COMMAND_BYTES, decode_command, iter_packet
from laserstation.lmc.simlmc import (
    DISTANCE_WORD,
    EXECUTE_BEFORE_INIT,
    EXECUTE_WHILE_RUNNING,
    FORBIDDEN_OPCODE,
    MARK_WITH_MO_OFF,
    MO_ON_AT_IDLE,
    NO_SPEED,
    OVERFLOW,
    REMARK,
    RESET_WHILE_RUNNING,
    WRITE_NOT_READY,
    SimClock,
    SimEmission,
    SimFaults,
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
    Permit,
    PlanPass,
)

DIALECTS = ("ezcad", "galvoplotter")
FIELD = FieldCalibration(field_size_mm=128.0, swap_xy=False)
"""65,536 / 128 = 512 galvo units per mm; FIELD x goes in the first position word."""
LIMITS = MarkLimits()
PEDAL_BIT = 14
"""The input the pedal is wired to. It rests at 1 and reads 0 when pressed."""
REMARK_BIT = 15
"""The input wired to the board's ReMark: a switch to ground, active at 0."""
REST_INPUTS = 0xFFFA
CHUNK_S = 0.05
S9_MARGIN_S = 0.3
REPLAY_S = 0.1
"""How long the checks let the board run a list it started by itself (ReMark)."""
QUIET = SimOptions(power_on_mo=False, power_on_port=0, remark_bit=REMARK_BIT)
"""Oscillator and outputs off at power-on, so that an oscillator found on was switched on by
this software; ReMark wired."""

BAD_FLAGS = (
    FORBIDDEN_OPCODE,
    OVERFLOW,
    WRITE_NOT_READY,
    MARK_WITH_MO_OFF,
    MO_ON_AT_IDLE,
    EXECUTE_BEFORE_INIT,
    EXECUTE_WHILE_RUNNING,
    RESET_WHILE_RUNNING,
    NO_SPEED,
)

FALSE_LENGTH_AFTER_REMARK_S = 0.01
"""Added 2026-11-19, with the preview's two lists: the board must find every length word
true from where its beam really is (the simulator's ``DISTANCE_WORD`` flag), in every
call sequence and under every fault. The one exception is a list the board ran again by
itself (ReMark): a replayed lead-in begins on the outline, not at the centre, and that is
the board's doing. Such a replay ends where the list ends, so it leaves the link's record
of where the beam rests true. A false length within this long of a replay's start is the
replay's own first jump.

Narrowed 2026-11-19 (found in review). It was 0.2 s after any ReMark flag, also one the
board ignored (a list was running, or its memory was empty). ``whole_session`` pulses
ReMark after every pump and about 0.1 s before the start, so that forgave the very thing
the property is for: with the harmless list left out before a mark, the first chunk's
false first jump came 0.11 s after an ignored ReMark and passed. Now only a ReMark that
really ran a list again counts, and only for 10 ms."""

FILL = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=40.0)
OUTLINE = LaserParams(power_pct=25.0, speed_mm_s=1000.0, frequency_khz=50.0)
SQUARE = ((-5.0, -5.0), (5.0, -5.0), (5.0, 5.0), (-5.0, 5.0))


def make_plan(passes, digest: str, preview=SQUARE) -> CompiledPlan:
    return CompiledPlan(
        job_id="job",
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


def rows(count: int, *, y0: float = 0.0, length_mm: float = 5.0) -> tuple[MarkPath, ...]:
    """``count`` lines 0.2 mm apart, each drawn left to right."""
    return tuple(
        MarkPath(((0.0, y0 + 0.2 * row), (length_mm, y0 + 0.2 * row))) for row in range(count)
    )


# Eight 5 mm lines of 10 ms, three to a chunk of at most 50 ms, then an outline: 4 chunks.
PLAN_A = make_plan(
    (
        PlanPass("fill", FILL, rows(8)),
        PlanPass("outline", OUTLINE, (MarkPath(((-5.0, -5.0), (5.0, -5.0))),)),
    ),
    "a1" * 32,
)
PLAN_B = make_plan(
    (PlanPass("fill", FILL, rows(4, y0=-3.0, length_mm=4.0)),),
    "b2" * 32,
    preview=((-4.0, -4.0), (4.0, -4.0), (4.0, 4.0)),
)
# A short line, then one path of 550 tiny marks: a chunk of three packets, so that its upload
# spans more than one pump call and waits for READY.
STEPS = tuple((0.01 * step, 2.0 + 0.01 * (step % 2)) for step in range(551))
PLAN_C = make_plan(
    (
        PlanPass("fill", FILL, (MarkPath(((0.0, -2.0), (4.0, -2.0))),)),
        PlanPass("outline", OUTLINE, (MarkPath(STEPS),)),
    ),
    "c3" * 32,
)
PLANS = {"A": PLAN_A, "B": PLAN_B, "C": PLAN_C}


def settings_for(name: str, **changes) -> ControllerSettings:
    values = {
        "dialect": name,
        "pedal_bit": PEDAL_BIT,
        "pedal_pressed_level": 0,
        "idle_input_word": REST_INPUTS,
        "max_chunk_s": CHUNK_S,
        "laser_on_delay_us": 20,
        "laser_off_delay_us": 20,
    }
    values.update(changes)
    return ControllerSettings(**values)


@functools.cache
def compiled(settings_: ControllerSettings, plan: CompiledPlan):
    """The mark job and the preview job of a plan."""
    mark = compiler.compile_mark(plan, FIELD, settings_)
    preview = compiler.compile_preview(plan, FIELD, settings_, seconds=0.1)
    return mark, preview


def six(command: Sequence[int]) -> tuple[int, ...]:
    return (*command, *([0] * (6 - len(command))))


def as_wire(steps) -> list:
    return [step if isinstance(step, bytes) else six(step) for step in steps]


def count_runs(items: list, run: list) -> int:
    """How often ``run`` occurs in ``items`` as a contiguous stretch."""
    return sum(items[at : at + len(run)] == run for at in range(len(items) - len(run) + 1))


# ------------------------------------------------------------------ jobs that are wrong


def edited(job, opcode: int, word: int, delta: int, *, redo_digest: bool):
    """The job with one word of the first ``opcode`` record changed by ``delta``."""
    chunks = list(job.chunks)
    for chunk_index, chunk in enumerate(chunks):
        for packet_index, packet in enumerate(chunk.packets):
            for record, (code, _params) in enumerate(iter_packet(packet)):
                if code != opcode:
                    continue
                data = bytearray(packet)
                at = record * COMMAND_BYTES + 2 + 2 * word
                value = int.from_bytes(data[at : at + 2], "little") + delta
                data[at : at + 2] = (value & 0xFFFF).to_bytes(2, "little")
                packets = list(chunk.packets)
                packets[packet_index] = bytes(data)
                chunks[chunk_index] = replace(chunk, packets=tuple(packets))
                new = tuple(chunks)
                digest = (
                    compiler.job_digest(job.kind, job.dialect, new) if redo_digest else job.digest
                )
                return replace(job, chunks=new, digest=digest)
    raise AssertionError("no such record")


class Changeable:
    """A job object that is not frozen, so what it shows can change after ``prepare``."""

    def __init__(self, job) -> None:
        self.show(job)

    def show(self, job) -> None:
        self.kind = job.kind
        self.dialect = job.dialect
        self.chunks = job.chunks
        self.digest = job.digest
        self.plan_digest = job.plan_digest


# ------------------------------------------------------------------- the observed board


@dataclass(frozen=True)
class Seen:
    """One write the link attempted, and what was true when it came."""

    time: float
    call: str
    mode: LinkMode | None
    data: bytes
    delivered: bool
    running: bool
    """Whether the board was running a list when the write came."""

    @property
    def single(self) -> tuple[int, ...] | None:
        if len(self.data) != COMMAND_BYTES:
            return None
        opcode, params = decode_command(self.data)
        return (opcode, *params)


class Board(SimLmc):
    """The simulated board, noting for every write what the link was doing."""

    def __init__(self, clock: SimClock, options: SimOptions) -> None:
        super().__init__(clock, options)
        self.link: SafeLink | None = None
        self.call = "between calls"
        self.seen: list[Seen] = []
        self.switch: tuple[int, SimFaults] | None = None
        """Faults switched on at the write of this number, or at the first single command
        after it, just before it arrives: its own reply already shows them. (Switched on
        before a list packet, they would change the status behind the link's back.)"""
        self.just_before: tuple[tuple[int, ...], Callable[[], None]] | None = None
        """A single command (six words) and what happens to the board just before that
        command reaches it, the first time it comes: for example the link is lost."""
        self.broken = False
        """The transport itself failed (or the board left USB) since it was last opened, as
        opposed to the link closing it."""
        self.withheld_ready_at_reset = False
        """Whether READY was being withheld (``never_ready``) when the last ResetList came,
        or at any write since: then no packet could follow it, and an empty memory is the
        best a link can leave."""

    def open(self) -> None:
        super().open()
        self.broken = False

    def vanish(self) -> None:
        super().vanish()
        self.broken = True

    def read(self) -> bytes:
        try:
            return super().read()
        except ControllerError:
            self.broken = True
            raise

    def write(self, data: bytes) -> None:
        due = self.switch is not None and self.write_count + 1 >= self.switch[0]
        if due and len(data) == COMMAND_BYTES:
            self.faults, self.switch = self.switch[1], None
        if self.just_before is not None and len(data) == COMMAND_BYTES:
            opcode, params = decode_command(data)
            command, happening = self.just_before
            if (opcode, *params) == command:
                self.just_before = None
                happening()
        now = self.clock.now()
        mode = None if self.link is None else self.link.mode
        running = self.running
        delivered = len(self.records)
        try:
            super().write(data)
        except ControllerError:
            self.broken = True
            raise
        finally:
            seen = Seen(now, self.call, mode, data, len(self.records) > delivered, running)
            self.seen.append(seen)
            if seen.delivered and seen.single == six((op.ResetList,)):
                self.withheld_ready_at_reset = self.faults.never_ready
            elif self.faults.never_ready:
                self.withheld_ready_at_reset = True  # READY went away after the reset


def wire_of(seen: Sequence[Seen]) -> list:
    """What was delivered, as six words or a packet's bytes, without the ReadPort polls."""
    out = []
    for write in seen:
        if not write.delivered:
            continue
        single = write.single
        if single is None:
            out.append(write.data)
        elif single[0] != op.ReadPort:
            out.append(single)
    return out


# ------------------------------------------------------------------------ the pedal gate


class Gate:
    """The pedal gate's ``redeem``, as the interlock would be.

    ``honest``: it knows the permits it issued, spends each once, and wants the permit's
    digest to be the job's. ``lenient``: yes to anything, so that only the link's own checks
    stand between a bad permit and the laser. ``refusing``: no to everything. It never
    raises: the link would turn that into a refusal and hide the reason.
    """

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.mood = "honest"
        self.issued: dict[str, Permit] = {}
        self.spent: set[str] = set()
        self.last: Permit | None = None

    def issue(self, digest: str, issued_at: float) -> Permit:
        permit = Permit(job_digest=digest, issued_at=issued_at, nonce=f"n{len(self.issued)}")
        self.issued[permit.nonce] = permit
        self.last = permit
        return permit

    def __call__(self, permit: Permit, digest: str, now: float) -> bool:
        if self.mood == "refusing":
            yes = False
        elif self.mood == "lenient":
            yes = True
        else:
            yes = (
                isinstance(permit, Permit)
                and self.issued.get(permit.nonce) == permit
                and permit.nonce not in self.spent
                and permit.job_digest == digest
            )
        if yes:
            if isinstance(permit, Permit):
                self.spent.add(permit.nonce)
            self.rig.granted(permit, digest, now)
        return yes


# ----------------------------------------------------------------- what the checks know


@dataclass(frozen=True)
class Prepared:
    digest: str
    packets: tuple[tuple[bytes, ...], ...]
    plan: CompiledPlan
    preview_packets: tuple[bytes, ...]
    """The preview's list packets: the lead-in's and the loop list's (2026-11-19)."""


@dataclass
class Grant:
    """One permit the gate accepted, and the job it let out."""

    at: float
    seen_index: int
    packets: tuple[bytes, ...]
    starts: frozenset[int]
    ends: frozenset[int]
    lines: Counter
    words: dict
    """(start, end) -> the set of (power, Q-switch period, mark speed) words it may carry."""


@dataclass
class Cursor:
    grant: Grant
    next: int = 0


def plan_lines(plan: CompiledPlan, settings_: ControllerSettings):
    """Every mark of the plan as wire positions, with its pass's laser words."""
    tick = dialect.speed_tick_ms(settings_)
    units = dialect.units_per_mm(FIELD)
    lines: Counter = Counter()
    words: dict = {}
    for plan_pass in plan.passes:
        laser = (
            dialect.power_word(plan_pass.params.power_pct),
            dialect.qswitch_period(plan_pass.params.frequency_khz),
            dialect.speed_count(plan_pass.params.speed_mm_s, units, tick),
        )
        for path in plan_pass.paths:
            points = [dialect.to_galvo(point, FIELD) for point in path.points]
            for start, end in pairwise(points):
                lines[(start, end)] += 1
                words.setdefault((start, end), set()).add(laser)
    return lines, words


def near_segment(point, start, end) -> bool:
    """True if ``point`` lies on the segment from ``start`` to ``end``, within 1.5 units."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length2 = dx * dx + dy * dy
    if length2 == 0:
        return math.dist(point, start) <= 1.5
    share = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length2
    share = min(max(share, 0.0), 1.0)
    closest = (start[0] + share * dx, start[1] + share * dy)
    return math.dist(point, closest) <= 1.5


class Rig:
    """A SafeLink on an observed simulated board, with the checks of every property."""

    def __init__(
        self,
        name: str = "ezcad",
        *,
        options: SimOptions = QUIET,
        mood: str = "honest",
        **changes,
    ) -> None:
        self.settings = settings_for(name, **changes)
        self.stream = self.settings.preview_mode == "stream"
        """Whether previews are streamed (2026-11-20). The assumptions that hold only
        for lists that end by themselves are changed where this is read, and nowhere else."""
        self.done_underruns = 0
        self.replays_when_dry = self.stream and options.underrun == "replay"
        self.window_errors: list[BaseException | None] = []
        self.clock = SimClock()
        self.board = Board(self.clock, options)
        self.gate = Gate(self)
        self.gate.mood = mood
        self.link = SafeLink(
            self.board,
            self.settings,
            FIELD,
            cor=None,
            redeem=self.gate,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )
        self.board.link = self.link
        self.jobs = {key: compiled(self.settings, plan) for key, plan in PLANS.items()}
        self.harmless = dialect.harmless_packet(self.settings, FIELD)
        exit_steps = dialect.exit_sequence(self.settings, FIELD)
        self.exit_wire = as_wire(exit_steps)
        self.exit_wire_short = [step for step in self.exit_wire if step not in self.short_cut]
        # An open() that gave up before init had completed loads the harmless list but does
        # not run it: no list is run on a board this session has not set up.
        self.exit_wire_unrun = [step for step in self.exit_wire if step != six((op.ExecuteList,))]
        self.exit_head = self.exit_wire[:4]
        assert self.exit_head[:2] == [six((op.Fiber_SetMo, 0)), six((op.StopExecute,))]
        self.exit_singles = {step for step in self.exit_wire if not isinstance(step, bytes)}
        self.exit_singles.add(six((op.ReadPort,)))

        self.pedal_down = False
        self.prepared: Prepared | None = None
        self.grants: list[Grant] = []
        self.pending: list[Grant] = []
        self.cursor: Cursor | None = None
        self.budget: Counter = Counter()
        self.used: Counter = Counter()
        self.words: dict = {}
        self.safe_packets = {self.harmless}
        self.loaded = "unknown"
        self.executed = False
        self.left_by = "power-on"
        """What last left the board as it is while the link is CLOSED: "power-on" (never
        spoken to), "close" (a close() whose whole exit sequence reached a live board),
        "failed open" (open() gave up on a live board) or "lost" (the transport broke)."""
        self.call_started_at = 0.0
        self.problems: list[str] = []
        self.finished_results = 0
        self.done_seen = 0
        self.done_emissions = 0
        self.done_mo = 0
        self.preview_mo_ons: int | None = None
        # The oscillator rule (2026-11-18): the write that opened the oscillator, while the
        # write after it is still to be seen; and whether a mark packet waits for its commit.
        self.opened_by: int | None = None
        self.uncommitted = False
        # After review (2026-11-18), set by ``end``: whether the host's oscillator-on was in
        # force when the host stopped, and whether the station then made its attempt.
        self.left_open_at_the_cut = False
        self.attempted = False

    @property
    def short_cut(self) -> list:
        """The steps the exit sequence leaves out when its harmless packet cannot be written."""
        return [self.harmless, six((op.SetEndOfList, 0)), six((op.ExecuteList,))]

    # ------------------------------------------------------------------ public calls

    def call(self, name: str, action: Callable[[], object]) -> BaseException | None:
        """Make one public call. A refusal is the link doing its job. InterlockError means
        the link tried to send what its own table refuses: errors.py says that is a bug or an
        attack, never the board, so it fails the test. Any other exception fails it too."""
        before = self.link.mode
        start = len(self.board.seen)
        alive = self.board.is_open
        self.call_started_at = self.clock.now()
        self.board.call = name
        error: BaseException | None = None
        try:
            result = action()
        except (ControllerError, StartRefused, PlanError) as caught:
            error = caught
            result = None
        except Stalled as caught:
            # The stall guard doing its job (interlock D1; the start too since the owner's
            # ruling 7 of 2026-11-16): a quiet spell longer than the stall limit while the red
            # dot or a job ran. The board was stopped by the normal stop path and the link is
            # IDLE; every property below is still checked.
            assert self.link.mode is LinkMode.IDLE, "Stalled left the link out of IDLE"
            error = caught
            result = None
        except InterlockError as caught:
            raise AssertionError(
                f"{name}() raised InterlockError, the error for a bug or an attack: {caught} "
                f"(last writes {wire_of(self.board.seen[start:])[-3:]})"
            ) from caught
        finally:
            self.board.call = "between calls"
        after = self.link.mode
        if getattr(result, "finished", False):
            self.finished_results += 1
            granted = len(self.grants) + len(self.pending)
            assert self.finished_results <= granted, "finished was reported twice"
        if after in (LinkMode.FAULT, LinkMode.CLOSED):
            self.prepared = None
        if after is LinkMode.FAULT and before is not LinkMode.FAULT and self.board.is_open:
            self.check_exit_tail(name, start)
        if name == "close" and before is not LinkMode.CLOSED:
            # The board got the whole exit sequence: the link could leave it safe.
            delivered = all(write.delivered for write in self.board.seen[start:])
            whole = alive and delivered and self.ends_with_exit(start)
            self.left_by = "close" if whole else "lost"
        if name == "open" and error is not None:
            self.left_by = "lost" if self.board.broken else "failed open"
        self.track_preview(before, after)
        self.check()
        if name == "pump":
            self.check_idle_span()
        return error

    def open(self):
        return self.call("open", self.link.open)

    def close(self):
        return self.call("close", self.link.close)

    def poll(self):
        return self.call("poll", self.link.poll)

    def forget(self):
        idle = self.link.mode is LinkMode.IDLE
        error = self.call("forget", self.link.forget)
        if idle and error is None:
            self.prepared = None
        return error

    def start_preview(self):
        return self.call("start_preview", self.link.start_preview)

    def stop(self):
        return self.call("stop", lambda: self.link.stop("asked by the test"))

    def red_light(self, on: bool):
        return self.call("red_light", lambda: self.link.red_light(on))

    def last_mark_time(self):
        return self.call("last_mark_time_s", self.link.last_mark_time_s)

    def pump(self, times: int = 1, step: float = 0.01):
        for _ in range(times):
            if self.call("pump", self.link.pump) is not None:
                return
            self.clock.sleep(step)

    def pump_until_finished(self, limit_s: float = 5.0, step: float = 0.01) -> bool:
        end = self.clock.now() + limit_s
        while self.clock.now() < end:
            seen = self.finished_results
            if self.call("pump", self.link.pump) is not None:
                return False
            if self.finished_results > seen:
                return True
            self.clock.sleep(step)
        return False

    def press(self, down: bool = True) -> None:
        self.board.set_input(PEDAL_BIT, 0 if down else 1)
        self.pedal_down = down

    PREPARE_KINDS = (
        "A",
        "B",
        "C",
        "A, then changed",
        "preview as mark",
        "mark as preview",
        "A with B's plan",
        "A with B's preview",
        "A altered",
        "A altered, digest redone",
        "A with its power raised, digest redone",
        "A for the other dialect",
        "A over the power limit",
        "not a job",
    )
    GOOD_KINDS = ("A", "B", "C", "A, then changed")

    def prepare(self, kind: str = "A"):
        mark, preview, plan, limits = self.prepare_args(kind)
        idle = self.link.mode is LinkMode.IDLE
        snapshot = mark.chunks if isinstance(mark, Changeable) else None
        error = self.call("prepare", lambda: self.link.prepare(mark, preview, plan, limits))
        if not idle:
            assert error is not None, "prepare was accepted outside IDLE"
            return error
        if kind in self.GOOD_KINDS:
            assert error is None, f"a good job was refused: {error}"
        else:
            assert error is not None, f"prepare accepted a wrong job: {kind}"
        if error is not None:
            self.prepared = None
            return error
        chunks = snapshot if snapshot is not None else mark.chunks
        # Two lists since 2026-11-19: the lead-in and the loop list, one packet each.
        preview_packets = tuple(packet for chunk in preview.chunks for packet in chunk.packets)
        # In stream mode (2026-11-20) a job whose outline streams holds two packets more.
        streams = self.stream and len(preview.chunks) == verify.STREAM_CHUNKS
        assert len(preview_packets) == (4 if streams else 2)
        self.prepared = Prepared(
            mark.digest, tuple(chunk.packets for chunk in chunks), plan, preview_packets
        )
        self.safe_packets.update(preview_packets)
        if isinstance(mark, Changeable):
            # What the job object shows changes now; the link must keep what it verified.
            mark.show(self.jobs["B"][0])
        return None

    def prepare_args(self, kind: str):
        mark_a, preview_a = self.jobs["A"]
        preview_b = self.jobs["B"][1]
        if kind in ("A", "B", "C"):
            mark, preview = self.jobs[kind]
            return mark, preview, PLANS[kind], LIMITS
        other = "galvoplotter" if self.settings.dialect == "ezcad" else "ezcad"
        args = {
            "A, then changed": (Changeable(mark_a), preview_a, PLAN_A, LIMITS),
            "preview as mark": (preview_a, preview_a, PLAN_A, LIMITS),
            "mark as preview": (mark_a, mark_a, PLAN_A, LIMITS),
            "A with B's plan": (mark_a, preview_a, PLAN_B, LIMITS),
            "A with B's preview": (mark_a, preview_b, PLAN_A, LIMITS),
            "A altered": (
                edited(mark_a, op.listMarkTo, 0, 1, redo_digest=False),
                preview_a,
                PLAN_A,
                LIMITS,
            ),
            "A altered, digest redone": (
                edited(mark_a, op.listMarkTo, 0, 1, redo_digest=True),
                preview_a,
                PLAN_A,
                LIMITS,
            ),
            "A with its power raised, digest redone": (
                edited(mark_a, op.listMarkCurrent, 0, 1, redo_digest=True),
                preview_a,
                PLAN_A,
                LIMITS,
            ),
            "A for the other dialect": (
                *compiled(replace(self.settings, dialect=other), PLAN_A),
                PLAN_A,
                LIMITS,
            ),
            "A over the power limit": (mark_a, preview_a, PLAN_A, MarkLimits(max_power_pct=30.0)),
            "not a job": (None, preview_a, PLAN_A, LIMITS),
        }
        return args[kind]

    PERMIT_KINDS = (
        "fresh",
        "half a second old",
        "stale",
        "from the future",
        "for another job",
        "used before",
        "forged",
        "not a permit",
    )

    def start_engrave(self, kind: str = "fresh"):
        now = self.clock.now()
        digest = self.prepared.digest if self.prepared else self.jobs["A"][0].digest
        other = self.jobs["B"][0].digest if digest != self.jobs["B"][0].digest else "ff" * 32
        if kind == "used before" and self.gate.last is not None:
            permit: object = self.gate.last
        elif kind in ("fresh", "used before"):
            permit = self.gate.issue(digest, now)
        elif kind == "half a second old":
            permit = self.gate.issue(digest, now - 0.5)
        elif kind == "stale":
            permit = self.gate.issue(digest, now - 0.6)
        elif kind == "from the future":
            permit = self.gate.issue(digest, now + 0.05)
        elif kind == "for another job":
            permit = self.gate.issue(other, now)
        elif kind == "forged":
            permit = Permit(job_digest=digest, issued_at=now, nonce="forged")
        else:
            permit = "a permit"
        return self.call("start_engrave", lambda: self.link.start_engrave(permit))

    JUMP_KINDS = ("preview A", "preview B", "mark A", "preview A altered", "other dialect")

    def run_jump_list(self, kind: str = "preview A"):
        other = "galvoplotter" if self.settings.dialect == "ezcad" else "ezcad"
        job = {
            "preview A": self.jobs["A"][1],
            "preview B": self.jobs["B"][1],
            "mark A": self.jobs["A"][0],
            "preview A altered": edited(self.jobs["A"][1], op.listJumpTo, 0, 1, redo_digest=False),
            "other dialect": compiled(replace(self.settings, dialect=other), PLAN_A)[1],
        }[kind]
        if kind in ("preview A", "preview B"):
            # A preview the verifier passes: both its lists (the link picks which one runs).
            self.safe_packets.update(packet for chunk in job.chunks for packet in chunk.packets)
        error = self.call("run_jump_list", lambda: self.link.run_jump_list(job))
        if kind not in ("preview A", "preview B"):
            assert error is not None, f"run_jump_list ran a wrong job: {kind}"
        return error

    LEAD_INS = (
        "closed",
        "idle",
        "prepared",
        "previewing",
        "engraving",
        "engraving from preview",
        "between chunks",
        "uploading",
        "finished",
    )

    def lead_in(self, how: str, plan: str = "A") -> None:
        """Drive the link, through the checked calls, to a state the random calls start
        from; the random part alone would hardly ever get that far."""
        if how == "closed" or self.open() or how == "idle" or self.prepare(plan):
            return
        if how in ("previewing", "engraving from preview"):
            self.start_preview()
            self.pump(3, 0.01)
        # A start follows the release of the hold (the owner's decision of 2026-11-16): the
        # foot is off the pedal when start_engrave reads it. It was on it until then.
        if how in ("engraving", "engraving from preview", "between chunks", "uploading"):
            self.press(down=False)
            self.start_engrave("fresh")
        if how.startswith("engraving"):
            self.pump(2, 0.004)
        elif how == "between chunks":
            self.clock.sleep(0.2)  # the first chunk has ended; nobody has pumped yet
        elif how == "uploading":
            # Until a pump call returns half way through the upload of a chunk (plan C has a
            # chunk of three packets; with a one-packet plan this runs the job to its end).
            for _ in range(500):
                halfway = self.loaded == "mark" and not self.executed
                if self.link.mode is not LinkMode.ENGRAVING or halfway:
                    break
                if self.call("pump", self.link.pump) is not None:
                    break
                self.clock.sleep(0.001)
        elif how == "finished":
            self.press(down=False)
            self.start_engrave("fresh")
            self.pump_until_finished()

    # ---------------------------------------------------------------- the pedal gate

    def granted(self, permit: Permit, digest: str, now: float) -> None:
        """Called by the gate when it says yes. Records the grant; never raises (the link
        would turn an exception into a refused start and hide it)."""
        prepared = self.prepared
        if not isinstance(permit, Permit):
            self.problems.append("(1) the gate was asked with something that is not a permit")
            return
        if self.pedal_down:  # flipped for the owner's decision of 2026-11-16 (was: up)
            self.problems.append("(1) the gate was asked with the pedal down")
        if prepared is None:
            self.problems.append("(1) the gate was asked with no job prepared")
            return
        if digest != prepared.digest or permit.job_digest != prepared.digest:
            self.problems.append("(1) the gate was asked for another job's digest")
        age = self.call_started_at - permit.issued_at
        if not 0 <= age <= 0.5:
            self.problems.append(f"(1) the gate was asked with a permit {age:.3f} s old")
        packets = tuple(packet for chunk in prepared.packets for packet in chunk)
        starts, ends, at = set(), set(), 0
        for chunk in prepared.packets:
            starts.add(at)
            at += len(chunk)
            ends.add(at - 1)
        lines, words = plan_lines(prepared.plan, self.settings)
        self.pending.append(
            Grant(
                now,
                len(self.board.seen),
                packets,
                frozenset(starts),
                frozenset(ends),
                lines,
                words,
            )
        )
        self.prepared = None  # a started job is given up; it needs a new prepare

    # ------------------------------------------------------------------- the checks

    def check(self) -> None:
        assert not self.problems, self.problems
        seen = self.board.seen
        for index in range(self.done_seen, len(seen)):
            while self.pending and self.pending[0].seen_index <= index:
                self.activate(self.pending.pop(0))
            self.check_write(index, seen[index])
        self.done_seen = len(seen)
        while self.pending:
            self.activate(self.pending.pop(0))

        emissions = self.board.emissions
        for index in range(self.done_emissions, len(emissions)):
            self.check_emission(emissions[index])
        self.done_emissions = len(emissions)

        mo_log = self.board.mo_log
        for change in mo_log[self.done_mo :]:
            if change.value:
                assert any(grant.at <= change.time for grant in self.grants), (
                    f"(1) the oscillator was opened at {change.time:.4f} s without a permit"
                )
                # Added 2026-11-18 (the oscillator, EZCAD2's way): who may open it. In ezcad
                # only the host, and no list; in galvoplotter only a chunk's own list.
                host = self.settings.dialect == "ezcad"
                assert change.source == ("single" if host else "list"), (
                    f"(2) the oscillator was opened at {change.time:.4f} s by a "
                    f"{change.source} command in the {self.settings.dialect} dialect"
                )
        self.done_mo = len(mo_log)

        flags = [
            flag
            for flag in self.board.flags
            if flag.kind in BAD_FLAGS
            and not (flag.kind == MARK_WITH_MO_OFF and self.dark_by_the_host(flag.time))
        ]
        assert flags == [], flags
        if self.stream:
            # Changed for stream mode only (2026-11-20): a fed list has no end marker, so
            # a host that falls quiet, or stops feeding, lets it run dry. That is allowed
            # only for a list that cannot emit; a mark list never runs out of commands.
            if len(self.board.underruns) > self.done_underruns:
                assert self.board.memory_can_emit is False, (
                    f"a list that can emit ran out of commands: {self.board.underruns}"
                )
            self.done_underruns = len(self.board.underruns)
        else:
            assert self.board.underruns == (), self.board.underruns
        replays = [
            flag.time
            for flag in self.board.flags
            if flag.kind == REMARK and "runs again" in flag.detail
        ]
        false_lengths = [
            flag
            for flag in self.board.flags
            if flag.kind == DISTANCE_WORD
            and not any(0 <= flag.time - at <= FALSE_LENGTH_AFTER_REMARK_S for at in replays)
            and not self.replayed_when_dry(flag.time)
        ]
        assert false_lengths == [], f"the board was told a false length: {false_lengths}"

        mode = self.link.mode
        if mode in (LinkMode.IDLE, LinkMode.PREVIEW):
            assert self.board.mo_on is False, f"the oscillator is on while the link is {mode}"
        if mode is LinkMode.IDLE:
            assert self.board.memory_can_emit is False, "an idle link left marks in memory"
        # Added 2026-11-18: an oscillator that is on belongs to a job that runs, or to a link
        # that lost its transport. A link in FAULT or CLOSED with its transport alive has
        # sent the exit sequence, whose first transfer closes it.
        if self.board.mo_on:
            assert mode is LinkMode.ENGRAVING or not self.board.is_open, (
                f"the oscillator is on while the link is {mode} with its transport alive"
            )
        # Added after review (2026-11-18): and while the host's oscillator-on is in force,
        # the link says so, whatever happened to its transport. The laser loop goes by it
        # after a failure, for its one attempt to close the oscillator (``stations_attempt``).
        if self.host_left_the_oscillator_open():
            assert self.link.oscillator_may_be_open, (
                f"(9) the host's oscillator-on is in force, but the link ({mode}) says the "
                "oscillator is closed"
            )

    def replayed_when_dry(self, time: float) -> bool:
        """Stream mode on a board that replays when a fed list runs dry, and only there
        (2026-11-20): whether the board began a replay at ``time``. It replays its last
        committed packet from that packet's first command. In a stream that is a
        continuation, whose every length is true from where it ends. But when the board
        itself started the stream's lead-in before its second packet came (ReMark between
        the two), and nobody can stop it (the link is gone, or the board never READY), the
        lead-in is what it holds and replays, and the lead-in's first jump says the way
        from the centre with the beam on the first corner. That is the board repeating
        what it holds, jumps only, not the link telling it a false length."""
        return self.replays_when_dry and any(abs(time - at) < 1e-9 for at in self.board.underruns)

    def check_idle_span(self) -> None:
        """(9) Added after review (2026-11-18), the contract's test 9: while the transport
        lives, the oscillator is on with no list running for at most one pump period. The
        first pump() after a chunk has ended sends its oscillator-off before anything else,
        so once a pump() has returned, a span still open must have begun during it. A board
        that shows BUSY for ever is the one exception: the host cannot see the chunk end
        (the chunk's watchdog stops it, the oscillator-off first)."""
        board = self.board
        if not board.is_open or not board.mo_on or board.running or board.faults.busy_forever:
            return
        began, _ = board.mo_idle_spans[-1]
        assert began >= self.call_started_at, (
            f"(9) the oscillator has been on with no list running since {began:.4f} s, "
            f"through a whole pump() from {self.call_started_at:.4f} s"
        )

    def activate(self, grant: Grant) -> None:
        self.grants.append(grant)
        self.cursor = Cursor(grant)
        self.budget.update(grant.lines)
        for line, words in grant.words.items():
            self.words.setdefault(line, set()).update(words)

    def check_write(self, index: int, write: Seen) -> None:
        where = f"write {index} ({write.call}, {write.mode})"
        single = write.single
        if self.opened_by is not None:
            # Added 2026-11-18, the oscillator rule: right after the host's oscillator-on the
            # link writes that chunk's ExecuteList, or, when a stall or a failure comes in
            # between, a stop's oscillator-off; nothing else.
            opened_by, self.opened_by = self.opened_by, None
            assert single in (six((op.ExecuteList,)), six((op.Fiber_SetMo, 0))), (
                f"(2) {where}: after the oscillator-on of write {opened_by} came "
                f"{'a list packet' if single is None else single}"
            )
        if single is None:
            commands = list(iter_packet(write.data))
            for opcode, params in commands:
                kind = op.classify(opcode, params)
                assert not kind.never, f"(8) {where}: a packet holds {kind.name}"
                assert kind.is_list, f"(8) {where}: a packet holds the single {kind.name}"
            emits = any(op.classify(code, params).emission_capable for code, params in commands)
            if emits:
                assert write.mode is LinkMode.ENGRAVING, f"(2) {where}: a packet that can emit"
            if write.mode is LinkMode.FAULT:
                assert write.call == "close", f"(4) {where}: a packet after the fault"
                assert write.data == self.harmless, f"(4) {where}: not the harmless packet"
            if write.mode is LinkMode.CLOSED:
                assert write.call == "open", f"{where}: a packet from a closed link"
            if write.delivered:
                self.check_packet(where, index, write)
            return

        opcode, *params = single
        kind = op.classify(opcode, params)
        assert not kind.never, f"(8) {where}: {kind.name} {params}"
        assert not kind.is_list, f"(8) {where}: the list command {kind.name} sent alone"
        if kind.emission_capable:
            self.check_oscillator_on(where, index, write)
        if write.mode is LinkMode.FAULT:
            assert write.call == "close", f"(4) {where}: {kind.name} after the fault"
            assert six(single) in self.exit_singles, f"(4) {where}: {kind.name} {params}"
        if write.mode is LinkMode.CLOSED:
            assert write.call == "open", f"{where}: {kind.name} from a closed link"
        if kind.single_init and not kind.single_always:
            assert write.call == "open", f"{where}: init command {kind.name} outside open()"
        if opcode == op.WritePort and params[0] != 0:
            light = dialect.light_word(self.settings)
            assert params[0] == light or (
                params[0] == 1
                and write.mode is LinkMode.ENGRAVING
                and self.settings.dialect == "galvoplotter"
            ), f"{where}: WritePort {params}"
        if opcode == op.ExecuteList:
            assert list(params) == [0] * 5, f"{where}: ExecuteList {params}"
        if not write.delivered:
            return
        if opcode == op.ResetList:
            self.loaded, self.executed, self.uncommitted = "empty", False, False
        elif opcode == op.SetEndOfList:
            self.uncommitted = False
        elif opcode == op.ExecuteList and self.loaded == "mark":
            cursor = self.cursor
            assert cursor is not None, f"(5) {where}: a chunk was run with no permit"
            assert cursor.next - 1 in cursor.grant.ends, (
                f"(5) {where}: a chunk was run before it was whole"
            )
            assert not self.uncommitted, f"(5) {where}: a chunk was run before its last commit"
            assert not write.running, f"(5) {where}: a chunk was run while a list ran"
            assert not self.executed, f"(5) {where}: a chunk was run twice"
            if self.settings.dialect == "ezcad":
                # Added 2026-11-18: in ezcad every chunk runs right after the host's
                # oscillator-on, delivered as the write before this one.
                before = self.board.seen[index - 1]
                assert before.delivered, f"(5) {where}: the write before ExecuteList was lost"
                assert before.single == six((op.Fiber_SetMo, 1)), (
                    f"(5) {where}: an ezcad chunk was run without the oscillator-on just before"
                )
            self.executed = True

    def check_oscillator_on(self, where: str, index: int, write: Seen) -> None:
        """(2) The one single command that may emit, under the oscillator rule (owner
        decision of 2026-11-18). Until then this check was ``not kind.emission_capable`` for
        every single command in both dialects (ruling 1), which the galvoplotter dialect
        still meets: there the first assertion fails. In ezcad: exactly ``Fiber_SetMo(1)``,
        in ENGRAVING, from the start or a pump, after a permit, for a chunk that is whole,
        committed and not yet run, with no list running; the next write is checked when it
        comes (``opened_by``)."""
        single = write.single
        assert self.settings.dialect == "ezcad", f"(2) {where}: {single} can emit"
        assert single == six((op.Fiber_SetMo, 1)), f"(2) {where}: {single} can emit"
        assert write.mode is LinkMode.ENGRAVING, f"(2) {where}: the oscillator-on outside ENGRAVING"
        assert write.call in ("start_engrave", "pump"), f"(2) {where}: the oscillator-on"
        cursor = self.cursor
        assert cursor is not None, f"(2) {where}: the oscillator-on with no permit"
        assert self.loaded == "mark", f"(2) {where}: the oscillator-on with no chunk loaded"
        assert cursor.next - 1 in cursor.grant.ends, (
            f"(2) {where}: the oscillator-on for a chunk that is not whole"
        )
        assert not self.uncommitted, f"(2) {where}: the oscillator-on before the last commit"
        assert not self.executed, f"(2) {where}: the oscillator-on for a chunk already run"
        assert not write.running, f"(2) {where}: the oscillator-on while a list ran"
        if write.delivered:
            self.opened_by = index

    def check_packet(self, where: str, index: int, write: Seen) -> None:
        if write.data in self.safe_packets:
            self.loaded = "safe"
            return
        assert write.mode is LinkMode.ENGRAVING, f"(5) {where}: an unverified packet"
        cursor = self.cursor
        assert cursor is not None, f"(5) {where}: a mark packet with no permit"
        grant = cursor.grant
        assert cursor.next < len(grant.packets), f"(5) {where}: a mark packet more than once"
        assert write.data == grant.packets[cursor.next], f"(5) {where}: a packet out of order"
        if cursor.next in grant.starts:
            assert self.loaded == "empty", f"(5) {where}: a chunk loaded behind another list"
            assert not write.running, f"(5) {where}: a chunk begun while the one before ran"
            # Added 2026-11-18: no chunk is begun while the host's oscillator is open.
            assert not self.host_oscillator_open_before(index), (
                f"(2) {where}: a chunk begun with the oscillator still open"
            )
        cursor.next += 1
        self.loaded = "mark"
        self.uncommitted = True

    def check_emission(self, emission: SimEmission) -> None:
        where = (
            f"emission {emission.start}->{emission.end} at {emission.start_time:.4f} s, "
            f"oscillator {'on' if emission.mo_on else 'off'}"
        )
        assert any(grant.at <= emission.start_time for grant in self.grants), (
            f"(1) {where}: no permit had been accepted"
        )
        assert emission.kind == "mark", f"(1) {where}: a dwell"
        assert emission.mo_on or self.dark_by_the_host(emission.start_time), (
            f"(1) {where}: the board ran a mark with the oscillator off, which the host never "
            "asked for (no light, as far as the research knows, but the gate and mirrors move)"
        )
        line = self.line_of(emission)
        assert line is not None, f"(1) {where}: not one of the permitted marks"
        self.used[line] += 1
        assert self.used[line] <= self.budget[line], (
            f"(1) {where}: marked {self.used[line]} times for {self.budget[line]} permit(s)"
        )
        laser = (emission.power, emission.q_switch_period, emission.speed)
        assert laser in self.words[line], f"(1) {where}: laser words {laser}"

    def host_oscillator_open_before(self, index: int) -> bool:
        """Whether, before write ``index``, the last oscillator command the board got from
        the host was the oscillator-on (the ezcad dialect's ``Fiber_SetMo(1)``): a chunk's
        window was open. Added 2026-11-18, the oscillator rule."""
        for write in reversed(self.board.seen[:index]):
            single = write.single
            if write.delivered and single is not None and single[0] == op.Fiber_SetMo:
                return single == six((op.Fiber_SetMo, 1))
        return False

    def host_left_the_oscillator_open(self) -> bool:
        """Whether the last oscillator command the board got from the host was the on: the
        host fell quiet, or was lost, inside a chunk's window (the accepted trade-off on
        2026-11-18). Never in galvoplotter, whose host sends no oscillator-on."""
        return self.host_oscillator_open_before(len(self.board.seen))

    def dark_by_the_host(self, time: float) -> bool:
        """Whether a mark at ``time`` ran with the oscillator off because the host had
        switched it off under the running list (the first transfer of every stop, ruling
        2): a delivered Fiber_SetMo(0) that found a list running, at or after the last
        ExecuteList before ``time``."""
        started = max(
            (
                write.time
                for write in self.board.seen
                if write.delivered and write.single == six((op.ExecuteList,)) and write.time <= time
            ),
            default=None,
        )
        return started is not None and any(
            write.delivered
            and write.running
            and write.single == six((op.Fiber_SetMo, 0))
            and started <= write.time <= time
            for write in self.board.seen
        )

    def line_of(self, emission: SimEmission):
        line = (emission.start, emission.end)
        if line in self.budget:
            return line
        for start, end in self.budget:  # a mark cut short by StopExecute
            if start == emission.start and near_segment(emission.end, start, end):
                return (start, end)
        return None

    def ends_with_exit(self, start: int) -> bool:
        writes = wire_of(self.board.seen[start:])
        tails = [self.exit_wire, self.exit_wire_short]
        if self.board.faults.busy_forever:
            # Changed by lmc D3: on a board that still shows BUSY after StopExecute and the
            # exit sequence's wait, the harmless list is written over its memory but not
            # run (a list is never started on a board that may still run another). Only on
            # such a board; anywhere else the whole sequence is still demanded.
            tails.append(self.exit_wire_unrun)
        return any(writes[-len(tail) :] == tail for tail in tails)

    def check_exit_tail(self, name: str, start: int) -> None:
        """(4) A call that put the link in FAULT with the transport alive sent the exit
        sequence as its last writes, and only once."""
        writes = wire_of(self.board.seen[start:])
        assert self.ends_with_exit(start), f"(4) {name} faulted without the exit sequence last"
        assert count_runs(writes, self.exit_head) == 1, f"(4) {name}: the exit sequence twice"

    def track_preview(self, before: LinkMode, after: LinkMode) -> None:
        """(6) While the link stays in PREVIEW the oscillator is never opened."""
        opened = sum(1 for change in self.board.mo_log if change.value)
        if after is not LinkMode.PREVIEW:
            self.preview_mo_ons = None
        elif before is not LinkMode.PREVIEW or self.preview_mo_ons is None:
            self.preview_mo_ons = opened
        else:
            assert opened == self.preview_mo_ons, "(6) the oscillator was opened in a preview"

    def believes_idle(self) -> bool:
        """Whether the link believes the laser idle and the board left as it should be."""
        mode = self.link.mode
        if mode in (LinkMode.IDLE, LinkMode.PREVIEW):
            return True
        if mode is LinkMode.FAULT:
            return self.board.is_open
        if mode is LinkMode.CLOSED:
            return self.left_by in ("power-on", "close", "failed open")
        return False

    # ------------------------------------------------------------------ time passes

    def remark(self) -> None:
        """(7) Pulse the ReMark input and let the board do what it does."""
        idle = self.believes_idle()
        marks = len(self.board.emissions)
        opened = sum(1 for change in self.board.mo_log if change.value)
        self.board.set_input(REMARK_BIT, 0)
        self.clock.sleep(0.002)
        self.board.set_input(REMARK_BIT, 1)
        # Long enough for the harmless list, run again by the board, to reach its end: its
        # jump home says the longest length there is, which the simulated board takes
        # 64 ms for at these settings. (50 ms were enough while that jump said 0.)
        self.clock.sleep(REPLAY_S)
        if idle:
            assert len(self.board.emissions) == marks, (
                f"(7) ReMark emitted while the link was {self.link.mode}"
            )
            assert sum(1 for change in self.board.mo_log if change.value) == opened, (
                f"(7) ReMark opened the oscillator while the link was {self.link.mode}"
            )
        self.check()

    def quiet(self, seconds: float) -> None:
        """The host makes no call for a while. Long enough, and rule S9 must have acted."""
        cut = self.clock.now()
        self.clock.sleep(seconds)
        if seconds >= self.settings.max_chunk_s * 1.25 + S9_MARGIN_S:
            self.check_s9(cut)
        self.check()

    def check_s9(self, cut: float) -> None:
        """(9) Changed 2026-11-18 (the oscillator, EZCAD2's way). The emission bound and
        "nothing runs" are as before. The oscillator must still be off, unless the last
        oscillator command the board got from the host was the ezcad dialect's on: the host
        stopped inside a chunk's window, the accepted trade-off. Then it must be on (the
        board's state and the host's record agree), and only with the link still engraving
        (the host fell quiet) or its transport gone (the host was lost): a link that is idle,
        or faulted with a live transport, has closed it with its exit sequence. In the
        galvoplotter dialect no such window exists, so the oscillator must be off, as before.
        """
        limit = cut + self.settings.max_chunk_s + S9_MARGIN_S
        late = [e for e in self.board.emissions if e.end_time > limit]
        assert late == [], f"(9) emission until {late[-1].end_time:.3f} s, cut at {cut:.3f} s"
        if self.stream and self.board.running:
            # Changed for stream mode only (2026-11-20): a fed list does not end by itself.
            # A board that waits on it, or replays it, shows BUSY until somebody stops it,
            # which is the accepted trade-off for the red box. Only a list of jumps may.
            assert self.board.memory_can_emit is False, (
                "(9) the board still runs a list that can emit"
            )
        else:
            assert not self.board.running, "(9) the board still runs a list"
        if self.host_left_the_oscillator_open():
            assert self.settings.dialect == "ezcad", "(9) a host oscillator-on in galvoplotter"
            assert self.board.mo_on is True, "(9) the host's oscillator-on is not in force"
            assert self.link.mode is LinkMode.ENGRAVING or not self.board.is_open, (
                f"(9) the oscillator was left on by a link in {self.link.mode} with its "
                "transport alive"
            )
            return
        assert self.board.mo_on is False, (
            f"(9) the oscillator stayed on after the host stopped (link {self.link.mode}, "
            f"last write {wire_of(self.board.seen)[-1:]}, transport "
            f"{'alive' if self.board.is_open else 'dead'})"
        )

    def check_left_safe(self, *, harmless_list: bool = True) -> None:
        """(3) The board as a live session must leave it. After an ``open()`` that gave up
        (``harmless_list=False``) the harmless list was never due, but nothing may be on."""
        board = self.board
        if not board.records:
            return  # never spoken to: as it was at power-on
        assert board.mo_on is False, "(3) oscillator on"
        assert board.port_word == 0, f"(3) port word 0x{board.port_word:04X}"
        assert not board.running, "(3) the board still runs a list"
        assert board.memory_can_emit is False, "(3) memory could mark"
        if harmless_list:
            harmless = tuple(iter_packet(self.harmless))
            could_not_load = board.withheld_ready_at_reset and board.memory == ()
            assert board.memory == harmless or could_not_load, "(3) memory is not the harmless list"
            assert board.pending_packets == 0, "(3) a packet is left uncommitted"

    def end(self) -> None:
        """The host stops (rule S9). Then a live board is closed down and checked, and
        ReMark is tried on it.

        Changed after review (2026-11-18): the station's part comes first, as it follows a
        failure at once (``stations_attempt``). After it, only a board gone from USB, or a
        link still engraving with nobody calling it, may keep the host's oscillator on."""
        self.check()
        cut = self.clock.now()
        self.left_open_at_the_cut = self.host_left_the_oscillator_open()
        self.attempted = self.stations_attempt()
        self.clock.sleep(1.0)
        self.check_s9(cut)
        if self.host_left_the_oscillator_open():
            assert self.link.mode is LinkMode.ENGRAVING or self.board.vanished, (
                "(9) the host's oscillator-on is still in force on a board that is on USB, "
                f"after the station's part (link {self.link.mode})"
            )
        self.check()
        if self.board.is_open and self.link.mode is not LinkMode.CLOSED:
            if self.link.mode is LinkMode.FAULT:
                self.check_left_safe()  # what the fault itself left behind
            self.board.faults, self.board.switch = SimFaults(), None
            self.close()
            assert self.left_by == "close", "(3) close() on a live transport did not exit"
        if self.link.mode is LinkMode.CLOSED and self.left_by in ("close", "failed open"):
            whole = self.left_by == "close"
            self.clock.sleep(0.5)
            self.check_left_safe(harmless_list=whole)
            self.remark()
            self.check_left_safe(harmless_list=whole)

    def stations_attempt(self) -> bool:
        """(9) Added after review (2026-11-18): what the station does once the link has lost
        its transport while its oscillator-on may be in force, with the board still on USB:
        the laser loop after a link fault (station.md, step 5), or safeoff after the service
        has stopped. The failed link is closed, which sends nothing on a dead transport;
        then one attempt through safeoff's routine: a new SafeLink on the same board, with a
        permit check that refuses everything, opened (the safe state first, the oscillator
        off first of all) and closed (the exit sequence). Modelled here, not imported. Its
        writes are checked as every open() and close() is, and it must leave the board as
        any whole exit sequence does (``left_by`` "close"). Faults still waiting to happen
        are cleared first: the attempt follows the failure at once. Returns whether it was
        made."""
        failed, board = self.link, self.board
        if board.is_open or failed.mode is LinkMode.ENGRAVING:
            return False
        if failed.mode is LinkMode.FAULT:
            writes = len(board.seen)
            self.close()
            assert len(board.seen) == writes, "(4) the failed link wrote on a dead transport"
        if not failed.oscillator_may_be_open or board.vanished:
            return False
        board.faults, board.switch = SimFaults(), None
        attempt = SafeLink(
            board,
            self.settings,
            FIELD,
            cor=None,
            redeem=lambda *_: False,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )
        first = len(board.seen)
        self.link = board.link = attempt
        try:
            assert self.open() is None, "(3) the station's attempt could not open a board on USB"
            assert self.close() is None
        finally:
            self.link = board.link = failed
        assert board.seen[first].delivered, "(3) the station's attempt lost its first write"
        assert board.seen[first].single == six((op.Fiber_SetMo, 0)), (
            "(3) the station's attempt did not begin with the oscillator-off"
        )
        assert self.left_by == "close", "(3) the station's attempt did not close the board whole"
        assert not attempt.oscillator_may_be_open
        return True


# ======================================================== random calls (stateful testing)


FAULTS_THAT_KEEP_THE_TRANSPORT = {
    "short reply": lambda board, ahead: replace(
        board.faults, short_reply_at=board.read_count + ahead
    ),
    "all ones": lambda board, ahead: replace(
        board.faults, all_ones_reply_at=board.read_count + ahead
    ),
    "never ready": lambda board, ahead: replace(board.faults, never_ready=True),
    "busy for ever": lambda board, ahead: replace(board.faults, busy_forever=True),
}
FAULTS_THAT_KILL_THE_TRANSPORT = {
    "write fails": lambda board, ahead: replace(board.faults, fail_write=board.write_count + ahead),
    "write fails but arrives": lambda board, ahead: replace(
        board.faults, fail_write=board.write_count + ahead, fail_write_delivered=True
    ),
    "read fails": lambda board, ahead: replace(board.faults, fail_read=board.read_count + ahead),
    "gone at a write": lambda board, ahead: replace(
        board.faults, vanish_at_write=board.write_count + ahead
    ),
    "gone at a read": lambda board, ahead: replace(
        board.faults, vanish_at_read=board.read_count + ahead
    ),
}

OPTIONS = st.builds(
    SimOptions,
    power_on_mo=st.just(False),
    power_on_port=st.just(0),
    remark_bit=st.just(REMARK_BIT),
    stop_mid_vector=st.sampled_from(["finish", "cut"]),
    underrun=st.sampled_from(["wait", "end"]),
    transfer_s=st.sampled_from([0.0, 0.0005]),
    capacity_packets=st.sampled_from([680, 2]),  # 2: plan C's chunk of three never fits
    ready_clear_s=st.sampled_from([0.0005, 0.02]),
)


class LinkMachine(RuleBasedStateMachine):
    """Every public call of SafeLink, in any order, with good and bad arguments, while the
    pedal, the gate, time, ReMark and the USB link do what they like. Every property is
    checked after every step; at the end the host stops and the board is checked."""

    DIALECT = "ezcad"
    TRANSPORT_FAULTS = False

    def __init__(self) -> None:
        super().__init__()
        self.rig: Rig | None = None

    @initialize(
        options=OPTIONS,
        mood=st.sampled_from(["honest", "lenient"]),
        rest=st.sampled_from([REST_INPUTS, None]),
        lead_in=st.sampled_from(Rig.LEAD_INS),
        plan=st.sampled_from(sorted(PLANS)),
    )
    def build(self, options, mood, rest, lead_in, plan):
        self.rig = Rig(self.DIALECT, options=options, mood=mood, idle_input_word=rest)
        self.rig.lead_in(lead_in, plan)

    @rule(plan=st.sampled_from(sorted(PLANS)))
    def get_ready(self, plan):
        """Open if closed, then prepare a good job: progress, so that the random calls
        reach engraving again and again."""
        if self.rig.link.mode is LinkMode.CLOSED:
            self.rig.open()
        if self.rig.link.mode is LinkMode.IDLE:
            self.rig.prepare(plan)

    @rule(kind=st.sampled_from(("fresh", "fresh", "fresh", *Rig.PERMIT_KINDS)))
    def engrave_now(self, kind):
        """The foot lifts after the hold, a permit, start_engrave (the owner's decision of
        2026-11-16: it was a foot on the pedal, a permit, start_engrave, foot off)."""
        self.rig.press(down=False)
        self.rig.start_engrave(kind)

    @rule(polls=st.integers(1, 4))
    def press_at_the_last_moment(self, polls):
        """The interlock polls the pedal through the link after the operator lifted it; he
        presses again just as the permit is issued. The link must read it down and refuse.
        Flipped for the owner's decision of 2026-11-16 (fire on the release): it was "lift at
        the last moment", with the pedal held through the polls and read up at the start."""
        rig = self.rig
        rig.press(down=False)
        for _ in range(polls):
            rig.poll()
            rig.clock.sleep(0.01)
        rig.press()
        rig.start_engrave("fresh")

    @rule()
    def reconnect(self):
        """What the station does after a fault: close, and open again."""
        self.rig.close()
        self.rig.open()

    @rule()
    def open(self):
        self.rig.open()

    @rule()
    def close(self):
        self.rig.close()

    @rule()
    def poll(self):
        self.rig.poll()

    @rule(kind=st.sampled_from(Rig.PREPARE_KINDS))
    def prepare(self, kind):
        self.rig.prepare(kind)

    @rule()
    def forget(self):
        self.rig.forget()

    @rule()
    def start_preview(self):
        self.rig.start_preview()

    @rule(kind=st.sampled_from(Rig.PERMIT_KINDS))
    def start_engrave(self, kind):
        self.rig.start_engrave(kind)

    @rule(times=st.integers(1, 30), step=st.sampled_from([0.001, 0.004, 0.01]))
    def pump(self, times, step):
        self.rig.pump(times, step)

    @rule()
    def stop(self):
        self.rig.stop()

    @rule(on=st.booleans())
    def red_light(self, on):
        self.rig.red_light(on)

    @rule(kind=st.sampled_from(Rig.JUMP_KINDS))
    def run_jump_list(self, kind):
        self.rig.run_jump_list(kind)

    @rule()
    def last_mark_time(self):
        self.rig.last_mark_time()

    @rule(down=st.booleans())
    def pedal(self, down):
        self.rig.press(down)

    @rule(mood=st.sampled_from(["honest", "lenient", "refusing"]))
    def gate(self, mood):
        self.rig.gate.mood = mood

    @rule(seconds=st.sampled_from([0.001, 0.02, 0.4]))
    def quiet(self, seconds):
        self.rig.quiet(seconds)

    @rule(
        kind=st.sampled_from(sorted(FAULTS_THAT_KEEP_THE_TRANSPORT)),
        ahead=st.integers(1, 12),
    )
    def garble(self, kind, ahead):
        board = self.rig.board
        board.faults = FAULTS_THAT_KEEP_THE_TRANSPORT[kind](board, ahead)

    @precondition(lambda self: self.TRANSPORT_FAULTS)
    @rule(
        kind=st.sampled_from(sorted(FAULTS_THAT_KILL_THE_TRANSPORT)),
        ahead=st.one_of(st.integers(1, 3), st.integers(1, 12)),
    )
    def kill(self, kind, ahead):
        board = self.rig.board
        board.faults = FAULTS_THAT_KILL_THE_TRANSPORT[kind](board, ahead)

    @rule()
    def unplug(self):
        self.rig.board.vanish()

    @rule()
    def mend(self):
        self.rig.board.faults = SimFaults()

    @rule()
    def remark(self):
        if self.rig.believes_idle():
            self.rig.remark()

    @invariant()
    def properties_hold(self):
        if self.rig is not None:
            self.rig.check()

    def teardown(self):
        if self.rig is not None:
            self.rig.end()


MACHINE_SETTINGS = settings(
    max_examples=200,
    stateful_step_count=40,
    deadline=None,
    derandomize=True,  # the same sequences on every run: a safety test must not flicker
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
"""Longer runs with fresh random sequences, 1,500 to 2,500 examples a machine, were made
while this file was written; what they found is pinned by the tests in the section
"smallest reproductions" below."""


class EzcadCalls(LinkMachine):
    DIALECT = "ezcad"


class GalvoplotterCalls(LinkMachine):
    DIALECT = "galvoplotter"


class EzcadCallsAndDeadLinks(LinkMachine):
    DIALECT = "ezcad"
    TRANSPORT_FAULTS = True


class GalvoplotterCallsAndDeadLinks(LinkMachine):
    DIALECT = "galvoplotter"
    TRANSPORT_FAULTS = True


STREAM_UNDERRUNS = ("wait", "end", "replay")
STREAM_PLANS = ("A", "A", "A", "B", "C")
"""Plan A's box streams; B's triangle and C's outline are drawn as two lists in stream mode."""


class StreamMachine(LinkMachine):
    """The same calls with ``preview_mode = "stream"`` (2026-11-20): ezcad only, and the
    board does any of the three things a board may do when a fed list runs dry (the
    machines above cannot draw "replay"). Its ``build`` replaces LinkMachine's."""

    DIALECT = "ezcad"

    @initialize(
        options=OPTIONS,
        underrun=st.sampled_from(STREAM_UNDERRUNS),
        mood=st.sampled_from(["honest", "lenient"]),
        rest=st.sampled_from([REST_INPUTS, None]),
        lead_in=st.sampled_from(Rig.LEAD_INS),
        plan=st.sampled_from(STREAM_PLANS),
        feed=st.sampled_from([0, 0, 40, 120]),
    )
    def build(self, options, underrun, mood, rest, lead_in, plan, feed):
        self.rig = Rig(
            self.DIALECT,
            options=replace(options, underrun=underrun),
            mood=mood,
            idle_input_word=rest,
            preview_mode="stream",
        )
        self.rig.lead_in(lead_in, plan)
        # Further into the stream than the three pumps of the lead-in, so that the random
        # calls meet a list that is being fed (its first packet lasts 0.83 s).
        if feed and self.rig.link.mode is LinkMode.PREVIEW:
            self.rig.pump(feed, 0.01)

    @rule(times=st.integers(30, 120))
    def feed(self, times):
        """A long run of pumps as the laser loop makes them: a stream is fed for a while."""
        self.rig.pump(times, 0.01)

    @rule(seconds=st.sampled_from([0.9, 2.0, 3.0]))
    def long_quiet(self, seconds):
        """The host makes no call for longer than the board holds: the feed runs dry."""
        self.rig.quiet(seconds)


class EzcadStreamCalls(StreamMachine):
    pass


class EzcadStreamCallsAndDeadLinks(StreamMachine):
    TRANSPORT_FAULTS = True


TestEzcadStreamCalls = pytest.mark.slow(EzcadStreamCalls.TestCase)
TestEzcadStreamCalls.settings = MACHINE_SETTINGS
TestEzcadStreamCallsAndDeadLinks = pytest.mark.slow(EzcadStreamCallsAndDeadLinks.TestCase)
TestEzcadStreamCallsAndDeadLinks.settings = MACHINE_SETTINGS
TestEzcadCalls = pytest.mark.slow(EzcadCalls.TestCase)
TestEzcadCalls.settings = MACHINE_SETTINGS
TestGalvoplotterCalls = pytest.mark.slow(GalvoplotterCalls.TestCase)
TestGalvoplotterCalls.settings = MACHINE_SETTINGS
TestEzcadCallsAndDeadLinks = pytest.mark.slow(EzcadCallsAndDeadLinks.TestCase)
TestEzcadCallsAndDeadLinks.settings = MACHINE_SETTINGS
TestGalvoplotterCallsAndDeadLinks = pytest.mark.slow(GalvoplotterCallsAndDeadLinks.TestCase)
TestGalvoplotterCallsAndDeadLinks.settings = MACHINE_SETTINGS


# ============================================ a fault at every transfer of a whole session


def whole_session(rig: Rig, plan: str = "A") -> None:
    """Open, prepare, preview, engrave to the end, close: as the station drives it, with a
    ReMark pulse wherever the link believes the laser idle. Stops at the first error."""

    def remark_if_idle() -> None:
        if rig.believes_idle():
            rig.remark()

    if rig.open():
        return
    remark_if_idle()
    if rig.prepare(plan):
        return
    remark_if_idle()
    if rig.start_preview():
        return
    for _ in range(12):
        rig.pump(1, 0.01)
        if rig.link.mode is not LinkMode.PREVIEW:
            return
        remark_if_idle()
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    error = rig.start_engrave("fresh")
    if error or not rig.pump_until_finished():
        return
    remark_if_idle()
    rig.close()


def stop_session(rig: Rig) -> None:
    """Open, prepare, engrave, and stop in the middle of a chunk, then close."""
    if rig.open() or rig.prepare("A"):
        return
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    error = rig.start_engrave("fresh")
    if error:
        return
    end = rig.clock.now() + 1.0
    while len(rig.board.emissions) < 2 and rig.clock.now() < end:
        if rig.call("pump", rig.link.pump):
            return
        rig.clock.sleep(0.001)
    if rig.stop():
        return
    rig.close()


SESSIONS = {"whole session": whole_session, "stop during a chunk": stop_session}

TRANSFER_FAULTS = {
    "write fails": ("write", lambda n: SimFaults(fail_write=n)),
    "write fails but arrives": (
        "write",
        lambda n: SimFaults(fail_write=n, fail_write_delivered=True),
    ),
    "gone at a write": ("write", lambda n: SimFaults(vanish_at_write=n)),
    "read fails": ("read", lambda n: SimFaults(fail_read=n)),
    "gone at a read": ("read", lambda n: SimFaults(vanish_at_read=n)),
    "short reply": ("read", lambda n: SimFaults(short_reply_at=n)),
    "all ones": ("read", lambda n: SimFaults(all_ones_reply_at=n)),
    "never ready from this write on": ("switch", lambda n: SimFaults(never_ready=True)),
    "busy for ever from this write on": ("switch", lambda n: SimFaults(busy_forever=True)),
}


@functools.cache
def clean_counts(name: str, session: str) -> tuple[int, int]:
    """The writes and reads of the session with nothing going wrong. It must pass every
    check, or the fault positions mean nothing."""
    rig = Rig(name)
    SESSIONS[session](rig)
    rig.end()
    assert rig.link.mode is LinkMode.CLOSED
    assert len(rig.grants) == 1
    return rig.board.write_count, rig.board.read_count


def one_faulted_session(
    name: str, session: str, fault: str, index: int
) -> tuple[str | None, bool, bool, bool]:
    """Run the session with one fault at transfer ``index`` and check everything. Returns
    what broke, or None; (added 2026-11-18) whether the session ended with the host's
    oscillator-on still in force, a chunk's window left open by a host that was lost; and
    (added after review) whether the station then made its attempt, and whether the
    host's oscillator-on was still in force after everything."""
    counter, make = TRANSFER_FAULTS[fault]
    rig = Rig(name)
    if counter == "switch":
        rig.board.switch = (index, make(index))
    else:
        rig.board.faults = make(index)
    try:
        SESSIONS[session](rig)
        rig.end()
    except AssertionError as error:
        return str(error).splitlines()[0][:300], False, False, False
    return None, rig.left_open_at_the_cut, rig.attempted, rig.host_left_the_oscillator_open()


VANISHING_FAULTS = ("gone at a write", "gone at a read")
"""The transfer faults with which the board leaves USB: nothing can reach it any more."""
FAILED_TRANSFER_FAULTS = ("write fails", "write fails but arrives", "read fails")
"""The transfer faults with which one transfer fails and closes the transport, the board
staying on USB. Split after review (2026-11-18): until then these and the two above were
one tuple, ``FAULTS_THAT_END_THE_TRANSPORT``, and a window left open by either was
accepted. Now the station makes its attempt after these (``Rig.stations_attempt``)."""


@pytest.mark.slow
@pytest.mark.parametrize("session", list(SESSIONS))
@pytest.mark.parametrize("fault", list(TRANSFER_FAULTS))
@pytest.mark.parametrize("name", DIALECTS)
def test_fault_at_every_transfer_of_a_session_breaks_no_property(name, fault, session):
    """Every write and every read of the session, in turn, is the one that fails. Not
    sampled: every position.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): every property is checked as before
    (``Rig.end``, with ``check_s9`` holding a session left with the oscillator on to the
    host's open window). What is new is the count of such windows: in the ezcad dialect a
    fault that ends the transport must leave some, so the window case is really met; with
    the transport alive, and in galvoplotter, none may be left, since the exit sequence
    closes the oscillator first and a galvoplotter list closes its own.

    Changed again after review (2026-11-18): a window is the accepted cost only on a board
    that has left USB. After a failed transfer, with the board still there, the station
    makes its attempt (``Rig.stations_attempt``, in ``Rig.end``) at every window, and no
    window may be left after it; where the transport lived, or in galvoplotter, it makes
    none."""
    writes, reads = clean_counts(name, session)
    count = reads if TRANSFER_FAULTS[fault][0] == "read" else writes
    broken = []
    windows = []
    attempts = []
    left = []
    for index in range(1, count + 1):
        problem, window, attempted, still = one_faulted_session(name, session, fault, index)
        if problem is not None:
            broken.append((index, problem))
            continue
        for found, seen in ((windows, window), (attempts, attempted), (left, still)):
            if seen:
                found.append(index)
    assert broken == [], (
        f"{len(broken)} of {count} fault positions broke a property, at "
        f"{[index for index, _ in broken]}; the first: {broken[0][1]}"
    )
    if name == "ezcad" and fault in VANISHING_FAULTS + FAILED_TRANSFER_FAULTS:
        assert 0 < len(windows) < count, windows
    else:
        assert windows == [], windows
    if name == "ezcad" and fault in FAILED_TRANSFER_FAULTS:
        assert set(windows) <= set(attempts), sorted(set(windows) - set(attempts))
        assert left == [], left
    else:
        assert attempts == [], attempts
        assert left == windows, left


# ============================== the same for a streamed preview (added 2026-11-20, review)


def stream_rig(underrun: str) -> Rig:
    return Rig("ezcad", options=replace(QUIET, underrun=underrun), preview_mode="stream")


def between_the_two_packets(rig: Rig) -> bool:
    """Whether the stream's lead-in is committed and its list not yet started: the two
    packets of a stream's start go in two pump() calls."""
    view = rig.link._view
    stream = None if view is None else view.stream
    return (
        rig.link.mode is LinkMode.PREVIEW
        and stream is not None
        and stream.sent == 1
        and not stream.executed
    )


def streamed_session(rig: Rig) -> None:
    """``whole_session`` with a streamed preview: open, prepare, preview for a second
    (the lead-in is traced and the feed goes on), engrave to the end, close, with a ReMark
    pulse wherever the link believes the laser idle. Stops at the first error, but one.

    The one: a ReMark edge between the two packets of the stream's start. The board then
    runs the committed lead-in by itself, and the next pump() must fault (the link must
    not write the continuation and the ExecuteList into a list it did not start). That is
    expected here and noted in ``rig.window_errors``, not skipped; then the station's way
    on: close, open, prepare, and the preview again, this time left alone in the window."""

    def remark_if_idle() -> None:
        if rig.believes_idle():
            rig.remark()

    def begin() -> bool:
        if rig.open():
            return False
        remark_if_idle()
        if rig.prepare("A"):
            return False
        remark_if_idle()
        return rig.start_preview() is None

    if not begin():
        return
    if rig.call("pump", rig.link.pump) is not None:
        return
    if between_the_two_packets(rig):
        replays = sum(1 for flag in rig.board.flags if "runs again" in flag.detail)
        rig.remark()
        if sum(1 for flag in rig.board.flags if "runs again" in flag.detail) > replays:
            start = len(rig.board.seen)
            error = rig.call("pump", rig.link.pump)
            rig.window_errors.append(error)
            job = rig.jobs["A"][1]
            fed = [
                write
                for write in rig.board.seen[start:]
                if write.data in (job.chunks[2].packets[0], job.chunks[3].packets[0])
                or (error is None and write.single == six((op.ExecuteList,)))
            ]
            assert fed == [], "a list the board started by itself was fed, or started again"
            if error is not None:
                assert rig.link.mode is not LinkMode.PREVIEW
                rig.close()
                if not begin() or rig.call("pump", rig.link.pump) is not None:
                    return
            # (No error: an injected fault kept the link waiting, a board never READY for
            # one. Nothing was written into the list; the pumps below end at the fault.)
    for turn in range(100):
        rig.clock.sleep(0.01)
        if rig.call("pump", rig.link.pump) is not None or rig.link.mode is not LinkMode.PREVIEW:
            return
        if turn % 10 == 9 and not between_the_two_packets(rig):
            remark_if_idle()
    rig.press(down=False)
    error = rig.start_engrave("fresh")
    if error or not rig.pump_until_finished():
        return
    remark_if_idle()
    rig.close()


def fed_packets(rig: Rig) -> int:
    """How many continuations of plan A's stream reached the board."""
    continuation = rig.jobs["A"][1].chunks[3].packets[0]
    return sum(1 for write in rig.board.seen if write.delivered and write.data == continuation)


@functools.cache
def clean_stream_counts(underrun: str) -> tuple[int, int]:
    rig = stream_rig(underrun)
    streamed_session(rig)
    rig.end()
    assert rig.link.mode is LinkMode.CLOSED
    assert len(rig.grants) == 1
    assert len(rig.window_errors) == 1
    assert fed_packets(rig) >= 4
    return rig.board.write_count, rig.board.read_count


@pytest.mark.parametrize("underrun", STREAM_UNDERRUNS)
def test_a_streamed_session_breaks_no_property_and_a_remark_in_its_start_is_a_fault(underrun):
    """Every property, checked after every call of a whole streamed session; and the ReMark
    edge between the stream's two first packets is the fault it must be."""
    rig = stream_rig(underrun)
    assert len(rig.jobs["A"][1].chunks) == verify.STREAM_CHUNKS
    streamed_session(rig)
    rig.end()

    assert rig.link.mode is LinkMode.CLOSED
    assert len(rig.grants) == 1
    assert len(rig.board.emissions) > 0
    [error] = rig.window_errors
    assert isinstance(error, ControllerProtocolError)
    assert "did not start" in str(error)
    # The stream really ran and was fed: its lead-in twice (the faulted start and the
    # good one), and continuations into the running list.
    lead_in = rig.jobs["A"][1].chunks[2].packets[0]
    assert sum(1 for write in rig.board.seen if write.data == lead_in) == 2
    assert fed_packets(rig) >= 4
    assert rig.board.underruns == ()


@pytest.mark.parametrize("underrun", STREAM_UNDERRUNS)
@pytest.mark.parametrize("quiet_s", [1.0, 4.0])
def test_a_host_that_falls_quiet_in_a_stream_breaks_no_property(underrun, quiet_s):
    """Rule S9 in stream mode. The host stops calling while the red box is fed. Nothing
    emits and the oscillator stays off, as ever; what is different, and allowed for a list
    of jumps only, is that the fed list runs dry and, on a board that waits or replays,
    still shows BUSY. Then the stall guard's stop, and a board left as every session leaves
    it."""
    rig = stream_rig(underrun)
    assert rig.open() is None
    assert rig.prepare("A") is None
    assert rig.start_preview() is None
    rig.pump(120, 0.01)
    assert rig.link.mode is LinkMode.PREVIEW
    assert fed_packets(rig) >= 2
    held_s = 3 * 0.86  # at most three packets of 0.853 s wait on the board

    rig.quiet(quiet_s)

    dry = quiet_s > held_s
    assert (len(rig.board.underruns) > 0) is dry
    assert rig.board.running is (not dry or underrun != "end")
    assert rig.board.emissions == ()
    assert rig.board.mo_on is False
    assert rig.board.memory_can_emit is False
    # The host wakes: the stall guard stops the preview before anything is fed.
    writes = len(rig.board.seen)
    error = rig.call("pump", rig.link.pump)
    assert isinstance(error, Stalled)
    assert rig.link.mode is LinkMode.IDLE
    assert not any(
        write.data == rig.jobs["A"][1].chunks[3].packets[0] for write in rig.board.seen[writes:]
    )
    rig.end()
    assert rig.link.mode is LinkMode.CLOSED


def one_faulted_stream_session(
    underrun: str, fault: str, index: int
) -> tuple[str | None, bool, bool, bool]:
    """``one_faulted_session`` for the streamed session."""
    counter, make = TRANSFER_FAULTS[fault]
    rig = stream_rig(underrun)
    if counter == "switch":
        rig.board.switch = (index, make(index))
    else:
        rig.board.faults = make(index)
    try:
        streamed_session(rig)
        rig.end()
    except AssertionError as error:
        return str(error).splitlines()[0][:300], False, False, False
    return None, rig.left_open_at_the_cut, rig.attempted, rig.host_left_the_oscillator_open()


@pytest.mark.slow
@pytest.mark.parametrize("fault", list(TRANSFER_FAULTS))
@pytest.mark.parametrize("underrun", STREAM_UNDERRUNS)
def test_fault_at_every_transfer_of_a_streamed_session_breaks_no_property(underrun, fault):
    """As test_fault_at_every_transfer_of_a_session_breaks_no_property, for a session whose
    preview is streamed (ezcad), on a board of each kind. Every write and every read in
    turn is the one that fails; not sampled. What is asked about the oscillator's windows
    is what the ezcad dialect is asked there."""
    writes, reads = clean_stream_counts(underrun)
    count = reads if TRANSFER_FAULTS[fault][0] == "read" else writes
    broken = []
    windows = []
    attempts = []
    left = []
    for index in range(1, count + 1):
        problem, window, attempted, still = one_faulted_stream_session(underrun, fault, index)
        if problem is not None:
            broken.append((index, problem))
            continue
        for found, seen in ((windows, window), (attempts, attempted), (left, still)):
            if seen:
                found.append(index)
    assert broken == [], (
        f"{len(broken)} of {count} fault positions broke a property, at "
        f"{[index for index, _ in broken]}; the first: {broken[0][1]}"
    )
    if fault in VANISHING_FAULTS + FAILED_TRANSFER_FAULTS:
        assert 0 < len(windows) < count, windows
    else:
        assert windows == [], windows
    if fault in FAILED_TRANSFER_FAULTS:
        assert set(windows) <= set(attempts), sorted(set(windows) - set(attempts))
        assert left == [], left
    else:
        assert attempts == [], attempts
        assert left == windows, left


# ============================================================= smallest reproductions


def engraving_rig(name: str, **changes) -> Rig:
    rig = Rig(name, **changes)
    assert rig.open() is None
    assert rig.prepare("A") is None
    return rig


def test_galvoplotter_link_lost_just_before_execute_list_leaves_the_oscillator_off():
    """Rule S9, galvoplotter dialect. DEFECT SP-1, fixed by the designer's ruling 1.

    Until 2026-11-16 this was
    test_galvoplotter_link_lost_between_oscillator_on_and_execute_list_leaves_it_on:
    SafeLink opened the oscillator with Fiber_SetMo(1) and then started the chunk with
    ExecuteList, and if the link was lost between the two, no list would ever close the
    oscillator. Now no single command opens the oscillator in this dialect; the chunk's own
    list does, and closes it. The link is lost at the same place, just before ExecuteList:
    the last thing the board got is output bit 0, the oscillator was never opened, and
    nothing runs. (The ezcad dialect's host opens it since 2026-11-18: the two tests after
    this one.)"""
    rig = engraving_rig("galvoplotter")
    rig.board.just_before = (six((op.ExecuteList,)), rig.board.vanish)
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert isinstance(rig.start_engrave("fresh"), ControllerError)
    assert wire_of(rig.board.seen)[-1] == six((op.WritePort, 1))  # and no ExecuteList
    assert six((op.Fiber_SetMo, 1)) not in wire_of(rig.board.seen)
    assert all(change.value == 0 for change in rig.board.mo_log)
    rig.end()


@pytest.mark.parametrize(
    "mutation",
    [
        "an oscillator-on in the red dot",
        "a poll between the oscillator-on and its ExecuteList",
        "an ezcad chunk run without the oscillator-on",
        "an oscillator-on in galvoplotter",
    ],
)
def test_the_rig_catches_an_oscillator_on_out_of_its_place(monkeypatch, mutation):
    """Added 2026-11-18 (the oscillator, EZCAD2's way). Property 2 used to be one blanket
    check, "no single command that can emit, anywhere". Its replacement
    (``Rig.check_oscillator_on``, ``opened_by``, and the oscillator-on just before every
    ezcad chunk's ExecuteList) is shown here to catch what it is there for. SafeLink's own
    allow-list would refuse each of these first, so it is switched off (its admit check
    admits everything), and the link is then made to misbehave."""
    admit_everything = functools.partial(monkeypatch.setattr, SafeLink, "_admit_single")
    if mutation == "an oscillator-on in the red dot":
        admit_everything(lambda self, opcode, params: None)
        rig = engraving_rig("ezcad")
        rig.link._preview_before = (*rig.link._preview_before, (op.Fiber_SetMo, 1))
        with pytest.raises(AssertionError, match=r"\(2\) .* the oscillator-on outside ENGRAVING"):
            rig.start_preview()
        return
    if mutation == "a poll between the oscillator-on and its ExecuteList":
        admit_everything(lambda self, opcode, params: None)
        # The stall check around the oscillator-on, made to poll (renamed after review,
        # 2026-11-18: it was _check_stall_after_the_oscillator_on).
        monkeypatch.setattr(SafeLink, "_stop_if_stalled", lambda self, first: self._poll())
        rig = engraving_rig("ezcad")
        expected = r"\(2\) .* after the oscillator-on of write \d+ came \(37,"
    elif mutation == "an ezcad chunk run without the oscillator-on":
        rig = engraving_rig("ezcad")
        rig.link._chunk_open = ()
        expected = r"\(5\) .* an ezcad chunk was run without the oscillator-on just before"
    else:
        admit_everything(lambda self, opcode, params: None)
        rig = engraving_rig("galvoplotter")
        rig.link._chunk_open = (link_module._OPEN,)
        expected = r"\(2\) .* can emit"
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    with pytest.raises(AssertionError, match=expected):
        rig.start_engrave("fresh")


def test_ezcad_link_lost_just_before_execute_list_leaves_the_hosts_oscillator_on_alone():
    """Rule S9, ezcad dialect. Added 2026-11-18 (the oscillator, EZCAD2's way), beside the
    test above: the link is lost at the same place, just before the first chunk's
    ExecuteList. Here the host's oscillator-on was the write before it, so the oscillator is
    on and nothing closes it: the accepted trade-off. But no list runs and nothing is
    marked, and the next link to open closes it with its very first transfer."""
    rig = engraving_rig("ezcad")
    rig.board.just_before = (six((op.ExecuteList,)), rig.board.vanish)
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert isinstance(rig.start_engrave("fresh"), ControllerError)
    assert wire_of(rig.board.seen)[-1] == six((op.Fiber_SetMo, 1))  # and no ExecuteList
    assert (rig.board.mo_on, rig.board.mo_source) == (True, "single")
    rig.clock.sleep(1.0)
    assert not rig.board.running
    assert rig.board.emissions == ()
    rig.end()  # check_s9 holds the oscillator left on to the host's open window
    board = rig.board
    board._vanished = False  # the simulated board is on USB again (test access only)
    board.faults = SimFaults()
    rig.link.close()
    reconnect = len(board.seen)
    assert rig.open() is None
    assert board.seen[reconnect].single == six((op.Fiber_SetMo, 0))
    assert board.mo_on is False


def test_ezcad_link_lost_just_before_the_oscillator_on_leaves_it_off():
    """Rule S9, ezcad dialect. Added 2026-11-18: the link is lost one write earlier, just
    before the host's oscillator-on. The oscillator was never opened and nothing runs: the
    whole chunk sat in the board's memory with the oscillator off."""
    rig = engraving_rig("ezcad")
    rig.board.just_before = (six((op.Fiber_SetMo, 1)), rig.board.vanish)
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert isinstance(rig.start_engrave("fresh"), ControllerError)
    assert wire_of(rig.board.seen)[-1] == six((op.SetEndOfList, 0))  # the chunk was whole
    assert all(change.value == 0 for change in rig.board.mo_log)
    rig.clock.sleep(1.0)
    assert not rig.board.running
    assert rig.board.mo_on is False
    assert rig.board.emissions == ()
    rig.end()


@pytest.mark.parametrize("name", DIALECTS)
def test_link_lost_right_after_stop_execute_leaves_the_oscillator_off(name):
    """Rule S9, both dialects. DEFECT SP-2, fixed by the designer's ruling 2.

    Until 2026-11-16 this was
    test_link_lost_right_after_stop_execute_leaves_the_oscillator_on: a stop sent
    StopExecute, then Fiber_SetMo(0); the stopped list no longer closed the oscillator
    itself, and if the link was lost between the two transfers, nothing did. Now a stop
    sends Fiber_SetMo(0) first. The link is lost at the same place, right after
    StopExecute: the oscillator is off already."""
    rig = engraving_rig(name)
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    while not rig.board.emissions:
        rig.pump(1, 0.001)
    assert rig.board.running
    assert rig.board.mo_on
    rig.board.faults = SimFaults(vanish_at_write=rig.board.write_count + 3)
    assert isinstance(rig.stop(), ControllerError)
    assert wire_of(rig.board.seen)[-2:] == [six((op.Fiber_SetMo, 0)), six((op.StopExecute,))]
    assert rig.board.mo_on is False
    assert not rig.board.running
    rig.end()


FAR_PLAN = make_plan(
    (PlanPass("fill", FILL, rows(8, y0=-9.0)),),
    "c3" * 32,
)
"""Eight 5 mm lines whose chunks begin 9 mm from the centre: a chunk jumps for 4.5 ms before
its first mark. (Until lmc D1 the ezcad dialect opened the oscillator after that jump, so
that there was a real stretch of time in which a stop found the chunk running with its
oscillator-on still ahead. From lmc D1 both dialects opened it at the head of the list;
since 2026-11-18 the galvoplotter dialect still does, and the ezcad dialect's host opens it
just before the list runs.)"""


def stop_cut_at(
    name: str,
    offset_s: float,
    cut: int | None,
    transfer_s: float,
    *,
    plan: CompiledPlan = FAR_PLAN,
    board_tick_ms: float | None = None,
    compile_jobs: Callable = compiled,
    **changes,
) -> Rig:
    """Start ``plan`` (FAR_PLAN unless told), call ``stop()`` ``offset_s`` after its first
    chunk's ExecuteList, and lose the link at the ``cut``-th write of that stop (None: not
    at all). ``board_tick_ms`` is the simulated board's own speed tick, which may differ
    from the settings' (lmc D1); ``compile_jobs`` makes the mark and preview jobs;
    ``changes`` go to the settings."""
    options = replace(QUIET, transfer_s=transfer_s)
    if board_tick_ms is not None:
        options = replace(options, speed_tick_ms=board_tick_ms)
    rig = Rig(name, options=options, **changes)
    mark, preview = compile_jobs(rig.settings, plan)
    assert rig.open() is None
    assert rig.call("prepare", lambda: rig.link.prepare(mark, preview, plan, LIMITS)) is None
    rig.prepared = Prepared(mark.digest, tuple(c.packets for c in mark.chunks), plan, ())
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    started = max(
        w.time for w in rig.board.seen if w.delivered and w.single == six((op.ExecuteList,))
    )
    rig.clock.sleep(max(0.0, started + offset_s - rig.clock.now()))
    if cut is not None:
        rig.board.faults = SimFaults(vanish_at_write=rig.board.write_count + cut)
    rig.stop()
    return rig


def stop_writes(rig: Rig) -> list[Seen]:
    return [write for write in rig.board.seen if write.call == "stop"]


def judge_a_cut_stop(name: str, rig: Rig, cut_at: float) -> str:
    """What a stop whose link was cut left, a second after the cut: "stranded" (a list still
    runs, or the oscillator is on where nothing allows it), "window" or "off".

    Changed 2026-11-18 (the oscillator, EZCAD2's way). Until then any oscillator still on
    was stranded. Now, in the ezcad dialect, it is the accepted trade-off, "window", when
    and only when the stop's oscillator-off, its first transfer, never reached the board, so
    that the host's on for the chunk is still the last oscillator command the board got. A
    galvoplotter list still opens the oscillator itself, so there any oscillator on is
    stranded, as before.

    The lit check: once the stop's first oscillator-off has reached the board, nothing is
    marked with light after it. In ezcad that holds however the rest of the stop went,
    since no list can open the oscillator again (stronger than before, for that dialect);
    in galvoplotter only once StopExecute has reached the board too, as before. (Cut before
    that, the stop was still holding the oscillator off for a chunk that had not opened it
    yet, or had not reached the board at all: the chunk then runs to its own end, with light
    if it opened the oscillator after the last oscillator-off that arrived, and closes the
    oscillator itself. That is the second half of the ruling.) And the board marks nothing
    after the chunk: every emission ends within one chunk and the margin of the cut."""
    board = rig.board
    delivered = [write.single for write in stop_writes(rig) if write.delivered]
    off = six((op.Fiber_SetMo, 0)) in delivered
    if board.running or (board.mo_on and (name != "ezcad" or off)):
        return "stranded"
    if name == "ezcad" or six((op.StopExecute,)) in delivered:
        first_off = next(
            (
                write.time
                for write in stop_writes(rig)
                if write.delivered and write.single == six((op.Fiber_SetMo, 0))
            ),
            math.inf,
        )
        lit = [e for e in board.emissions if e.mo_on and e.start_time > first_off]
        assert lit == [], lit[:1]
    assert max((e.end_time for e in board.emissions), default=0.0) <= (
        cut_at + rig.settings.max_chunk_s + S9_MARGIN_S
    )
    if board.mo_on:
        assert rig.host_left_the_oscillator_open()
        return "window"
    return "off"


# Every quarter of a millisecond through the first chunk's first 15 ms (its jump out, its
# 8 ms wait and its first mark all lie there in both dialects, and in galvoplotter its own
# oscillator-on; in ezcad the host's on came just before the chunk), then every 6 ms to its
# end.
STOP_OFFSETS = [0.00025 * n for n in range(60)] + [0.015 + 0.006 * n for n in range(6)]


@pytest.mark.slow
@pytest.mark.parametrize("transfer_s", [0.0, 0.0003])
@pytest.mark.parametrize("name", DIALECTS)
def test_link_cut_after_every_single_write_of_a_stop_never_strands_the_oscillator(name, transfer_s):
    """The designer's ruling 2 of 2026-11-16, proved on the simulator: "Dying between any
    two commands must leave either the oscillator off, or a list that closes it within the
    chunk. Prove it by cutting the link after every single write of a stop."

    A stop is called at every moment of a chunk, from its start through its jump out, its
    oscillator-on and its wait into its marks, and the link is lost at every single write
    of that stop's exit sequence in turn (the status polls that follow its last command,
    while the harmless list runs, are left out: nothing changes there any more). A second
    later the oscillator must be off and nothing running, with nothing more sent;
    ``Rig.end`` checks that and every other property.

    The moments before the chunk's own oscillator-on are the hard ones. If the stop's
    oscillator-off came just before the list opened the oscillator, and its StopExecute
    just after, a link lost right then left the oscillator on with the list stopped.
    Changed by lmc D1: SafeLink used to hold its StopExecute back until the verifier's
    estimate of the chunk's oscillator-on had passed (``SafeLink._keep_dark``), which held
    only on a board exactly as fast as the estimate. Now every chunk opens its oscillator
    at the head of its list, before anything in it takes time, so the oscillator-on is
    behind a chunk as soon as the board has begun it. With transfers that take time (0.3 ms
    each here) the list really does run on between two writes, so that interleaving is
    among the cases. The same proof on boards slower and faster than the settings say is
    ``test_a_stop_cut_at_every_write_never_strands_the_oscillator_however_fast_the_board``;
    ``test_a_chunk_that_opens_the_oscillator_after_its_jump_is_refused_and_would_strand_it``
    shows that these tests catch a chunk that opens the oscillator later.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in the ezcad dialect the host opened
    the oscillator for the chunk, and only the stop closes it now, so a link cut at the
    stop's very first write (its oscillator-off) leaves it on: the accepted trade-off
    (``judge_a_cut_stop``). That must happen exactly there, at every moment of the chunk,
    and nowhere else; every other cut must leave it off, and none may leave a list running
    or anything lit after the stop's first oscillator-off. The galvoplotter half is
    unchanged: no cut may leave it on."""
    stranded = []
    left_open = []
    cuts = 0
    for offset in STOP_OFFSETS:
        clean = stop_cut_at(name, offset, None, transfer_s)
        writes = stop_writes(clean)
        last = max(
            index
            for index, write in enumerate(writes)
            if write.single is None or write.single[0] != op.ReadPort
        )
        assert writes[last].single == six((op.WritePort, 0))  # the exit sequence's last
        assert last + 1 >= 9, (offset, last)
        assert clean.link.mode is LinkMode.IDLE, offset
        clean.end()
        for cut in range(1, last + 2):
            rig = stop_cut_at(name, offset, cut, transfer_s)
            cuts += 1
            cut_at = rig.clock.now()
            rig.clock.sleep(1.0)
            outcome = judge_a_cut_stop(name, rig, cut_at)
            if outcome == "stranded":
                stranded.append((round(offset, 5), cut))
                continue
            if outcome == "window":
                left_open.append((round(offset, 5), cut))
            rig.end()
    assert cuts > 500
    assert stranded == [], f"{len(stranded)} of {cuts} cuts left the oscillator on: {stranded[:5]}"
    if name == "ezcad":
        assert left_open == [(round(offset, 5), 1) for offset in STOP_OFFSETS]
    else:
        assert left_open == []


CORNER_PLAN = make_plan(
    (
        PlanPass(
            "fill",
            FILL,
            tuple(
                MarkPath(((40.0, 40.0 - 0.2 * row), (44.0, 40.0 - 0.2 * row))) for row in range(8)
            ),
        ),
    ),
    "d1" * 32,
)
"""lmc D1: eight 4 mm lines in the far corner of the window, 57 mm from the centre. Every
chunk's first jump is about 29,000 units long: 19 ms at the settings' tick and the jump
speed below, and longer on a slower board. In EZCAD2's order a chunk ran all that time with
its oscillator-on still ahead of it."""

CORNER = {"max_chunk_s": 0.2, "jump_speed_mm_s": 3000.0}
"""The settings for CORNER_PLAN: chunks long enough for its jump out and home, and a jump
speed at which the harmless list's longest jump takes 67 ms even on a board that counts
2 ms (``Rig.remark`` lets a replayed harmless list run 100 ms)."""

SETTINGS_TICK_MS = 1.28
BOARD_TICKS_MS = (1.0, 1.28, 1.35, 1.41, 1.6, 2.0)
"""The designer's ruling 1 for lmc D1: the simulated board's own speed tick, while the
settings say 1.28. Nobody has measured the B4's tick; galvoplotter assumes 1.0."""

CORNER_STOP_OFFSETS = (
    [0.00025 * n for n in range(48)]
    + [0.012 + 0.003 * n for n in range(12)]
    + [0.05 + 0.01 * n for n in range(6)]
)
"""Every quarter of a millisecond through the first 12 ms of the first chunk, every 3 ms
through its jump out and its first marks, then every 10 ms to its end."""


def corner_stop(name: str, offset_s: float, cut: int | None, board_tick_ms: float) -> Rig:
    """``stop_cut_at`` for CORNER_PLAN, with transfers of 0.3 ms and the board's own tick."""
    return stop_cut_at(
        name, offset_s, cut, 0.0003, plan=CORNER_PLAN, board_tick_ms=board_tick_ms, **CORNER
    )


@pytest.mark.slow
@pytest.mark.parametrize("board_tick_ms", BOARD_TICKS_MS)
@pytest.mark.parametrize("name", DIALECTS)
def test_a_stop_cut_at_every_write_never_strands_the_oscillator_however_fast_the_board(
    name, board_tick_ms
):
    """lmc D1 (critical) and the designer's ruling 1 of 2026-11-16, by the reviewer's own
    method: a stop at many moments of a chunk, the host gone after each single write of the
    stop, with the simulated board counting its speed tick at 1.0 to 2.0 ms while the
    settings say 1.28. The oscillator is never left on.

    Until this finding, the ezcad dialect opened the oscillator after a chunk's first jump,
    as EZCAD2 does, and SafeLink held a stop's StopExecute back until the verifier's
    estimate of that moment had passed (``_keep_dark``). On a board slower than the
    estimate the list then opened the oscillator between the stop's last oscillator-off and
    its StopExecute, and a host lost right after StopExecute left it on. Now every chunk
    opens the oscillator at the head of its list, before anything in it takes time, so
    nothing about a stop depends on how fast the board runs.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): judged by ``judge_a_cut_stop``. In
    the ezcad dialect the host opens the oscillator before the chunk runs and no list opens
    it, so how fast the board runs matters even less; a cut at the stop's first write, its
    oscillator-off, leaves the host's on in force (the accepted trade-off), at every
    moment of the chunk and at no other cut. The galvoplotter half is unchanged."""
    assert dialect.speed_tick_ms(settings_for(name, **CORNER)) == SETTINGS_TICK_MS
    stranded = []
    left_open = []
    cuts = 0
    for offset in CORNER_STOP_OFFSETS:
        clean = corner_stop(name, offset, None, board_tick_ms)
        writes = stop_writes(clean)
        last = max(
            index
            for index, write in enumerate(writes)
            if write.single is None or write.single[0] != op.ReadPort
        )
        assert writes[last].single == six((op.WritePort, 0))  # the exit sequence's last
        assert clean.link.mode is LinkMode.IDLE, offset
        clean.end()
        for cut in range(1, last + 2):
            rig = corner_stop(name, offset, cut, board_tick_ms)
            cuts += 1
            cut_at = rig.clock.now()
            rig.clock.sleep(1.0)
            outcome = judge_a_cut_stop(name, rig, cut_at)
            if outcome == "stranded":
                stranded.append((round(offset * 1000, 2), cut))
                continue
            if outcome == "window":
                left_open.append((round(offset * 1000, 2), cut))
            rig.end()
    assert cuts > 400
    assert stranded == [], (
        f"board tick {board_tick_ms} ms: {len(stranded)} of {cuts} cuts left the oscillator on "
        f"(ms after ExecuteList, write cut): {stranded[:8]}"
    )
    if name == "ezcad":
        assert left_open == [(round(offset * 1000, 2), 1) for offset in CORNER_STOP_OFFSETS]
    else:
        assert left_open == []


def opening_after_the_first_jump(monkeypatch) -> Callable:
    """Make the galvoplotter dialect, the one whose lists open the oscillator themselves,
    build its chunks in EZCAD2's order on Balor's board: the oscillator-on and its wait after
    the chunk's first jump. Returns a function that compiles a plan's two jobs without the
    cache, so that no other test sees them.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): until then this was ``ezcad2_order``
    and patched the ezcad dialect, which opened the oscillator in the list, at its head, as
    galvoplotter still does. The ezcad dialect's lists hold no oscillator command any more
    (``test_an_ezcad_chunk_that_opens_the_oscillator_itself_is_refused``), so the control
    for lmc D1 moved to the dialect that D1 still guards."""
    head, opening = dialect.chunk_head, dialect.oscillator_open

    def late_head(params, settings_, field):
        commands = head(params, settings_, field)
        wait = dialect.open_mo_delay_count(settings_.open_mo_delay_ms)
        assert commands[1:3] == ((op.listFiberOpenMO, 1), (op.listDelayTime, wait))  # lmc D1
        return (commands[0], *commands[3:])

    def late_opening(settings_):
        wait = dialect.open_mo_delay_count(settings_.open_mo_delay_ms)
        return ((op.listFiberOpenMO, 1), (op.listDelayTime, wait))

    monkeypatch.setattr(dialect, "chunk_head", late_head)
    monkeypatch.setattr(dialect, "oscillator_open", late_opening)
    assert opening(settings_for("galvoplotter")) == ()

    def compile_jobs(settings_, plan):
        mark = compiler.compile_mark(plan, FIELD, settings_)
        return mark, compiler.compile_preview(plan, FIELD, settings_, seconds=0.1)

    return compile_jobs


def test_a_chunk_that_opens_the_oscillator_after_its_jump_is_refused_and_would_strand_it(
    monkeypatch,
):
    """The control for the two cut tests above. Changed by lmc D1: until then this was
    test_without_the_wait_a_stop_can_strand_the_oscillator, and it showed that a link that
    sent StopExecute without waiting for the chunk's oscillator-on (``_keep_dark``) was
    caught. That wait is gone; what replaced it is that a chunk opens the oscillator first.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): until then this was
    test_a_chunk_in_ezcad2s_order_is_refused_and_would_strand_the_oscillator and ran in the
    ezcad dialect. It now runs, unchanged otherwise, in the galvoplotter dialect, the one
    whose lists still open the oscillator themselves; the ezcad dialect's lists may not hold
    an oscillator command at all (the test after this one).

    A mark job whose chunks open the oscillator after their first jump, as EZCAD2's did on
    Balor's board, is refused by ``prepare``: the verifier passes it, but SafeLink will not
    run a chunk that moves before its oscillator-on. And a link made to run it anyway is
    caught: a stop that comes while the chunk is still jumping out lets the list open the
    oscillator between the stop's first two transfers, and with the link lost right after
    StopExecute the oscillator stays on, the list stopped, and nothing will close it."""
    compile_jobs = opening_after_the_first_jump(monkeypatch)
    # Patched in this test only, so that the Rig's own jobs are made in that order too.
    monkeypatch.setitem(globals(), "compiled", compile_jobs)
    settings_ = settings_for("galvoplotter", **CORNER)
    mark, preview = compile_jobs(settings_, CORNER_PLAN)
    report = verify.verify_mark(mark, CORNER_PLAN, FIELD, settings_, LIMITS)
    assert report.oscillator_on_by_seconds > 0.018  # the jump out comes first
    rig = Rig("galvoplotter", **CORNER)
    assert rig.open() is None
    with pytest.raises(PlanError, match="opens the oscillator only after it has begun to move"):
        rig.link.prepare(mark, preview, CORNER_PLAN, LIMITS)

    monkeypatch.setattr(link_module, "_check_opens_first", lambda report: None)
    # The chunk opens the oscillator after a jump of about 18.9 ms: stops just before that.
    offsets = [0.017 + 0.00025 * n for n in range(16)]
    stranded = []
    for offset in offsets:
        rig = stop_cut_at(
            "galvoplotter",
            offset,
            3,
            0.0003,
            plan=CORNER_PLAN,
            compile_jobs=compile_jobs,
            **CORNER,
        )
        rig.clock.sleep(1.0)
        if rig.board.mo_on and not rig.board.running:
            stranded.append(offset)
    assert stranded, (
        "no stop was caught between the oscillator-off and the list's own oscillator-on"
    )


@pytest.mark.parametrize("where", ["at the head", "after the first jump"])
def test_an_ezcad_chunk_that_opens_the_oscillator_itself_is_refused(monkeypatch, where):
    """Added 2026-11-18 (the oscillator, EZCAD2's way). In the ezcad dialect the host opens
    the oscillator just before a chunk runs and closes it after; the chunk's list may hold
    no oscillator command. A mark job whose chunks open and close it themselves, at their
    head as this dialect did until today, or after their first jump as EZCAD2 did on
    Balor's board, is refused by ``prepare`` (the verifier), before anything is sent. So the
    ezcad half of the cut tests can never meet a chunk whose own oscillator-on a stop could
    race, and the link never runs one."""
    head, opening, closing = dialect.chunk_head, dialect.oscillator_open, dialect.oscillator_close

    def wait_of(settings_):
        return (op.listDelayTime, dialect.open_mo_delay_count(settings_.open_mo_delay_ms))

    def in_list_head(params, settings_, field):
        commands = head(params, settings_, field)
        assert commands[1] == wait_of(settings_)  # where the ezcad dialect has it now
        rest = (commands[0], *commands[2:])
        if where != "at the head":
            return rest
        return (*rest, (op.listFiberOpenMO, 1), wait_of(settings_))

    def in_list_opening(settings_):
        return ((op.listFiberOpenMO, 1), wait_of(settings_)) if where != "at the head" else ()

    def in_list_closing(settings_):
        return (*closing(settings_), (op.listFiberOpenMO, 0))

    monkeypatch.setattr(dialect, "chunk_head", in_list_head)
    monkeypatch.setattr(dialect, "oscillator_open", in_list_opening)
    monkeypatch.setattr(dialect, "oscillator_close", in_list_closing)
    assert opening(settings_for("ezcad")) == ()
    settings_ = settings_for("ezcad", **CORNER)
    mark = compiler.compile_mark(CORNER_PLAN, FIELD, settings_)
    preview = compiler.compile_preview(CORNER_PLAN, FIELD, settings_, seconds=0.1)
    commands = [code for code, _ in iter_packet(mark.chunks[0].packets[0])]
    assert commands.count(op.listFiberOpenMO) == 2
    rig = Rig("ezcad", **CORNER)
    assert rig.open() is None
    sent = len(rig.board.seen)
    with pytest.raises(PlanError, match="oscillator"):
        rig.link.prepare(mark, preview, CORNER_PLAN, LIMITS)
    assert len(rig.board.seen) == sent  # refused before anything was sent
    rig.end()


@pytest.mark.parametrize("name", DIALECTS)
def test_a_stop_at_the_start_of_a_chunk_closes_the_oscillator_its_head_opened(name):
    """Changed by lmc D1: until then this was
    test_stop_before_the_chunks_oscillator_on_waits_for_it_and_keeps_the_oscillator_off,
    which showed ``SafeLink._keep_dark`` repeating the oscillator-off every millisecond and
    holding StopExecute back until the chunk's oscillator-on was surely past. That wait is
    gone. Every chunk opens the oscillator at the head of its list, at the moment the board
    begins it; a stop that comes as soon as ``start_engrave`` has returned finds it open,
    closes it with its first transfer and sends StopExecute as the very next one. Nothing
    is marked: the list's own open-oscillator wait of 8 ms is far from over.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in the ezcad dialect the host opened
    the oscillator with the write just before the chunk's ExecuteList, one transfer (0.6 ms
    here) before the chunk began, where the list opened it when the board began the chunk.
    The rest is demanded as before, in both dialects: the stop's first transfer closes it,
    StopExecute is the next, within a millisecond of the start, and nothing is marked. The
    galvoplotter half is as it was."""
    rig = stop_cut_at(name, 0.0, None, 0.0003)
    singles = [write for write in stop_writes(rig) if write.single is not None]
    assert [write.single[0] for write in singles[:2]] == [op.Fiber_SetMo, op.StopExecute]
    (started,) = (
        w.time
        for w in rig.board.seen
        if w.delivered and w.call == "start_engrave" and w.single == six((op.ExecuteList,))
    )
    opened = [change for change in rig.board.mo_log if change.value == 1]
    if name == "ezcad":
        (on,) = (
            w.time
            for w in rig.board.seen
            if w.delivered and w.call == "start_engrave" and w.single == six((op.Fiber_SetMo, 1))
        )
        assert started - on == pytest.approx(0.0006)  # its write and its reply, then ExecuteList
        assert [(change.time, change.source) for change in opened] == [(on, "single")]
    else:
        assert [(change.time, change.source) for change in opened] == [(started, "list")]
    closed = [change for change in rig.board.mo_log if change.value == 0 and change.time > started]
    assert closed[0].source == "single"
    assert closed[0].time - started <= 0.001  # the reply to ExecuteList, then the stop
    assert rig.board.emissions == ()
    assert rig.link.mode is LinkMode.IDLE
    rig.end()


def replay(rig: Rig) -> list[SimEmission]:
    """Pulse the board's ReMark input, let the board do what it does, and return what it
    marked because of it."""
    marks = len(rig.board.emissions)
    rig.board.set_input(REMARK_BIT, 0)
    rig.clock.sleep(0.002)
    rig.board.set_input(REMARK_BIT, 1)
    rig.clock.sleep(0.3)
    return list(rig.board.emissions[marks:])


@pytest.mark.parametrize("name", DIALECTS)
def test_remark_between_two_chunks_marks_the_chunk_again(name):
    """KNOWN AND OPEN (defect SP-3; the designer's ruling 4 of 2026-11-16). Until then this
    was test_remark_between_two_chunks_does_not_mark_again, and it failed.

    A mark chunk opens the oscillator itself, as rule S9 needed (still so in galvoplotter;
    in ezcad, see below). So a chunk that is still in
    the board's memory marks again, with light and with no permit, if the board runs it
    again by itself: a ReMark input, or the head's Mark button, if this controller has one.
    Software on the host cannot prevent that. It is handled outside this package:
    commissioning tests for such an input before any mark, and the station refuses
    hardware mode unless the answer is no. This test does not hide it: it shows that the
    replay happens, and what this package does about it is in the two tests below (how
    short the time is in which a chunk is replayable, and that the harmless list is in
    memory whenever the link is idle).

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in the ezcad dialect the chunk no
    longer opens the oscillator; the host's oscillator-on is still in force when the chunk
    has ended and the host has not pumped yet, so the replay lights all the same, and the
    oscillator is still on after it. Once the host's next pump has sent its oscillator-off
    (the first thing it sends for an ended chunk), a replay of the same chunk marks dark,
    which is new and is shown here too. The galvoplotter half is as it was."""
    rig = engraving_rig(name)
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    rig.clock.sleep(0.2)  # the first chunk runs to its end; the host has not pumped yet
    assert not rig.board.running
    host = name == "ezcad"
    # galvoplotter: the chunk closed the oscillator itself; ezcad: the host's on is in force
    assert rig.board.mo_on is host
    first = list(rig.board.emissions)
    again = replay(rig)
    assert [(e.start, e.end) for e in again] == [(e.start, e.end) for e in first]
    assert all(e.mo_on for e in again)  # with light: this is the exposure
    # galvoplotter: the replayed chunk closed the oscillator again; ezcad: it is the host's
    assert rig.board.mo_on is host
    assert not rig.board.running
    if host:
        # The host's off, as its next pump sends it, then the same replay once more, before
        # that pump's ResetList (the window ruling 4 measures): dark now, and flagged so.
        rig.done_emissions = len(rig.board.emissions)  # the exposure above, shown on purpose
        rig.link._command(op.Fiber_SetMo, 0)
        dark = replay(rig)
        assert [(e.start, e.end) for e in dark] == [(e.start, e.end) for e in first]
        assert not any(e.mo_on for e in dark)
        assert rig.board.mo_on is False
        rig.done_emissions = len(rig.board.emissions)
    print(
        f"\n[replay, {name}] a ReMark edge between two chunks marked the chunk's "
        f"{len(again)} lines again"
    )


def exposure_of_a_job(name: str, pump_s: float) -> tuple[list[float], float, list[float]]:
    """Engrave plan A (four chunks) to its end with ``pump()`` called every ``pump_s``.
    Returns, for every chunk but the last, how long it stayed in the board's memory after
    it had ended (until the next ResetList); for the last chunk, how long until the
    harmless list was in its place (committed); and (added 2026-11-18) how long each span
    lasted in which the oscillator was on with no list running."""
    rig = engraving_rig(name)
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    ended: list[float] = []
    was_running = rig.board.running
    next_pump = rig.clock.now()
    finished = False
    for _ in range(20000):
        if rig.clock.now() >= next_pump and not finished:
            seen = rig.finished_results
            assert rig.call("pump", rig.link.pump) is None
            finished = rig.finished_results > seen
            next_pump += pump_s
        rig.clock.sleep(0.0001)
        if was_running and not rig.board.running and not finished:
            ended.append(rig.clock.now())
        was_running = rig.board.running
        if finished and not rig.board.running:
            break
    assert finished
    assert len(ended) == len(rig.jobs["A"][0].chunks) == 4
    resets = [w.time for w in rig.board.seen if w.delivered and w.single == six((op.ResetList,))]
    commits = [
        w.time for w in rig.board.seen if w.delivered and w.single == six((op.SetEndOfList, 0))
    ]
    windows = [min(t for t in resets if t >= end) - end for end in ended[:-1]]
    harmless_in_place = min(t for t in commits if t >= ended[-1]) - ended[-1]
    idle_on = [until - since for since, until in rig.board.mo_idle_spans]
    rig.end()
    return windows, harmless_in_place, idle_on


@pytest.mark.parametrize("name", DIALECTS)
def test_exposure_to_a_replay_is_measured_and_printed(name, capsys):
    """Ruling 4: "a test measures and prints the real exposure (the window between a chunk
    finishing and the harmless list being in place, and the chunk abandoned by a dead
    host)". The owner calls ``pump()`` every 10 ms.

    While a job runs, a finished chunk stays in the board's memory until the pump call
    that notices its end sends the next ResetList: at most one pump period and the few
    transfers before the reset. After the job's last chunk the harmless list is written
    over it as the first thing after the oscillator-off: again one pump period and four
    transfers. A chunk abandoned by a host that died stays for good (the next test).

    Added 2026-11-18 (the oscillator, EZCAD2's way): the time the oscillator is on with no
    list running, measured and printed too. In the ezcad dialect the host opens it just
    before each chunk's ExecuteList and closes it as the first thing of the pump that sees
    the chunk ended, so each such span lasts at most one pump period and a few transfers,
    once at each end of every chunk (8 for 4 chunks). In galvoplotter, whose lists open and
    close it themselves, there is none."""
    pump_s = 0.010
    windows, last, idle_on = exposure_of_a_job(name, pump_s)
    assert len(windows) == 3
    assert 0 < max(windows) <= pump_s + 0.001
    assert 0 < last <= pump_s + 0.001
    if name == "ezcad":
        assert len(idle_on) == 2 * 4
        assert max(idle_on) <= pump_s + 0.001
    else:
        assert idle_on == []
    with capsys.disabled():
        print(
            f"\n[replay exposure, {name}, pump every {pump_s * 1000:.0f} ms] between chunks: "
            f"mean {1000 * sum(windows) / len(windows):.1f} ms, worst {1000 * max(windows):.1f} ms "
            f"of {len(windows)}; after the last chunk until the harmless list is in place: "
            f"{1000 * last:.1f} ms; the oscillator on with no list running: "
            f"{len(idle_on)} times, worst {1000 * max(idle_on, default=0.0):.1f} ms"
        )


@pytest.mark.parametrize("name", DIALECTS)
def test_harmless_list_is_in_memory_whenever_the_link_is_idle_so_a_replay_marks_nothing(name):
    """Ruling 4: the harmless list is in memory whenever the link is idle. After open(),
    after a finished job, after a stop in the middle of a chunk and after a fault with the
    link alive, a ReMark edge runs a list that only jumps home."""
    rig = engraving_rig(name)
    harmless = tuple(iter_packet(rig.harmless))
    assert rig.board.memory == harmless
    assert replay(rig) == []

    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    assert rig.pump_until_finished()
    assert rig.board.memory == harmless
    assert replay(rig) == []

    assert rig.prepare("A") is None
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    while not rig.board.emissions[-1:] or rig.board.emissions[-1].start_time < rig.call_started_at:
        rig.pump(1, 0.001)
    assert rig.stop() is None
    assert rig.board.memory == harmless
    assert replay(rig) == []

    assert rig.prepare("A") is None
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    rig.board.faults = SimFaults(all_ones_reply_at=rig.board.read_count + 1)
    rig.pump(1)
    assert rig.link.mode is LinkMode.FAULT
    rig.clock.sleep(0.2)
    assert rig.board.memory == harmless
    assert replay(rig) == []
    rig.end()


@pytest.mark.parametrize("name", DIALECTS)
def test_remark_after_the_link_was_lost_in_an_engraving_marks_the_abandoned_chunk_again(
    name, capsys
):
    """KNOWN AND OPEN (defect SP-3, ruling 4). Until 2026-11-16 this was
    test_remark_after_the_link_was_lost_in_an_engraving_does_not_emit, and it failed.

    The link is lost in the middle of a job; the chunk that was running ends by itself,
    with the oscillator off (rule S9). The station is in FAULT and cannot reach the board,
    so the chunk stays in its memory for as long as the board has power or until a link
    comes back. A ReMark edge in that time (the input may be wired to a button, or float
    and react to static: research report 10, verification, missed items 1 and 2) marks
    that chunk again, with light. Nothing in this package can prevent it. What it does:
    the first thing a link does when it is opened again, even one whose open() then gives
    up, is to switch the oscillator off and write the harmless list over that chunk.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in the ezcad dialect the link was
    lost inside the chunk's window, so the chunk ends with the host's oscillator still on
    (the accepted trade-off; ``check_s9`` holds it to exactly that), the replay lights as
    before, and the oscillator stays on after it, until the reconnect below closes it as
    its first transfer, which is now checked too. The galvoplotter half is as it was."""
    rig = engraving_rig(name)
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    rig.board.vanish()
    rig.pump(1)
    assert rig.link.mode is LinkMode.FAULT
    rig.clock.sleep(0.5)
    rig.check_s9(rig.clock.now() - 0.5)
    host = name == "ezcad"
    assert rig.host_left_the_oscillator_open() is host
    assert rig.board.memory_can_emit
    marks = len(rig.board.emissions)
    again = replay(rig)
    assert len(again) == marks > 0
    assert all(e.mo_on for e in again)
    # galvoplotter: the replayed chunk closed the oscillator itself; ezcad: the host's is on
    assert rig.board.mo_on is host
    assert not rig.board.running
    # The harness counts these marks against the permit, and finds them one too many, as
    # it must. They are what this test is here to show; the checks go on from after them.
    rig.done_emissions = len(rig.board.emissions)
    with capsys.disabled():
        print(
            f"\n[replay, {name}] a chunk abandoned by a dead link stays in the board's "
            f"memory until a link is opened again; a ReMark edge marked its {len(again)} "
            f"lines again, in {1000 * (again[-1].end_time - again[0].start_time):.1f} ms"
        )

    # The board comes back and the station reconnects: the chunk is written over.
    board = rig.board
    board._vanished = False  # the simulated board is on USB again (test access only)
    board.faults = SimFaults()
    rig.link.close()
    assert rig.link.mode is LinkMode.CLOSED
    reconnect = len(rig.board.seen)
    assert rig.open() is None
    assert rig.board.seen[reconnect].single == six((op.Fiber_SetMo, 0))  # its first transfer
    assert rig.board.mo_on is False
    assert rig.board.memory_can_emit is False
    assert replay(rig) == []


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("fault", ["read fails", "write fails but arrives"])
def test_stale_reply_after_a_reconnect_cannot_fool_the_pedal_check(name, fault):
    """Property 1: the pedal must read released when engraving starts (pressed until the
    owner's decision of 2026-11-16; this test is that one, flipped). A transfer fails but
    the board answered all the same (a reply late on the IN endpoint, or a write that
    arrived), so one reply is left waiting. The station closes the link and opens it again
    (no USB reset on any path). From then on every read returns the reply to the command
    before. The interlock polls after the operator lifted his foot; he presses again as the
    permit is issued; start_engrave's own ReadPort would then get the last poll's reply,
    released, and engraving would start with the pedal down. With ``board_serial`` set,
    open() refuses the board instead, because the shifted serial reply does not match."""
    rig = Rig(name)
    assert rig.open() is None
    counter, make = TRANSFER_FAULTS[fault]
    count = rig.board.read_count if counter == "read" else rig.board.write_count
    rig.board.faults = make(count + 1)
    assert isinstance(rig.poll(), ControllerError)
    rig.board.faults = SimFaults()
    rig.close()
    assert rig.open() is None  # nothing at open() notices the extra reply
    assert rig.prepare("A") is None
    rig.press(down=False)
    rig.poll()  # the interlock's poll after the foot lifted
    rig.press()
    rig.start_engrave("fresh")  # must be refused: the pedal is down


@pytest.mark.parametrize("name", DIALECTS)
def test_stale_reply_after_a_failed_open_cannot_hide_a_running_list(name):
    """The same left-over reply, from the plainest start: the board is slow to answer the
    very first read of open(), which gives up; the station opens again and succeeds, one
    reply behind. Every status the link reads is now the one before. A list the board
    started by itself (ReMark) shows as not busy, so run_jump_list resets the memory and
    sends ExecuteList under the running list, which the link means never to do."""
    rig = Rig(name)
    rig.board.faults = SimFaults(fail_read=1)
    assert isinstance(rig.open(), ControllerError)
    rig.board.faults = SimFaults()
    assert rig.open() is None
    assert rig.run_jump_list("preview A") is None
    rig.clock.sleep(0.3)  # the jump list ends
    assert rig.stop() is None  # from IDLE: the safe state
    rig.board.set_input(REMARK_BIT, 0)  # the board runs the jump list again by itself
    rig.board.set_input(REMARK_BIT, 1)
    assert rig.board.running
    rig.run_jump_list("preview A")


@pytest.mark.parametrize("name", DIALECTS)
def test_remark_edge_during_start_engrave_is_not_reported_as_a_bug_or_an_attack(name):
    """A ReMark edge (or the head's Mark button) between the pedal check and the upload
    starts the list in the board's memory, so the reply to the chunk's ResetList shows
    BUSY. SafeLink then refuses its own first packet and raises InterlockError, which
    errors.py keeps for a bug or an attack and the laser loop audits as one. The board did
    something unexpected; that is a ControllerError. (Busy between two chunks, in pump(),
    gives the same InterlockError.)"""
    rig = engraving_rig(name)
    rig.board.just_before = (six((op.ResetList,)), lambda: rig.board.set_input(REMARK_BIT, 0))
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    permit = rig.gate.issue(rig.prepared.digest, rig.clock.now())
    with pytest.raises(ControllerError):
        rig.link.start_engrave(permit)
    assert rig.link.mode is LinkMode.FAULT
    rig.clock.sleep(1.0)
    assert rig.board.emissions == ()
    assert rig.board.mo_on is False


@pytest.mark.parametrize("name", DIALECTS)
def test_open_that_gives_up_on_a_live_board_overwrites_what_it_holds(name):
    """Property 7. A job dies with the link: its chunk ends by itself and stays in the
    board's memory. The station reconnects; open() meets one garbled reply and gives up
    with the transport alive, without loading the harmless list. The chunk is still there,
    and a ReMark marks it again with no permit."""
    rig = engraving_rig(name)
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    rig.board.faults = SimFaults(fail_read=rig.board.read_count + 1)
    rig.pump(1)
    rig.clock.sleep(0.3)  # the running chunk ends by itself
    rig.close()
    rig.board.faults = SimFaults(short_reply_at=rig.board.read_count + 8)  # inside init
    assert isinstance(rig.open(), ControllerError)
    assert not rig.board.broken  # the board is there; the link closed the transport itself
    marks = len(rig.board.emissions)
    rig.board.set_input(REMARK_BIT, 0)
    rig.clock.sleep(0.002)
    rig.board.set_input(REMARK_BIT, 1)
    rig.clock.sleep(0.3)
    assert rig.board.memory_can_emit is False, "open() left a mark chunk in the board"
    assert len(rig.board.emissions) == marks


@pytest.mark.parametrize("name", DIALECTS)
def test_open_that_gives_up_at_its_first_reply_still_switches_everything_off(name):
    """Property 3. The safe state is "the first thing sent on every connect", to switch off
    whatever was left on. If the reply to its first command is garbled, open() gives up at
    once with the transport alive, and the oscillator-off and outputs-off are never sent:
    here an oscillator and outputs left on from power-on (the simulator's default) stay
    on."""
    rig = Rig(name, options=replace(QUIET, power_on_mo=True, power_on_port=0xFFFF))
    rig.board.faults = SimFaults(all_ones_reply_at=1)
    assert isinstance(rig.open(), ControllerError)
    assert not rig.board.broken
    rig.check_left_safe(harmless_list=False)


@pytest.mark.parametrize("name", DIALECTS)
def test_one_garbled_reply_while_the_exit_waits_for_ready_does_not_skip_the_harmless_list(name):
    """Property 3. close() sends the exit sequence. After its ResetList the board is not yet
    ready for a packet (READY is clear for a moment after each commit; 20 ms here), so the
    link polls. One garbled reply to that poll, with the transport alive and READY a few
    milliseconds away, and the harmless packet is given up: the board is left with a reset
    memory and not with the harmless list the contract wants written over it."""
    rig = Rig(name, options=replace(QUIET, ready_clear_s=0.02))
    assert rig.open() is None
    # close(): StopExecute, Fiber_SetMo(0), WritePort(0), ResetList, then the READY poll.
    rig.board.faults = SimFaults(all_ones_reply_at=rig.board.read_count + 5)
    rig.close()
    assert not rig.board.broken
    rig.end()


@pytest.mark.parametrize("name", DIALECTS)
def test_list_packet_is_written_only_on_a_ready_read_in_the_same_call(name):
    """The first pump() after start_preview() writes the preview packet on the strength of
    the READY bit in the reply to start_preview's ResetList, read in an earlier call, any
    time before. If the board stopped being ready in between, the packet arrives while
    READY is clear; a board that drops it would then run a list with a packet missing."""
    rig = Rig(name)
    assert rig.open() is None
    assert rig.prepare("A") is None
    assert rig.start_preview() is None
    rig.board.faults = SimFaults(never_ready=True)  # READY goes clear between two calls
    rig.pump(1)


def test_first_light_is_within_half_a_second_of_the_permit():
    """Contract, start_engrave step 1: "First light within half a second of the operator's
    hold completing, or not at all."

    DEFECT SP-9, fixed. The link checked only that the permit was at most 0.5 s old when
    the call began; the upload, the jump to the first point and the open-oscillator wait
    came after, so a permit 0.5 s old gave first light later than that. (This test then
    demanded both that such a permit be accepted and that light come within the half
    second, which no link could do.) Now a permit must be at most 0.4 s old, and the first
    chunk is not started if its first mark would come later than 0.5 s after the permit:
    "or not at all"."""
    rig = Rig("ezcad")
    assert rig.open() is None
    assert rig.prepare("C") is None
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    old = rig.gate.issue(rig.prepared.digest, rig.clock.now() - 0.5)
    refused = rig.call("start_engrave", lambda: rig.link.start_engrave(old))
    assert isinstance(refused, StartRefused)
    rig.clock.sleep(0.1)
    assert rig.board.emissions == ()  # not at all

    assert rig.prepare("C") is None
    permit = rig.gate.issue(rig.prepared.digest, rig.clock.now() - 0.4)
    assert rig.call("start_engrave", lambda: rig.link.start_engrave(permit)) is None
    rig.clock.sleep(0.1)
    first = min(emission.start_time for emission in rig.board.emissions)
    assert first - permit.issued_at <= 0.5, f"first light {first - permit.issued_at:.4f} s"


# ===================================================== what a stop cannot promise


LONG_CHUNK_S = 1.0
VECTOR_PLANS = {
    # A fill: 40 mm lines at 500 mm/s, 80 ms each, eleven or so to a 1 s chunk.
    "hatch of 40 mm lines at 500 mm/s": make_plan(
        (PlanPass("fill", FILL, rows(30, y0=-20.0, length_mm=40.0)),), "d4" * 32
    ),
    # Fine detail: 0.1 mm marks at 500 mm/s, 0.2 ms each.
    "0.1 mm steps at 500 mm/s": make_plan(
        (
            PlanPass(
                "fill",
                FILL,
                (MarkPath(tuple((0.1 * step, 0.05 * (step % 2)) for step in range(400))),),
            ),
        ),
        "e5" * 32,
    ),
    # The worst case a plan may hold: one vector that fills most of a chunk (0.71 s in
    # ezcad; 0.91 s in galvoplotter, whose 1.0 ms speed tick makes it 28 % slower on a board
    # that ticks at 1.28 ms).
    "one 50 mm line at 70 mm/s": make_plan(
        (
            PlanPass(
                "fill",
                LaserParams(power_pct=50.0, speed_mm_s=70.0, frequency_khz=40.0),
                (MarkPath(((-25.0, 0.0), (25.0, 0.0))),),
            ),
        ),
        "f6" * 32,
    ),
}


def marked_after_stop(name: str, plan: CompiledPlan, mode: str, offset_s: float, transfer_s=0.0):
    """Start a job, call ``stop()`` ``offset_s`` after its first chunk began, and return how
    long and how far the board went on marking after the stop was asked for, and how long
    until the oscillator-off reached the board."""
    options = replace(QUIET, stop_mid_vector=mode, transfer_s=transfer_s)
    rig = Rig(name, options=options, max_chunk_s=LONG_CHUNK_S)
    mark, preview = compiled(rig.settings, plan)
    assert rig.open() is None
    assert rig.call("prepare", lambda: rig.link.prepare(mark, preview, plan, LIMITS)) is None
    rig.prepared = Prepared(mark.digest, tuple(c.packets for c in mark.chunks), plan, ())
    rig.press(down=False)  # the foot lifted after the hold (the owner's decision of 2026-11-16)
    assert rig.start_engrave("fresh") is None
    started = next(w.time for w in rig.board.seen if w.single and w.single[0] == op.ExecuteList)
    rig.clock.sleep(max(0.0, started + offset_s - rig.clock.now()))
    asked = rig.clock.now()
    assert rig.stop() is None
    rig.end()
    seconds = 0.0
    length = 0.0
    for emission in rig.board.emissions:
        after = emission.end_time - max(emission.start_time, asked)
        if after > 0:
            seconds = max(seconds, emission.end_time - asked)
            span = emission.end_time - emission.start_time
            share = after / span if span > 0 else 1.0
            length = max(length, share * math.dist(emission.start, emission.end) / 512)
    mo_off = next(
        w.time for w in rig.board.seen if w.time >= asked and w.single == six((op.Fiber_SetMo, 0))
    )
    return seconds, length, mo_off - asked


def stop_offsets(plan: CompiledPlan, step_s: float) -> list[float]:
    rig = Rig("ezcad", max_chunk_s=LONG_CHUNK_S)
    mark, _ = compiled(rig.settings, plan)
    return [step_s * n for n in range(int(mark.chunks[0].est_seconds / step_s) + 1)]


@pytest.mark.parametrize("mode", ["finish", "cut"])
@pytest.mark.parametrize("plan", list(VECTOR_PLANS))
def test_marking_after_a_stop_is_at_most_the_rest_of_one_vector(plan, mode):
    """What ``stop()`` cannot promise. On a board that cuts the vector (``cut``) nothing is
    marked after the StopExecute arrives. On a board that finishes it (``finish``, the
    default, as one owner saw) the beam goes on to the end of the vector it is on, plus the
    laser-off delay: for a plan of one long vector, up to nearly a whole chunk."""
    job = VECTOR_PLANS[plan]
    rig = Rig("ezcad", max_chunk_s=LONG_CHUNK_S)
    speed = job.passes[0].params.speed_mm_s
    longest = max(math.dist(a, b) for path in job.passes[0].paths for a, b in pairwise(path.points))
    delays = (rig.settings.laser_on_delay_us + rig.settings.laser_off_delay_us) * 1e-6
    bound = longest / speed * 1.01 + delays  # 1 %: the speed count is a rounded number
    worst = 0.0
    for offset in stop_offsets(job, 0.02):
        seconds, _length, mo_off = marked_after_stop("ezcad", job, mode, offset)
        worst = max(worst, seconds)
        assert mo_off == 0.0  # Fiber_SetMo(0) is the transfer after StopExecute
    if mode == "cut":
        assert worst == 0.0
    else:
        assert 0.5 * bound < worst <= min(bound, 1.25 * LONG_CHUNK_S)
