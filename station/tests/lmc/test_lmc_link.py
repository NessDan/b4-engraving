"""Tests for laserstation.lmc.link: SafeLink, the only code that writes to the controller.

Every test runs SafeLink against the simulated controller (``SimLmc``) on the simulator's
own clock, so time passes only when a test or the link sleeps. The expected command
sequences come from ``dialect.py``, which has its own tests against the recordings. No
test here touches USB.

What a test reads from the simulator:

* ``sim.records``: every write the board received. ``wire()`` turns it into single
  commands (six words each) and list packets (bytes), without the ReadPort status polls.
* ``sim.emissions``: every mark the board executed. Nothing else is "the laser fired".
* ``sim.mo_on``, ``sim.port_word``, ``sim.memory``: what the board is left with.
* ``sim.mo_source`` and ``sim.mo_idle_spans``: who switched the oscillator on last, and
  every span of time in which it was on with no list running.

Changed 2026-11-18 (the oscillator, EZCAD2's way; owner decision): in the ``ezcad``
dialect the host now opens the oscillator with ``Fiber_SetMo(1)``, as the very last write
before each chunk's ``ExecuteList``, and closes it with ``Fiber_SetMo(0)`` once the chunk
has ended (the contract's "oscillator rule"). The tests that pinned "no single command ever
opens the oscillator" for ``ezcad`` now pin that rule instead, each at least as strictly;
each says so where it changed. The ``galvoplotter`` dialect did not change, and neither did
what its tests demand.
"""

from __future__ import annotations

import ast
import functools
import logging
import math
import struct
import threading
from contextlib import suppress
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from laserstation.errors import (
    ConfigError,
    ControllerError,
    ControllerNotFound,
    ControllerProtocolError,
    ControllerTimeout,
    InterlockError,
    PlanError,
    StationError,
)
from laserstation.lmc import compiler, dialect, link, verify
from laserstation.lmc import opcodes as op
from laserstation.lmc.corfile import ENTRIES, CorTable
from laserstation.lmc.link import LinkMode, SafeLink, Stalled, StartRefused
from laserstation.lmc.packets import (
    COMMAND_BYTES,
    LIST_BYTES,
    STATUS_BUSY,
    build_packets,
    decode_command,
    encode_command,
    iter_packet,
)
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
    SimFaults,
    SimLmc,
    SimOptions,
)
from laserstation.model import (
    Activity,
    CompiledPlan,
    ControllerInfo,
    ControllerSettings,
    FieldCalibration,
    LaserParams,
    MarkLimits,
    MarkPath,
    Permit,
    PlanPass,
    PortSample,
)

DIALECTS = ("ezcad", "galvoplotter")
# 65536 / 128 = 512 galvo units per mm; FIELD x goes in the first position word.
FIELD = FieldCalibration(field_size_mm=128.0, swap_xy=False)
LIMITS = MarkLimits()
PEDAL = 14
"""The input bit these tests wire the pedal to. It rests at 1 and reads 0 when pressed."""
IDLE_INPUTS = 0xFFFA
LIGHT = 0x0100
CENTRE = 0x8000
ZEROS = (0, 0, 0, 0, 0)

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
    DISTANCE_WORD,
)
"""Simulator flags that no session may ever raise, whatever is done to the link.

``DISTANCE_WORD`` was added on 2026-11-19, when the preview's loop list became the first
list that does not begin at the centre: the board itself must find every jump's and mark's
length word true, from wherever its beam really is, in every session these tests run. (The
harmless list's jump home says the longest length there is, which is another flag.)"""

FILL = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=40.0)
OUTLINE = LaserParams(power_pct=25.0, speed_mm_s=1000.0, frequency_khz=50.0)
SQUARE = ((-5.0, -5.0), (5.0, -5.0), (5.0, 5.0), (-5.0, 5.0))  # 40 mm round: 13 ms at 3000 mm/s


def make_plan(passes, preview=SQUARE, digest="ab" * 32) -> CompiledPlan:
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


def rows(count: int, length_mm: float = 5.0):
    """``count`` lines, 0.2 mm apart, from the centre up, each drawn left to right."""
    return tuple(MarkPath(((0.0, 0.2 * row), (length_mm, 0.2 * row))) for row in range(count))


# Twelve 5 mm lines of 10 ms each, then one outline line. With chunks of at most 50 ms that
# is a job of several chunks, each one packet.
PLAN = make_plan(
    (
        PlanPass("fill", FILL, rows(12)),
        PlanPass("outline", OUTLINE, (MarkPath(((-5.0, -5.0), (5.0, -5.0))),)),
    )
)
SHORT_CHUNKS = 0.05

# One short line, then 1,400 marks of 0.01 mm in one path: a second chunk of six packets.
ZIGZAG = tuple((0.01 * step, 1.0 + 0.01 * (step % 2)) for step in range(1401))
BIG_PLAN = make_plan(
    (
        PlanPass("fill", FILL, (MarkPath(((0.0, 0.0), (5.0, 0.0))),)),
        PlanPass("outline", OUTLINE, (MarkPath(ZIGZAG),)),
    ),
    digest="cd" * 32,
)

PREVIEW_SECONDS = 0.1


def settings_for(name: str, **changes) -> ControllerSettings:
    values = {
        "dialect": name,
        "pedal_bit": PEDAL,
        "pedal_pressed_level": 0,
        "idle_input_word": IDLE_INPUTS,
        "max_chunk_s": SHORT_CHUNKS,
    }
    values.update(changes)
    return ControllerSettings(**values)


@functools.cache
def compiled(settings_: ControllerSettings, plan: CompiledPlan):
    """The mark job and the preview job of a plan. Compiled once: jobs cannot change."""
    mark = compiler.compile_mark(plan, FIELD, settings_)
    preview = compiler.compile_preview(plan, FIELD, settings_, seconds=PREVIEW_SECONDS)
    return mark, preview


class Gate:
    """Stands in for the pedal gate's ``redeem``: answers as told, keeps what it was asked."""

    def __init__(self, answer=True) -> None:
        self.answer = answer
        self.calls: list[tuple[Permit, str, float]] = []

    def __call__(self, permit: Permit, digest: str, now: float) -> bool:
        self.calls.append((permit, digest, now))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    @property
    def said_yes(self) -> bool:
        return self.answer is True and bool(self.calls)


class Rig:
    """A SafeLink on a simulated controller, with a plan compiled for it."""

    def __init__(
        self,
        name="ezcad",
        *,
        plan=PLAN,
        options=None,
        faults=None,
        answer=True,
        cor=None,
        board=SimLmc,
        link_options=None,
        **changes,
    ) -> None:
        self.settings = settings_for(name, **changes)
        self.clock = SimClock()
        self.sim = board(self.clock, options, faults)
        self.gate = Gate(answer)
        self.link = SafeLink(
            self.sim,
            self.settings,
            FIELD,
            cor=cor,
            redeem=self.gate,
            clock=self.clock.now,
            sleep=self.clock.sleep,
            **(link_options or {}),
        )
        self.plan = plan
        self.mark, self.preview = compiled(self.settings, plan)

    def ready(self) -> Rig:
        """Open the link and prepare the plan's two jobs."""
        self.link.open()
        self.link.prepare(self.mark, self.preview, self.plan, LIMITS)
        return self

    def press(self) -> None:
        self.sim.set_input(PEDAL, 0)

    def release(self) -> None:
        self.sim.set_input(PEDAL, 1)

    def permit(self, age_s: float = 0.0, digest: str | None = None) -> Permit:
        return Permit(
            job_digest=self.mark.digest if digest is None else digest,
            issued_at=self.clock.now() - age_s,
            nonce="nonce-1",
        )

    def engrave(self) -> None:
        """The foot has just lifted after a completed hold and the gate's permit is fresh:
        start engraving.

        Changed for the owner's decision of 2026-11-16: the laser fires on the release after
        the hold, so the start's own pedal reading must show the pedal released. Every start
        in these tests now follows a release where it once followed a press."""
        self.release()
        self.link.start_engrave(self.permit())

    def pump(self, seconds: float, step: float = 0.01) -> list:
        """Call ``pump()`` every ``step`` seconds of virtual time for ``seconds``."""
        results = []
        end = self.clock.now() + seconds
        while self.clock.now() < end:
            results.append(self.link.pump())
            self.clock.sleep(step)
        return results

    def finish(self, limit_s: float = 5.0, step: float = 0.01) -> list:
        """Pump until a result says the mark job is finished."""
        results = []
        end = self.clock.now() + limit_s
        while self.clock.now() < end:
            results.append(self.link.pump())
            if results[-1].finished:
                return results
            self.clock.sleep(step)
        raise AssertionError("the mark job did not finish")

    def pump_until(self, condition, limit_s: float = 5.0, step: float = 0.001) -> None:
        end = self.clock.now() + limit_s
        while not condition():
            assert self.clock.now() < end, "the awaited moment never came"
            self.link.pump()
            self.clock.sleep(step)

    def leave_alone(self, seconds: float = 3.0, step: float = 0.001) -> None:
        """Let virtual time pass without calling the link: the host has gone quiet."""
        for _ in range(round(seconds / step)):
            self.clock.sleep(step)


# ------------------------------------------------------------------ reading the record


def full(command) -> tuple[int, ...]:
    return tuple(command) + (0,) * (6 - len(command))


def as_wire(*sequences) -> list:
    """Dialect sequences as the simulator records them: six words, or a packet's bytes."""
    out = []
    for sequence in sequences:
        for step in sequence:
            out.append(step if isinstance(step, bytes) else full(step))
    return out


def wire(sim: SimLmc, start: int = 0, *, polls: bool = False) -> list:
    """What the board received from record ``start`` on, without the ReadPort polls."""
    out = []
    for record in sim.records[start:]:
        if record.kind == "list":
            out.append(record.data)
        elif polls or record.opcode != op.ReadPort:
            out.append((record.opcode, *record.data))
    return out


def commands_of(sim: SimLmc, start: int = 0):
    """Every command the board received, single or inside a packet."""
    for record in sim.records[start:]:
        if record.kind == "single":
            yield record.opcode, record.data
        else:
            yield from iter_packet(record.data)


def emitting(sim: SimLmc, start: int = 0) -> list[str]:
    """Names of received commands that can cause emission, or that must never be sent."""
    found = []
    for opcode, params in commands_of(sim, start):
        kind = op.classify(opcode, params)
        if kind.emission_capable or kind.never:
            found.append(kind.name)
    return found


def dark_by_the_host(sim: SimLmc, time: float) -> bool:
    """Whether a mark at ``time`` ran with the oscillator off because the host had switched
    it off under the running list: there is a single-command oscillator-off between the
    ``ExecuteList`` that started the list and ``time``."""
    started = max(
        (record.time for record in sim.records if record.opcode == op.ExecuteList
         and record.time <= time),
        default=None,
    )  # fmt: skip
    return started is not None and any(
        change.source == "single" and change.value == 0 and started <= change.time <= time
        for change in sim.mo_log
    )


def bad_flags(sim: SimLmc) -> list:
    """Flags no session may raise, and any time a running list ran out of commands: every
    list this link starts is whole and ends with its own end marker.

    A mark with the oscillator off is among them, with one exception that the designer's
    ruling 2 of 2026-11-16 makes right. Every stop begins with the oscillator-off, before
    StopExecute. From that transfer until StopExecute reaches the board (or for the rest of
    the chunk, if the host dies in between) the list runs on with the oscillator off: the
    gate and the mirrors move, and there is no light as far as the research knows. A dark
    mark is a fault here only where the host did not switch the oscillator off itself."""
    flags = [
        flag
        for flag in sim.flags
        if flag.kind in BAD_FLAGS
        and not (flag.kind == MARK_WITH_MO_OFF and dark_by_the_host(sim, flag.time))
    ]
    return flags + list(sim.underruns)


def harmless_memory(settings_: ControllerSettings):
    """What the board's list memory holds after the harmless list: one decoded packet."""
    return tuple(iter_packet(dialect.harmless_packet(settings_, FIELD)))


def assert_left_safe(rig: Rig, *, or_empty: bool = False) -> None:
    """The board as every live session must leave it: oscillator off, outputs off, and
    nothing in list memory that could mark. That is the harmless list, or, where the test
    says so, a memory that was reset and holds nothing."""
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    if not (or_empty and rig.sim.memory == ()):
        assert rig.sim.memory == harmless_memory(rig.settings)
    assert rig.sim.memory_can_emit is False
    assert rig.sim.pending_packets == 0


def packet_counts(rig: Rig) -> dict[bytes, int]:
    """How often each packet of the mark job reached the board."""
    sent = [record.data for record in rig.sim.records if record.kind == "list"]
    return {packet: sent.count(packet) for chunk in rig.mark.chunks for packet in chunk.packets}


def plan_lines(plan: CompiledPlan) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    lines = []
    for plan_pass in plan.passes:
        for path in plan_pass.paths:
            words = [dialect.to_galvo(point, FIELD) for point in path.points]
            lines.extend(pairwise(words))
    return lines


# ------------------------------------------------------------- the expected sequences


def expected_open(settings_: ControllerSettings, cor=None) -> list:
    return as_wire(
        dialect.safe_state(settings_),
        dialect.identify(settings_),
        dialect.init(settings_, cor),
        dialect.harmless_list(settings_, FIELD),
    )


def preview_packets(preview) -> tuple[bytes, bytes]:
    """A preview's two list packets: the lead-in's and the loop list's."""
    (lead_in,), (loop,) = (chunk.packets for chunk in preview.chunks)
    return lead_in, loop


def expected_preview(settings_: ControllerSettings, preview, lists: int) -> list:
    """``start_preview`` and then ``lists`` uploads: the preview's lead-in once, then its
    loop list every time.

    Changed 2026-11-19 (owner requirement: the red box must not go back to the centre
    every second): until then the one preview list, which began and ended at the centre,
    was uploaded every time. The sequence is still demanded whole and in order."""
    lead_in, loop = preview_packets(preview)
    run = [(op.SetEndOfList, 0), (op.ExecuteList,)]
    again = [(op.ResetList,), loop, *run]
    return as_wire(dialect.preview_before(settings_), [lead_in, *run], again * (lists - 1))


def expected_engrave(settings_: ControllerSettings, mark, *, from_preview: bool) -> list:
    """A whole mark job. From a preview it begins with StopExecute and the harmless list,
    which brings the beam home from wherever the red dot was stopped; from idle, after a
    list that ran to its end at the centre, with neither. Then, in both dialects, a chunk
    is: ResetList, its packets (each committed), what arms it (galvoplotter: output bit 0;
    nothing that can emit, in either dialect), what opens the oscillator, then ExecuteList.
    After every chunk but the last comes the oscillator-off, then GetMarkTime(3).

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the host's Fiber_SetMo(1)
    is now the very last write before each chunk's ExecuteList (``dialect.chunk_open``), and
    the oscillator-off after a chunk (``dialect.chunk_after``) is what closes it. Until then
    the chunk's own list opened and closed it in both dialects (the designer's ruling 1 of
    2026-11-16). In galvoplotter ``chunk_open`` is empty: its sequence is what it was. The
    sequence is still demanded whole and in order, one command more for each ezcad chunk,
    so this is as strict as before. ``test_ezcad_job_goes_out_as_the_oscillator_rule_writes_it``
    checks the same wire against a list written out by hand, not taken from dialect.py."""
    steps: list = []
    if from_preview:
        steps += [(op.StopExecute,), *dialect.harmless_list(settings_, FIELD)]
    steps += dialect.before_first_chunk(settings_)
    for index, chunk in enumerate(mark.chunks):
        steps += dialect.chunk_before(settings_)
        for packet in chunk.packets:
            steps += [packet, (op.SetEndOfList, 0)]
        steps += [*dialect.chunk_arm(settings_), *dialect.chunk_open(settings_), (op.ExecuteList,)]
        if index < len(mark.chunks) - 1:
            steps += dialect.chunk_after(settings_)
            steps.append((op.GetMarkTime, 3))  # each chunk's time; the last is in the table
    steps += dialect.after_last_chunk(settings_, FIELD)
    return as_wire(steps)


def expected_exit(settings_: ControllerSettings) -> list:
    return as_wire(dialect.exit_sequence(settings_, FIELD))


OFF_THEN_STOP = [(op.Fiber_SetMo, 0, 0, 0, 0, 0), (op.StopExecute, 0, 0, 0, 0, 0)]
"""How every stop begins: the oscillator off as the very next transfer, then StopExecute
(the designer's ruling 2 of 2026-11-16). The contract's table has StopExecute first. A
stopped list no longer closes the oscillator itself, so with that order a host that died
right after StopExecute left it on."""

OPEN = full((op.Fiber_SetMo, 1))
"""Added 2026-11-18 (the oscillator, EZCAD2's way): the host's oscillator-on in six words,
exactly as the oscillator rule admits it. Only the ezcad dialect sends it: once for each
chunk, as the very last write before that chunk's ExecuteList."""
OFF = full((op.Fiber_SetMo, 0))
"""The oscillator-off in six words. It begins every stop, every exit and the safe state, and
in ezcad it is what closes a chunk's oscillator once the chunk has ended."""
EXECUTE_LIST = full((op.ExecuteList,))
COMMIT = full((op.SetEndOfList, 0))
POLL = full((op.ReadPort,))


# ------------------------------------------------------- the host's oscillator (ezcad)


def host_oscillator_ons(sim: SimLmc, start: int = 0) -> list[int]:
    """Added 2026-11-18: where in ``sim.records`` (from ``start`` on) the board received a
    single Fiber_SetMo that is not all zeros."""
    return [
        index
        for index, record in enumerate(sim.records)
        if index >= start
        and record.kind == "single"
        and record.opcode == op.Fiber_SetMo
        and record.data != ZEROS
    ]


def left_open_by_the_host(records) -> bool:
    """Added 2026-11-18 (the oscillator, EZCAD2's way): whether, by this record of what the
    board received, the host left its oscillator open: the last single Fiber_SetMo in it is
    not all zeros. No ezcad list holds an oscillator command, so in that dialect, once
    ``open()`` has sent the safe state, this is the board's oscillator itself."""
    for record in reversed(records):
        if record.kind == "single" and record.opcode == op.Fiber_SetMo:
            return record.data != ZEROS
    return False


def check_the_host_oscillator_rule(rig: Rig) -> list[int]:
    """Added 2026-11-18 (the oscillator, EZCAD2's way): the contract's oscillator rule, read
    off the board's own record (its test 9). Every single Fiber_SetMo the board received
    that is not all zeros

    * is exactly ``OPEN``, and only in the ezcad dialect;
    * opens a whole chunk of the prepared mark job that has not run: since the last
      ResetList the board received that chunk's packets, in order, each followed by its
      SetEndOfList, and nothing else but status polls;
    * is followed at once, status polls included, by that chunk's ExecuteList, by a stop's
      oscillator-off, or by nothing at all (the host was lost);
    * and after that ExecuteList the board received nothing but status polls until the
      host's next oscillator command, which is the oscillator-off.

    One pass over the record. Returns where the ons are in ``rig.sim.records``."""
    chunks = {chunk.packets for chunk in rig.mark.chunks}
    ons: list[int] = []
    since_reset: list | None = None  # what arrived since the last ResetList, polls aside
    expect_run = False  # the record before this one was an oscillator-on
    in_window = False  # after an oscillator-on and its ExecuteList, before the next off
    for index, record in enumerate(rig.sim.records):
        words = None if record.kind == "list" else (record.opcode, *record.data)
        where = (rig.settings.dialect, index, words)
        if expect_run:
            assert words in (EXECUTE_LIST, OFF), where
            expect_run, in_window = False, words == EXECUTE_LIST
        elif in_window:
            if words is not None and words[0] == op.Fiber_SetMo:
                assert words == OFF, where
                in_window = False
            else:
                assert words == POLL, where
        if words is not None and words[0] == op.Fiber_SetMo and words != OFF:
            assert rig.settings.dialect == "ezcad", where
            assert words == OPEN, where
            assert since_reset is not None, where
            packets = tuple(since_reset[0::2])
            assert packets in chunks, where
            assert since_reset[1::2] == [COMMIT] * len(packets), where
            ons.append(index)
            expect_run = True
        if words is not None and words[0] == op.ResetList:
            since_reset = []
        elif since_reset is not None and words != POLL:
            since_reset.append(record.data if words is None else words)
    return ons


def check_ezcad_oscillator_per_chunk(rig: Rig, *, chunks: int, pump_s: float) -> None:
    """Added 2026-11-18 (the oscillator, EZCAD2's way): what a whole ezcad session must show
    where the tests once demanded "the chunk's own list opened the oscillator".

    Every oscillator-on in the board's log is the host's ("single"), exactly one for each of
    the ``chunks`` chunks run, each sent as the rule says (``check_the_host_oscillator_rule``:
    the very last write before that chunk's ExecuteList). The next oscillator command after
    each is the host's oscillator-off, sent once the chunk had ended: it closes a span in
    which the oscillator was on with no list running, and every mark of the chunk ended
    before it. No such span lasts longer than one pump period (``pump_s``). And no mark
    begins sooner than the open-oscillator wait after its on."""
    sim = rig.sim
    ons = check_the_host_oscillator_rule(rig)
    assert len(ons) == chunks
    log = sim.mo_log
    opened = [position for position, change in enumerate(log) if change.value == 1]
    assert [log[position].source for position in opened] == ["single"] * chunks
    assert [log[position].time for position in opened] == [sim.records[i].time for i in ons]
    spans = sim.mo_idle_spans
    wait_s = rig.settings.open_mo_delay_ms / 1000
    for position in opened:
        on, off = log[position], log[position + 1]
        assert (off.value, off.source) == (0, "single")
        assert any(end == off.time for _, end in spans)  # no list ran: the chunk had ended
        marks = [e for e in sim.emissions if on.time <= e.start_time < off.time]
        assert marks
        assert min(e.start_time for e in marks) - on.time >= wait_s - 1e-9
        assert max(e.end_time for e in marks) <= off.time
    assert all(end - start <= pump_s + 1e-9 for start, end in spans)


def check_the_host_oscillator_after_a_cut(rig: Rig, *, alive: bool, where) -> bool:
    """Changed 2026-11-18 (the oscillator, EZCAD2's way): what the oscillator must be once
    nobody talks to the board any more and its lists have ended. Returns whether the cut fell
    inside a window of the host's oscillator, for the caller to count.

    Until 2026-11-18 the oscillator had to be off after every cut. In ezcad a cut between a
    chunk's delivered Fiber_SetMo(1) and the next delivered Fiber_SetMo(0) now leaves it
    on: the accepted trade-off. After every other cut it must still be off. Which of the
    two, the board's own record says (``left_open_by_the_host``), and the oscillator must be
    exactly that. Checked around it, so that an open window is the rule's and no other:
    every on went out as the rule says (``check_the_host_oscillator_rule``: after it only
    its chunk's ExecuteList and status polls); a window is left open only by a link that is
    cut off (a dead transport, or a host gone quiet in ENGRAVING); and nothing was marked
    after the window's chunk, though the oscillator is on: every emission had ended when the
    board was left idle with it on.

    Changed again after review (2026-11-18): and the link knows. Wherever a window is left
    open, ``oscillator_may_be_open`` says so, whatever cut the link off: the laser loop goes
    by it, after a failed transfer with the board still on USB, for its one attempt to close
    the oscillator (``the_stations_attempt``; the callers that sweep faults make it)."""
    sim = rig.sim
    assert not sim.running, where
    check_the_host_oscillator_rule(rig)
    window = left_open_by_the_host(sim.records)
    assert sim.mo_on is window, where
    if window:
        assert rig.link.oscillator_may_be_open, where
        assert not alive or rig.link.mode is LinkMode.ENGRAVING, where
        assert sim.mo_source == "single", where
        idle_from, idle_to = sim.mo_idle_spans[-1]
        assert idle_to == rig.clock.now(), where  # on, with no list running, ever since
        assert all(e.end_time <= idle_from for e in sim.emissions), where
    return window


# ======================================================================== construction


def test_new_link_is_closed_and_has_sent_nothing():
    rig = Rig()
    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.write_count == 0
    assert rig.sim.is_open is False


@pytest.mark.parametrize(
    "changes",
    [
        {"dialect": "ezcad2"},
        {"red_light_bit": 0},
        {"red_light_bit": 16},
        {"pedal_bit": 16},
        {"pedal_bit": True},
        {"pedal_pressed_level": 2},
        {"idle_input_word": 0x10000},
        {"board_serial": (0, 7)},
        {"board_serial": (0, 7, 6, -1)},
        {"standby": (70000, 20)},
        {"jump_speed_mm_s": 0.0},
    ],
)
def test_settings_that_cannot_be_used_are_refused_when_the_link_is_made(changes):
    with pytest.raises(ConfigError):
        Rig(**changes)


def test_modes_and_the_refusal_are_what_the_contract_names():
    assert [mode.value for mode in LinkMode] == ["closed", "idle", "preview", "engraving", "fault"]
    assert issubclass(StartRefused, StationError)
    assert not issubclass(StartRefused, ControllerError)


# ================================================================================ open


@pytest.mark.parametrize("name", DIALECTS)
def test_open_sends_the_safe_state_first_then_identify_init_and_the_harmless_list(name):
    rig = Rig(name)

    info = rig.link.open()

    assert rig.link.mode is LinkMode.IDLE
    assert wire(rig.sim) == expected_open(rig.settings)
    # The oscillator-off first, then StopExecute (ruling 2), the oscillator-off and the outputs.
    assert wire(rig.sim)[:4] == [*OFF_THEN_STOP, full((op.Fiber_SetMo, 0)), full((op.WritePort, 0))]
    assert rig.sim.init_complete
    assert not rig.sim.busy
    assert_left_safe(rig)
    assert bad_flags(rig.sim) == []
    assert emitting(rig.sim) == []
    assert isinstance(info, ControllerInfo)
    assert info.serial_words[:3] == (0, 0x0007, 0x0006)
    assert info.version_words[:3] == (0, 0x4C02, 0x0009)
    assert info.simulated is True


def test_open_switches_off_an_oscillator_and_outputs_that_were_left_on():
    rig = Rig()  # the simulator powers up with the oscillator on and every output high
    assert rig.sim.mo_on is True
    assert rig.sim.port_word == 0xFFFF

    rig.link.open()

    assert rig.sim.mo_log[0].value == 0
    assert rig.sim.port_log[0].value == 0
    assert_left_safe(rig)


def test_open_waits_the_init_pause_and_until_the_harmless_list_has_run():
    rig = Rig()
    rig.link.open()
    assert rig.clock.now() >= dialect.INIT_SETTLE_S
    assert rig.clock.now() < 0.2
    assert rig.sim.position == (CENTRE, CENTRE)


@pytest.mark.parametrize("name", DIALECTS)
def test_open_uploads_the_correction_table(name):
    entries = tuple((index % 300, 0x8000 | (index % 7)) for index in range(ENTRIES))
    cor = CorTable(entries=entries, units_per_mm=512.0, layout="int", sha256="0" * 64)
    rig = Rig(name, cor=cor)

    rig.link.open()

    assert wire(rig.sim) == expected_open(rig.settings, cor)
    assert (rig.sim.cor_mode, rig.sim.cor_lines) == (1, ENTRIES)
    assert rig.sim.init_complete
    # No reply is read for any of the 4,225 correction lines. (The count was under 60
    # until the harmless list's jump home said the longest length there is: the simulated
    # board takes 64 ms for it, and open() polls once a millisecond until it has ended.)
    assert rig.sim.read_count < 150


def test_open_twice_is_refused_and_sends_nothing_more():
    rig = Rig()
    rig.link.open()
    sent = rig.sim.write_count

    with pytest.raises(ControllerError):
        rig.link.open()

    assert rig.link.mode is LinkMode.IDLE
    assert rig.sim.write_count == sent


def test_open_with_no_controller_on_usb_says_so_and_stays_closed():
    rig = Rig()
    rig.sim.vanish()

    with pytest.raises(ControllerNotFound):
        rig.link.open()

    assert rig.link.mode is LinkMode.CLOSED


def test_open_can_be_tried_again_after_it_failed():
    rig = Rig(faults=SimFaults(fail_write=5))
    with pytest.raises(ControllerError):
        rig.link.open()
    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.is_open is False

    rig.sim.faults = SimFaults()
    rig.link.open()
    assert rig.link.mode is LinkMode.IDLE


# ----------------------------------------------------------------------- board serial


def test_right_board_serial_is_accepted_whatever_the_status_word_says():
    # A GetSerialNo reply is 0, two data words and the status word. Only the first three
    # identify the board; the status changes from moment to moment.
    rig = Rig(board_serial=(0, 0x0007, 0x0006, 0xFFFF))
    rig.link.open()
    assert rig.link.mode is LinkMode.IDLE


@pytest.mark.parametrize("name", DIALECTS)
def test_wrong_board_serial_closes_the_link_before_anything_else_is_sent(name):
    rig = Rig(name, board_serial=(0, 0x0007, 0x0006, 0), faults=SimFaults(wrong_serial=True))

    with pytest.raises(ControllerError, match="serial"):
        rig.link.open()

    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.is_open is False
    # The safe state went out first, as on every connect, then the question. The name is
    # from when nothing followed. The designer's ruling 11 of 2026-11-16: if open() gives
    # up for any reason after the device was claimed, it still attempts oscillator off,
    # outputs off and the harmless list, once, and then closes. (A serial that reads wrong
    # may be our own board seen through a reply left over from before: defect SP-4.) So the
    # exit sequence follows, without its ExecuteList: no list is run on a board that this
    # session has not set up. Nothing of init is sent, and the version is not asked.
    exit_steps = [
        step for step in dialect.exit_sequence(rig.settings, FIELD) if step != (op.ExecuteList,)
    ]
    assert wire(rig.sim) == as_wire(
        dialect.safe_state(rig.settings), [(op.GetSerialNo,)], exit_steps
    )
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    assert rig.sim.memory == tuple(iter_packet(dialect.harmless_packet(rig.settings, FIELD)))
    assert not rig.sim.running
    assert bad_flags(rig.sim) == []


def test_board_serial_is_not_checked_when_none_is_configured():
    rig = Rig(faults=SimFaults(wrong_serial=True))
    info = rig.link.open()
    assert info.serial_words[:3] == (0, 0x0007 ^ 0xFFFF, 0x0006 ^ 0xFFFF)


# ------------------------------------------------------------------- failures in open


def reference_open(name: str, cor=None) -> tuple[int, int]:
    rig = Rig(name, cor=cor)
    rig.link.open()
    return rig.sim.write_count, rig.sim.read_count


OPEN_FAULTS = ("fail_write", "vanish_at_write", "fail_read", "vanish_at_read")
OPEN_GARBLES = ("short_reply_at", "all_ones_reply_at")


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("kind", [*OPEN_FAULTS, *OPEN_GARBLES])
def test_failure_at_any_transfer_of_open_leaves_the_link_closed(name, kind):
    writes, reads = reference_open(name)
    count = reads if "read" in kind or "reply" in kind else writes
    for index in range(1, count + 1):
        rig = Rig(name, faults=SimFaults(**{kind: index}))

        with pytest.raises(ControllerError):
            rig.link.open()

        assert rig.link.mode is LinkMode.CLOSED, (kind, index)
        assert rig.sim.is_open is False
        assert emitting(rig.sim) == []
        assert rig.sim.emissions == ()
        sent = rig.sim.write_count
        for call in (rig.link.pump, rig.link.poll, rig.link.start_preview):
            with pytest.raises(ControllerError):
                call()
        assert rig.sim.write_count == sent


def test_failure_inside_the_correction_table_leaves_the_link_closed():
    cor = CorTable(entries=((1, 2),) * ENTRIES, units_per_mm=512.0, layout="int", sha256="0" * 64)
    for index in (8, 9, 2000, 4232, 4233):
        rig = Rig(cor=cor, faults=SimFaults(fail_write=index))
        with pytest.raises(ControllerError):
            rig.link.open()
        assert rig.link.mode is LinkMode.CLOSED
        assert rig.sim.is_open is False
        assert rig.sim.write_count == index  # nothing was tried after the failed write


def test_open_gives_up_when_the_controller_never_becomes_ready():
    rig = Rig(faults=SimFaults(never_ready=True))

    with pytest.raises(ControllerTimeout):
        rig.link.open()

    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.is_open is False
    assert not any(record.kind == "list" for record in rig.sim.records)
    assert rig.clock.now() < 1.0


def test_open_gives_up_when_the_controller_stays_busy():
    rig = Rig(faults=SimFaults(busy_forever=True))

    with pytest.raises(ControllerTimeout):
        rig.link.open()

    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.is_open is False
    # It waited the contract's one second, no longer; then its exit sequence waited, as
    # every exit sequence now does (lmc D3), up to STOP_IDLE_WAIT_S more for the board to
    # stop being busy before it loaded the harmless list. (Until D3 the bound was 1.2 s.)
    assert 1.0 <= rig.clock.now() < 1.2 + link.STOP_IDLE_WAIT_S


# ================================================================================ poll


def test_poll_reads_the_inputs_and_the_status_once():
    rig = Rig().ready()
    reads = rig.sim.read_count

    sample = rig.link.poll()

    assert isinstance(sample, PortSample)
    assert sample == PortSample(inputs=IDLE_INPUTS, ready=True, busy=False, at=rig.clock.now())
    assert rig.sim.read_count == reads + 1
    assert rig.sim.records[-1].opcode == op.ReadPort

    rig.press()
    assert rig.link.poll().inputs == IDLE_INPUTS & ~(1 << PEDAL)


def test_poll_shows_busy_while_a_list_runs():
    rig = Rig().ready()
    rig.link.start_preview()
    rig.link.pump()
    assert rig.link.poll().busy is True


@pytest.mark.parametrize("kind", ["all_ones_reply_at", "short_reply_at"])
def test_poll_with_a_reply_that_makes_no_sense_is_a_fault(kind):
    rig = Rig().ready()
    rig.sim.faults = SimFaults(**{kind: rig.sim.read_count + 1})

    with pytest.raises(ControllerProtocolError):
        rig.link.poll()

    assert rig.link.mode is LinkMode.FAULT


@pytest.mark.parametrize("name", DIALECTS)
def test_poll_works_in_every_open_mode(name):
    rig = Rig(name).ready()
    assert rig.link.poll().busy is False
    rig.link.start_preview()
    assert rig.link.poll().inputs == IDLE_INPUTS
    rig.engrave()
    assert rig.link.poll().busy is True
    rig.finish()
    # Changed for the owner's decision of 2026-11-16: the engraving starts after the foot
    # has lifted, so the pedal reads released here (it read pressed, the foot still down).
    assert rig.link.poll().inputs == IDLE_INPUTS
    rig.press()
    assert rig.link.poll().inputs == IDLE_INPUTS & ~(1 << PEDAL)


# =================================================================== prepare and forget


def test_prepare_is_refused_unless_the_link_is_idle():
    rig = Rig()
    with pytest.raises(ControllerError):
        rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.ready()
    rig.link.start_preview()
    with pytest.raises(ControllerError):
        rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    assert rig.link.mode is LinkMode.PREVIEW


def tampered(job, chunk: int = 0, byte: int = 14):
    """The job with one byte of one packet changed, and its digest left as it was."""
    packets = list(job.chunks[chunk].packets)
    packets[0] = packets[0][:byte] + bytes([packets[0][byte] ^ 1]) + packets[0][byte + 1 :]
    chunks = list(job.chunks)
    chunks[chunk] = replace(chunks[chunk], packets=tuple(packets))
    return replace(job, chunks=tuple(chunks))


def rehashed(job):
    return replace(job, digest=compiler.job_digest(job.kind, job.dialect, job.chunks))


def with_mark_in_preview(preview, which: int = 0):
    """A "preview" one list of which holds one mark, with a digest that matches its bytes.
    The other list is as it was, so the mark is all that is wrong with it.

    Corrected 2026-11-19 (found in review): since the preview became two lists this built
    a job of the lead-in alone, which ``prepare`` refused for its shape before it ever
    reached the mark."""
    commands = [
        (opcode, *params) for opcode, params in iter_packet(preview.chunks[which].packets[0])
    ]
    real = [command for command in commands if command[0] != op.listEndOfList]
    real.append((op.listMarkTo, CENTRE, CENTRE, 0, 0))
    chunks = list(preview.chunks)
    chunks[which] = replace(preview.chunks[which], packets=build_packets(real))
    return rehashed(replace(preview, chunks=tuple(chunks)))


def bad_jobs(rig: Rig) -> dict:
    """Pairs of jobs that must not be accepted, by what is wrong with them."""
    other_plan = replace(rig.plan, digest="ef" * 32)
    other = Rig("galvoplotter" if rig.settings.dialect == "ezcad" else "ezcad")
    return {
        "a mark byte changed": (tampered(rig.mark), rig.preview, rig.plan, LIMITS),
        "a mark byte changed and rehashed": (
            rehashed(tampered(rig.mark, byte=12 * 12 + 2)),
            rig.preview,
            rig.plan,
            LIMITS,
        ),
        "a preview byte changed": (rig.mark, tampered(rig.preview), rig.plan, LIMITS),
        "a mark in the preview": (rig.mark, with_mark_in_preview(rig.preview), rig.plan, LIMITS),
        "a mark in the preview's loop list": (
            rig.mark,
            with_mark_in_preview(rig.preview, 1),
            rig.plan,
            LIMITS,
        ),
        "the mark job as the preview": (rig.mark, rig.mark, rig.plan, LIMITS),
        "the preview as the mark job": (rig.preview, rig.preview, rig.plan, LIMITS),
        "another plan": (rig.mark, rig.preview, other_plan, LIMITS),
        "a preview of another plan": (
            rig.mark,
            replace(rig.preview, plan_digest="ef" * 32),
            rig.plan,
            LIMITS,
        ),
        "the other dialect's mark": (other.mark, rig.preview, rig.plan, LIMITS),
        "the other dialect's preview": (rig.mark, other.preview, rig.plan, LIMITS),
        "power over the limit": (rig.mark, rig.preview, rig.plan, MarkLimits(max_power_pct=40.0)),
        "longer than the limit": (rig.mark, rig.preview, rig.plan, MarkLimits(max_seconds=0.01)),
        "chunks in a list": (
            replace(rig.mark, chunks=list(rig.mark.chunks)),
            rig.preview,
            rig.plan,
            LIMITS,
        ),
        "not a job at all": ("mark", rig.preview, rig.plan, LIMITS),
    }  # fmt: skip


@pytest.mark.parametrize("name", DIALECTS)
def test_prepare_refuses_a_job_that_fails_verification_and_remembers_nothing(name):
    for what, arguments in bad_jobs(Rig(name)).items():
        rig = Rig(name)
        rig.link.open()
        sent = rig.sim.write_count

        with pytest.raises(PlanError):
            rig.link.prepare(*arguments)

        assert rig.link.mode is LinkMode.IDLE, what
        assert rig.sim.write_count == sent, what  # verification talks to nobody
        with pytest.raises(ControllerError):
            rig.link.start_preview()
        rig.release()
        with pytest.raises(StartRefused):
            rig.link.start_engrave(rig.permit())
        assert emitting(rig.sim) == [], what


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("which", [0, 1], ids=["the lead-in", "the loop list"])
def test_prepare_refuses_a_mark_in_either_list_of_the_preview_for_the_mark(name, which):
    """Added 2026-11-19 (found in review): the refusal is held to its reason. A mark in a
    preview list must be refused as a mark, in the lead-in and in the loop list, and not
    for something else that happens to be wrong with the job."""
    rig = Rig(name)
    rig.link.open()
    bad = with_mark_in_preview(rig.preview, which)
    assert len(bad.chunks) == 2
    assert bad.chunks[1 - which] is rig.preview.chunks[1 - which]

    with pytest.raises(
        PlanError,
        match=rf"Chunk {which}, command \d+ \(listMarkTo\) is not allowed in a preview list",
    ):
        rig.link.prepare(rig.mark, bad, rig.plan, LIMITS)
    with pytest.raises(ControllerError):
        rig.link.start_preview()
    assert emitting(rig.sim) == []


def test_failed_prepare_also_drops_what_was_prepared_before():
    rig = Rig().ready()

    with pytest.raises(PlanError):
        rig.link.prepare(tampered(rig.mark), rig.preview, rig.plan, LIMITS)

    with pytest.raises(ControllerError):
        rig.link.start_preview()


def test_forget_drops_the_prepared_jobs():
    rig = Rig().ready()
    rig.link.forget()

    with pytest.raises(ControllerError):
        rig.link.start_preview()
    rig.release()
    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())
    assert emitting(rig.sim) == []


def test_forget_is_refused_while_a_job_is_running():
    rig = Rig().ready()
    rig.link.start_preview()
    with pytest.raises(ControllerError):
        rig.link.forget()
    assert rig.link.mode is LinkMode.PREVIEW


class Shifty:
    """A job-like object whose chunks can be swapped after it was handed over."""

    def __init__(self, job) -> None:
        self.kind = job.kind
        self.dialect = job.dialect
        self.chunks = job.chunks
        self.digest = job.digest
        self.plan_digest = job.plan_digest


class ShiftyChunk:
    """A chunk-like object whose packets can be swapped after it was handed over."""

    def __init__(self, chunk) -> None:
        self.packets = chunk.packets


@pytest.mark.parametrize("name", DIALECTS)
def test_prepared_job_cannot_be_changed_afterwards(name):
    rig = Rig(name)
    rig.link.open()
    shifty = Shifty(rig.mark)
    rig.link.prepare(shifty, rig.preview, rig.plan, LIMITS)

    # After the check, the object starts showing a job with much more power in it.
    hot = compiled(
        rig.settings, make_plan([PlanPass("hot", replace(FILL, power_pct=100.0), rows(3))])
    )
    shifty.chunks = hot[0].chunks
    shifty.digest = hot[0].digest
    rig.engrave()
    rig.finish()

    assert packet_counts(rig) == {
        packet: 1 for chunk in rig.mark.chunks for packet in chunk.packets
    }
    assert {emission.power for emission in rig.sim.emissions} == {2048, 1024}


def corrupt_the_held_job(rig: Rig, which: str) -> None:
    """Change the digest of one of the jobs the link holds, as a fault in memory might.
    Nothing outside the link can do this; the test reaches in."""
    prepared = rig.link._prepared
    held = getattr(prepared, which)
    rig.link._prepared = replace(prepared, **{which: replace(held, digest="00" * 32)})


def test_digest_of_the_held_mark_job_is_checked_again_at_the_start():
    rig = Rig().ready()
    corrupt_the_held_job(rig, "mark")
    rig.release()

    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())

    assert rig.gate.calls == []
    assert emitting(rig.sim) == []
    with pytest.raises(ControllerError):
        rig.link.start_preview()  # the jobs were dropped


def test_digest_of_the_held_preview_is_checked_again_at_the_start():
    rig = Rig().ready()
    corrupt_the_held_job(rig, "preview")
    sent = rig.sim.write_count

    with pytest.raises(ControllerError):
        rig.link.start_preview()

    assert rig.sim.write_count == sent
    assert rig.link.mode is LinkMode.IDLE
    rig.release()
    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())  # the jobs were dropped


@pytest.mark.parametrize("name", DIALECTS)
def test_chunks_of_a_prepared_job_cannot_be_changed_afterwards(name):
    rig = Rig(name)
    rig.link.open()
    shifty = [ShiftyChunk(chunk) for chunk in rig.mark.chunks]
    rig.link.prepare(replace(rig.mark, chunks=tuple(shifty)), rig.preview, rig.plan, LIMITS)

    hot = compiled(
        rig.settings, make_plan([PlanPass("hot", replace(FILL, power_pct=100.0), rows(3))])
    )
    for chunk in shifty:
        chunk.packets = hot[0].chunks[0].packets
    rig.engrave()
    rig.finish()

    assert set(packet_counts(rig).values()) == {1}
    assert {emission.power for emission in rig.sim.emissions} == {2048, 1024}


# ============================================================================= preview


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_runs_the_lead_in_once_and_then_the_loop_list_again_and_again(name):
    # Until 2026-11-19: "runs the same list again and again", the one list that went home
    # to the centre at its end. Now the lead-in once, then the loop list, which stays on
    # the outline.
    rig = Rig(name).ready()
    start = len(rig.sim.records)

    rig.link.start_preview()
    assert rig.link.mode is LinkMode.PREVIEW
    assert wire(rig.sim, start) == as_wire(dialect.preview_before(rig.settings))  # no upload yet

    results = rig.pump(0.45)

    loops = results[-1].loops
    assert loops >= 3
    assert [result.loops for result in results] == sorted(result.loops for result in results)
    assert {result.activity for result in results} == {Activity.PREVIEWING}
    assert not any(result.finished for result in results)
    assert wire(rig.sim, start) == expected_preview(rig.settings, rig.preview, lists=loops + 1)
    lead_in, loop = preview_packets(rig.preview)
    sent = [step for step in wire(rig.sim, start) if isinstance(step, bytes)]
    assert sent == [lead_in, *[loop] * loops]
    assert rig.sim.port_word == LIGHT
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_no_preview_ever_emits_or_opens_the_oscillator(name):
    rig = Rig(name).ready()
    rig.link.start_preview()
    rig.pump(0.3)
    rig.link.stop("the pedal was tapped")
    rig.link.start_preview()
    rig.pump(0.3)
    rig.link.close()

    assert rig.sim.emissions == ()
    assert emitting(rig.sim) == []
    assert all(change.value == 0 for change in rig.sim.mo_log)
    assert bad_flags(rig.sim) == []
    assert rig.gate.calls == []


@pytest.mark.parametrize("name", DIALECTS)
def test_the_red_dot_traces_the_outline(name):
    rig = Rig(name).ready()
    rig.link.start_preview()
    seen = set()
    for _ in range(300):
        rig.link.pump()
        rig.clock.sleep(0.001)
        seen.add(rig.sim.position)
    corners = {dialect.to_galvo(point, FIELD) for point in SQUARE}
    assert corners <= seen


def test_start_preview_needs_an_idle_link_and_a_prepared_job():
    rig = Rig()
    with pytest.raises(ControllerError):
        rig.link.start_preview()  # closed
    rig.link.open()
    with pytest.raises(ControllerError):
        rig.link.start_preview()  # nothing prepared
    assert rig.link.mode is LinkMode.IDLE
    rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.link.start_preview()
    sent = rig.sim.write_count
    with pytest.raises(ControllerError):
        rig.link.start_preview()  # already previewing
    assert rig.sim.write_count == sent
    assert rig.link.mode is LinkMode.PREVIEW


def test_start_preview_stops_a_list_that_is_still_running():
    # A commissioning jump list is still running when the preview is asked for.
    rig = Rig().ready()
    rig.link.run_jump_list(rig.preview)
    assert rig.sim.running
    start = len(rig.sim.records)

    rig.link.start_preview()

    assert wire(rig.sim, start)[0] == full((op.StopExecute,))
    rig.pump(0.3)
    assert bad_flags(rig.sim) == []


def test_pump_does_nothing_while_idle():
    rig = Rig().ready()
    sent = rig.sim.write_count
    result = rig.link.pump()
    assert result.activity is Activity.IDLE
    assert not result.finished
    assert rig.sim.write_count == sent


def test_pump_is_refused_on_a_closed_link():
    with pytest.raises(ControllerError):
        Rig().link.pump()


# ================================================================== a whole session


@pytest.mark.parametrize("name", DIALECTS)
def test_whole_session_sends_exactly_the_dialects_sequences(name):
    rig = Rig(name)
    link_ = rig.link

    # Connect.
    link_.open()
    link_.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    after_open = len(rig.sim.records)
    assert wire(rig.sim) == expected_open(rig.settings)

    # The red dot, for several loops.
    link_.start_preview()
    previewing = rig.pump(0.35)
    lists = previewing[-1].loops + 1
    assert lists >= 3
    after_preview = len(rig.sim.records)
    assert wire(rig.sim, after_open) == expected_preview(rig.settings, rig.preview, lists)
    assert rig.sim.emissions == ()

    # The pedal is held: engrave, to the end.
    rig.release()
    link_.start_engrave(rig.permit())
    assert link_.mode is LinkMode.ENGRAVING
    marking = rig.finish()
    after_engrave = len(rig.sim.records)
    assert len(rig.mark.chunks) >= 4
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the expected sequence now
    # has the host's Fiber_SetMo(1) before each chunk's ExecuteList and its Fiber_SetMo(0)
    # after each chunk (see expected_engrave). It is still demanded whole and in order.
    assert wire(rig.sim, after_preview) == expected_engrave(
        rig.settings, rig.mark, from_preview=True
    )
    assert link_.mode is LinkMode.IDLE
    assert [result.finished for result in marking].count(True) == 1
    assert marking[-1].finished
    assert marking[-1].progress == 1.0
    assert link_.pump().finished is False  # reported exactly once

    # What the board did: the plan's lines, each once, in order, with the oscillator on.
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)
    assert all(e.mo_on for e in rig.sim.emissions)
    assert bad_flags(rig.sim) == []
    assert packet_counts(rig) == {
        packet: 1 for chunk in rig.mark.chunks for packet in chunk.packets
    }
    assert len(rig.gate.calls) == 1
    assert rig.gate.calls[0][1] == rig.mark.digest
    if name == "ezcad":
        # Added 2026-11-18 (the oscillator, EZCAD2's way): the host opened the oscillator
        # once for each chunk, as the very last write before its ExecuteList, and closed it
        # once the chunk had ended, within one pump period; the first mark of each chunk
        # came at least the open-oscillator wait after its on. Nothing else opened it.
        check_ezcad_oscillator_per_chunk(rig, chunks=len(rig.mark.chunks), pump_s=0.01)
    rig.leave_alone(0.05)
    assert_left_safe(rig)

    # Disconnect.
    link_.close()
    assert link_.mode is LinkMode.CLOSED
    assert rig.sim.is_open is False
    assert wire(rig.sim, after_engrave) == expected_exit(rig.settings)
    rig.leave_alone(0.05)
    assert_left_safe(rig)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize(
    "options",
    [
        SimOptions(transfer_s=0.0003),  # every transfer takes time, as on a real bus
        SimOptions(transfer_s=0.002),  # a slow bus
        SimOptions(ready_clear_s=0.003),  # a board that takes longer to accept a packet
        SimOptions(underrun="end", stop_mid_vector="cut"),  # the other guesses about the board
        SimOptions(speed_tick_ms=1.0),  # a board that counts 1 ms after all
    ],
    ids=["bus", "slow bus", "slow ready", "other board", "1 ms tick"],
)
def test_whole_session_on_boards_and_buses_that_behave_otherwise(name, options):
    rig = Rig(name, plan=SESSION_PLAN, options=options)
    rig.link.open()
    rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.link.start_preview()
    previewing = rig.pump(0.4)
    assert previewing[-1].loops >= 2
    rig.release()
    rig.link.start_engrave(rig.permit())
    rig.finish()
    rig.link.close()

    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(SESSION_PLAN)
    assert all(e.mo_on for e in rig.sim.emissions)
    assert bad_flags(rig.sim) == []
    assert set(packet_counts(rig).values()) == {1}
    if name == "ezcad":
        # Added 2026-11-18 (the oscillator, EZCAD2's way): on these buses and boards too,
        # the host opened each chunk's oscillator as the rule says, once for each chunk.
        assert len(check_the_host_oscillator_rule(rig)) == len(rig.mark.chunks)
    rig.leave_alone(0.2)
    assert_left_safe(rig)


@pytest.mark.parametrize("name", DIALECTS)
def test_engraving_uses_each_pass_with_its_own_laser_settings(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.finish()

    fill, outline = rig.sim.emissions[:12], rig.sim.emissions[12:]
    assert {(e.power, e.q_switch_period) for e in fill} == {(2048, 500)}
    assert {(e.power, e.q_switch_period) for e in outline} == {(1024, 400)}
    assert len(outline) == 1


@pytest.mark.parametrize("name", DIALECTS)
def test_pump_reports_progress_and_the_time_the_controller_measured(name):
    rig = Rig(name).ready()
    rig.engrave()
    started = rig.clock.now()
    results = rig.finish()

    progress = [result.progress for result in results]
    assert progress == sorted(progress)
    assert progress[0] == 0.0
    assert progress[-1] == 1.0
    chunks = len(rig.mark.chunks)
    assert set(progress) == {done / chunks for done in range(chunks + 1)}  # finished over all
    assert {result.activity for result in results} == {Activity.MARKING}
    assert all(result.mark_seconds is None for result in results[:-1])
    # The sum of what the board reported for every chunk, each rounded to its 10 us: no
    # more than the estimate, no more than the time that went by, and most of it.
    measured = results[-1].mark_seconds
    rounding = 1e-5 * len(rig.mark.chunks)
    assert 0.6 * rig.mark.est_seconds < measured <= rig.mark.est_seconds + rounding
    assert measured < rig.clock.now() - started


@pytest.mark.parametrize("name", DIALECTS)
def test_next_chunk_is_begun_only_after_the_one_before_has_ended(name):
    rig = Rig(name).ready()
    rig.engrave()
    while rig.link.mode is LinkMode.ENGRAVING:
        was_running = rig.sim.running
        before = len(rig.sim.records)
        rig.link.pump()
        if was_running:
            # While a chunk ran, this call may only have asked how things stand.
            assert wire(rig.sim, before) == []
        rig.clock.sleep(0.002)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_job_can_be_engraved_from_idle_without_a_preview(name):
    rig = Rig(name).ready()
    start = len(rig.sim.records)
    rig.engrave()
    rig.finish()

    # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the expected sequence now
    # has the host's Fiber_SetMo(1) before each chunk's ExecuteList and its Fiber_SetMo(0)
    # after each chunk (see expected_engrave). It is still demanded whole and in order.
    assert wire(rig.sim, start) == expected_engrave(rig.settings, rig.mark, from_preview=False)
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)


@pytest.mark.parametrize("name", DIALECTS)
def test_job_is_engraved_at_most_once_for_each_prepare(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.finish()
    marks = len(rig.sim.emissions)

    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())  # the pedal is still down, the permit fresh
    with pytest.raises(ControllerError):
        rig.link.start_preview()

    rig.leave_alone(0.5)
    assert len(rig.sim.emissions) == marks
    assert max(packet_counts(rig).values()) == 1
    assert len(rig.gate.calls) == 1


def test_start_engrave_while_engraving_is_refused_and_disturbs_nothing():
    rig = Rig().ready()
    rig.engrave()
    sent = rig.sim.write_count

    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())

    assert rig.sim.write_count == sent
    assert rig.link.mode is LinkMode.ENGRAVING
    rig.finish()
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)


# ------------------------------------------------------------ uploads of several packets


@pytest.mark.parametrize("name", DIALECTS)
def test_chunk_of_several_packets_is_uploaded_at_most_four_packets_a_call(name):
    # Each transfer takes 0.3 ms here, as on a real bus, so READY comes back between two
    # packets of one call.
    rig = Rig(name, plan=BIG_PLAN, max_chunk_s=1.0, options=SimOptions(transfer_s=0.0003))
    rig.ready()
    assert [len(chunk.packets) for chunk in rig.mark.chunks] == [1, 6]
    rig.engrave()
    rig.pump_until(lambda: not rig.sim.running)

    per_call = []
    while not rig.sim.running:
        before = len(rig.sim.records)
        rig.link.pump()
        per_call.append(sum(1 for record in rig.sim.records[before:] if record.kind == "list"))
        rig.clock.sleep(0.01)
    assert per_call == [4, 2]

    rig.finish()
    assert len(rig.sim.emissions) == 1401
    assert bad_flags(rig.sim) == []
    assert max(packet_counts(rig).values()) == 1


@pytest.mark.parametrize("name", DIALECTS)
def test_packets_wait_for_ready_one_pump_call_after_another(name):
    # With transfers that take no time, READY cannot come back inside one call: one packet
    # goes out per call, and never while READY is clear.
    rig = Rig(name, plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()
    rig.pump_until(lambda: not rig.sim.running)

    per_call = []
    while not rig.sim.running:
        before = len(rig.sim.records)
        rig.link.pump()
        per_call.append(sum(1 for record in rig.sim.records[before:] if record.kind == "list"))
        if not rig.sim.running:
            assert rig.sim.mo_on is False  # nothing opens the oscillator during an upload
        rig.clock.sleep(0.01)
    assert per_call == [1, 1, 1, 1, 1, 1]
    rig.finish()
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_first_chunk_of_several_packets_is_uploaded_inside_start_engrave(name):
    plan = make_plan([PlanPass("outline", OUTLINE, (MarkPath(ZIGZAG),))], digest="12" * 32)
    rig = Rig(name, plan=plan, max_chunk_s=1.0).ready()
    assert [len(chunk.packets) for chunk in rig.mark.chunks] == [6]
    start = rig.clock.now()

    rig.engrave()

    assert rig.sim.running
    assert rig.clock.now() - start < 0.05  # five short waits for READY, a millisecond each
    rig.finish()
    assert len(rig.sim.emissions) == 1400
    assert bad_flags(rig.sim) == []


# ====================================================================== start refused


def refusals():
    """Ways a start must be refused: what to do to the rig, and whether the gate is asked."""
    return {
        "a stale permit": (lambda rig: rig.link.start_engrave(rig.permit(age_s=0.51)), False),
        "a permit from the future": (
            lambda rig: rig.link.start_engrave(rig.permit(age_s=-0.1)),
            False,
        ),
        "a permit with no time": (
            lambda rig: rig.link.start_engrave(replace(rig.permit(), issued_at=math.nan)),
            False,
        ),
        "not a permit": (lambda rig: rig.link.start_engrave("go"), False),
        # Was "the pedal released" until the owner's decision of 2026-11-16: the laser now
        # starts on the release after the hold, so a pedal still pressed is refused.
        "the pedal still pressed": (
            lambda rig: (rig.press(), rig.link.start_engrave(rig.permit())),
            False,
        ),
        "another input bit moved": (
            lambda rig: (rig.sim.set_input(15, 0), rig.link.start_engrave(rig.permit())),
            False,
        ),
        "a laser alarm bit": (
            lambda rig: (rig.sim.set_input(0, 1), rig.link.start_engrave(rig.permit())),
            False,
        ),
        "a permit for another job": (
            lambda rig: rig.link.start_engrave(rig.permit(digest="00" * 32)),
            False,
        ),
        "the gate says no": (lambda rig: rig.link.start_engrave(rig.permit()), True),
    }  # fmt: skip


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("previewing", [False, True], ids=["from idle", "from preview"])
@pytest.mark.parametrize("what", list(refusals()))
def test_start_that_fails_a_check_is_refused_with_nothing_sent_that_could_emit(
    name, previewing, what
):
    attempt, gate_asked = refusals()[what]
    rig = Rig(name, answer=what != "the gate says no").ready()
    if previewing:
        rig.link.start_preview()
        rig.pump(0.05)
    rig.release()

    with pytest.raises(StartRefused):
        attempt(rig)

    assert rig.link.mode is LinkMode.IDLE
    assert emitting(rig.sim) == []
    assert bool(rig.gate.calls) is gate_asked
    rig.leave_alone(0.5)
    assert rig.sim.emissions == ()
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    assert not rig.sim.running
    assert bad_flags(rig.sim) == []
    # The controller was put in its safe state: the last commands are those, or the whole
    # exit sequence when a preview had to be stopped.
    tail = expected_exit(rig.settings) if previewing else as_wire(dialect.safe_state(rig.settings))
    assert wire(rig.sim)[-len(tail) :] == tail


@pytest.mark.parametrize("answer", [False, None, 1, "yes", object()])
def test_gate_must_answer_true_and_nothing_else(answer):
    rig = Rig(answer=answer).ready()
    rig.release()
    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())
    assert emitting(rig.sim) == []


@pytest.mark.parametrize("error", [InterlockError("forged"), RuntimeError("boom")])
def test_gate_that_raises_is_a_refusal(error):
    rig = Rig(answer=error).ready()
    rig.release()
    with pytest.raises(StartRefused) as refusal:
        rig.link.start_engrave(rig.permit())
    assert refusal.value.__cause__ is error
    assert rig.link.mode is LinkMode.IDLE
    assert emitting(rig.sim) == []


def test_checks_are_made_in_order_and_stop_at_the_first_that_fails():
    # A stale permit: the pedal is not even read. A pressed pedal: the gate is not asked.
    # (Changed for the owner's decision of 2026-11-16: it was a released pedal.)
    rig = Rig().ready()
    start = len(rig.sim.records)
    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit(age_s=1.0))
    assert not any(record.opcode == op.ReadPort for record in rig.sim.records[start:])

    rig.press()
    start = len(rig.sim.records)
    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())  # the pedal is still down
    assert [r.opcode for r in rig.sim.records[start:]].count(op.ReadPort) == 1
    assert rig.gate.calls == []


PEDAL_STILL_PRESSED = (
    "The pedal still reads pressed: the laser starts only once the foot has lifted."
)
PEDAL_NOT_SET_UP = "The pedal has not been set up, so the laser cannot be started."


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("previewing", [False, True], ids=["from idle", "from preview"])
def test_a_start_with_the_pedal_still_pressed_is_refused_in_a_plain_sentence(name, previewing):
    # Added for the owner's decision of 2026-11-16 (ruling 6): the start's last pedal check
    # flips. The laser fires on the release after the completed hold, so the link's own
    # reading must show the pedal released; pressed, the start is refused before the gate
    # is asked, with nothing sent that could emit.
    rig = Rig(name).ready()
    if previewing:
        rig.link.start_preview()
        rig.pump(0.05)
    rig.press()
    start = len(rig.sim.records)

    with pytest.raises(StartRefused) as refused:
        rig.link.start_engrave(rig.permit())

    assert str(refused.value) == PEDAL_STILL_PRESSED
    assert rig.gate.calls == []
    assert emitting(rig.sim, start) == []
    assert rig.link.mode is LinkMode.IDLE
    assert list_starts_of_marks(rig) == []

    # The same job starts once the foot has lifted.
    rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.release()
    rig.link.start_engrave(rig.permit())
    assert rig.link.mode is LinkMode.ENGRAVING
    assert rig.finish()[-1].finished


def list_starts_of_marks(rig: Rig) -> list[float]:
    """When the board was told to run a list holding a packet of the mark job."""
    packets = {packet for chunk in rig.mark.chunks for packet in chunk.packets}
    starts, last = [], None
    for record in rig.sim.records:
        if record.kind == "list":
            last = record.data
        elif record.opcode == op.ResetList:
            last = None
        elif record.opcode == op.ExecuteList and last in packets:
            starts.append(record.time)
    return starts


def test_permit_at_the_age_limit_is_still_good():
    # Until 2026-11-16 this was test_permit_exactly_half_a_second_old_is_still_good. The
    # contract's step 1 says "at most 0.5 s" and, in the same breath, "first light within
    # half a second of the operator's hold completing, or not at all". A permit 0.5 s old
    # cannot give first light within 0.5 s: the upload, the jump and the open-oscillator
    # wait come after the check (the safety verifier's defect SP-9). So the age limit is
    # 0.5 s less the 0.1 s a start may take.
    assert (link.FIRST_LIGHT_S, link.START_ALLOWANCE_S) == (0.5, 0.1)
    assert link.PERMIT_MAX_AGE_S == 0.4
    rig = Rig().ready()
    rig.release()
    rig.link.start_engrave(rig.permit(age_s=0.4))
    assert rig.link.mode is LinkMode.ENGRAVING
    permit, digest, now = rig.gate.calls[0]
    assert (digest, now) == (rig.mark.digest, rig.clock.now())
    assert permit.nonce == "nonce-1"


@pytest.mark.parametrize("age_s", [0.401, 0.45, 0.5])
def test_permit_too_old_to_give_first_light_in_half_a_second_is_refused(age_s):
    rig = Rig().ready()
    rig.release()
    with pytest.raises(StartRefused, match="not fresh"):
        rig.link.start_engrave(rig.permit(age_s=age_s))
    assert rig.gate.calls == []
    assert emitting(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("age_s", [0.0, 0.2, 0.39, 0.4])
def test_first_light_comes_within_half_a_second_of_the_permit(name, age_s):
    rig = Rig(name, options=SimOptions(transfer_s=0.0005)).ready()
    rig.release()
    permit = rig.permit(age_s=age_s)
    rig.link.start_engrave(permit)
    rig.leave_alone(0.2)
    assert rig.sim.emissions
    assert rig.sim.emissions[0].start_time - permit.issued_at <= link.FIRST_LIGHT_S


@pytest.mark.parametrize("name", DIALECTS)
def test_start_that_cannot_reach_execute_list_in_time_marks_nothing(name):
    # A bus so slow that the start alone takes the permit past its half second: 20 ms a
    # transfer. The chunk is in the board by then, but it is never started; the link
    # faults, and the exit sequence writes the harmless list over it.
    rig = Rig(name, options=SimOptions(transfer_s=0.02)).ready()
    rig.release()
    permit = rig.permit(age_s=0.39)

    with pytest.raises(ControllerTimeout, match="half a second"):
        rig.link.start_engrave(permit)

    assert rig.link.mode is LinkMode.FAULT
    assert rig.gate.said_yes  # all four checks had passed: this is the board being slow
    started = [record for record in rig.sim.records if record.opcode == op.ExecuteList]
    assert len(started) == 2  # the harmless lists of open() and of the exit: never the chunk
    rig.leave_alone(1.0)
    assert rig.sim.emissions == ()
    assert all(change.value == 0 for change in rig.sim.mo_log)
    assert_left_safe(rig)


@pytest.mark.parametrize("level", [0, 1], ids=["pressed", "released"])
@pytest.mark.parametrize("changes", [{"pedal_bit": None}, {"pedal_pressed_level": None}])
def test_start_is_refused_while_the_pedal_is_not_configured(changes, level):
    # Both levels since the owner's decision of 2026-11-16: an unset pedal means no,
    # whatever the input reads, with a sentence of its own.
    rig = Rig(**changes).ready()
    rig.sim.set_input(PEDAL, level)
    with pytest.raises(StartRefused, match=PEDAL_NOT_SET_UP):
        rig.link.start_engrave(rig.permit())
    assert rig.gate.calls == []
    assert emitting(rig.sim) == []


def test_start_without_an_idle_word_checks_the_pedal_bit_alone():
    rig = Rig(idle_input_word=None).ready()
    rig.sim.set_input(15, 0)  # with no rest pattern recorded this cannot be told apart
    rig.engrave()
    assert rig.link.mode is LinkMode.ENGRAVING


@pytest.mark.parametrize("level", [0, 1])
def test_pedal_level_follows_the_settings(level):
    # Flipped for the owner's decision of 2026-11-16: refused at the pressed level, started
    # at the other.
    rig = Rig(pedal_pressed_level=level, idle_input_word=None).ready()
    rig.sim.set_input(PEDAL, level)
    with pytest.raises(StartRefused, match=PEDAL_STILL_PRESSED):
        rig.link.start_engrave(rig.permit())
    rig.sim.set_input(PEDAL, 1 - level)
    rig.link.start_engrave(rig.permit())
    assert rig.link.mode is LinkMode.ENGRAVING


@pytest.mark.parametrize("name", DIALECTS)
def test_start_without_a_prepared_job_is_refused(name):
    rig = Rig(name)
    rig.link.open()
    rig.release()

    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())

    assert rig.link.mode is LinkMode.IDLE
    assert emitting(rig.sim) == []
    assert rig.gate.calls == []


def test_start_on_a_closed_link_is_an_error_and_sends_nothing():
    rig = Rig()
    with pytest.raises(ControllerError):
        rig.link.start_engrave(rig.permit())
    assert rig.sim.write_count == 0


@pytest.mark.parametrize("name", DIALECTS)
def test_refused_start_keeps_the_prepared_job_for_the_next_try(name):
    # Changed for the owner's decision of 2026-11-16: the refusal is now for a pedal that is
    # still pressed (it was for a pedal that was up).
    rig = Rig(name).ready()
    rig.press()
    with pytest.raises(StartRefused, match="still reads pressed"):
        rig.link.start_engrave(rig.permit())  # the foot has not lifted

    rig.link.start_preview()
    rig.pump(0.1)
    rig.engrave()
    rig.finish()
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)


# ========================================================================= fast start


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("previewing", [False, True], ids=["from idle", "from preview"])
def test_first_mark_runs_within_a_tenth_of_a_second_of_the_call(name, previewing):
    rig = Rig(name, options=SimOptions(transfer_s=0.0003)).ready()
    if previewing:
        rig.link.start_preview()
        rig.pump(0.05)
    rig.release()
    permit = rig.permit()
    called = rig.clock.now()
    start = len(rig.sim.records)
    writes = rig.sim.write_count

    rig.link.start_engrave(permit)

    returned = rig.clock.now()
    assert rig.sim.running  # the first chunk was sent and started inside the call
    sent = wire(rig.sim, start)  # without the status polls
    if previewing:
        # The red-dot list is stopped wherever it is, so the harmless list first brings the
        # beam home (ruling 5), and only then is the chunk sent, whose first jump is
        # measured from the centre. Its jump says the longest length there is, which the
        # simulated board takes 64 ms for (65,535 units at 1310 a tick); the link polls
        # once a millisecond until it has ended.
        assert sent[:5] == as_wire([(op.StopExecute,)], dialect.harmless_list(rig.settings, FIELD))
        assert len(sent) <= 5 + 8
        assert 0.064 < returned - called < 0.09
    else:
        assert len(sent) <= 8  # a handful of transfers
        assert rig.sim.write_count - writes <= 12  # polls and all
        assert returned - called < 0.02
    rig.leave_alone(0.1)
    assert rig.sim.emissions, "nothing was marked in the first 100 ms"
    assert rig.sim.emissions[0].start_time - called < 0.1
    # The list opened the oscillator itself, and it had its 8 ms before the first mark.
    # (Since 2026-11-18 that is galvoplotter's way; ezcad's follows.)
    (opened,) = [change for change in rig.sim.mo_log if change.value == 1]
    if name == "galvoplotter":
        assert opened.source == "list"
    else:
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the host opens it, with
        # Fiber_SetMo(1) as the very last transfer before the chunk's ExecuteList, status
        # polls included, and nothing else opens it. It must still have its full 8 ms
        # before the first mark, so this is as strict as before.
        assert opened.source == "single"
        (index,) = host_oscillator_ons(rig.sim, start)
        assert opened.time == rig.sim.records[index].time
        nxt = rig.sim.records[index + 1]
        assert (nxt.opcode, *nxt.data) == EXECUTE_LIST
        assert sent[-2:] == [OPEN, EXECUTE_LIST]
    assert rig.sim.emissions[0].start_time - opened.time >= 0.008 - 1e-9


@pytest.mark.parametrize("name", DIALECTS)
def test_red_pointer_goes_out_as_the_mark_starts(name):
    rig = Rig(name).ready()
    rig.link.start_preview()
    rig.pump(0.05)
    assert rig.sim.port_word == LIGHT
    changes = len(rig.sim.port_log)

    rig.engrave()

    assert rig.sim.port_word & LIGHT == 0
    rig.finish()
    assert len(rig.sim.port_log) > changes
    assert all(change.value & LIGHT == 0 for change in rig.sim.port_log[changes:])


# =============================================================================== stop


def stopped_safely(rig: Rig, marks_before: int | None = None) -> None:
    assert rig.link.mode is LinkMode.IDLE
    assert not rig.sim.running
    assert_left_safe(rig)
    assert wire(rig.sim)[-len(expected_exit(rig.settings)) :] == expected_exit(rig.settings)
    result = rig.link.pump()
    assert (result.activity, result.finished) == (Activity.IDLE, False)
    count = len(rig.sim.emissions)
    rig.leave_alone(1.0)
    assert len(rig.sim.emissions) == count
    if marks_before is not None:
        assert count == marks_before
    assert_left_safe(rig)
    assert bad_flags(rig.sim) == []
    # The job is gone: it can be neither resumed nor started again.
    rig.release()
    with pytest.raises(StartRefused):
        rig.link.start_engrave(rig.permit())
    assert max(packet_counts(rig).values()) <= 1


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_during_an_upload(name):
    rig = Rig(name, plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()
    rig.pump_until(lambda: not rig.sim.running)
    rig.link.pump()
    rig.clock.sleep(0.01)
    rig.link.pump()
    assert rig.sim.memory_can_emit  # two of the second chunk's six packets are in the board
    assert not rig.sim.running
    marks = len(rig.sim.emissions)
    assert marks == 1

    rig.link.stop("the pedal was pressed")

    stopped_safely(rig, marks_before=marks)


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_during_a_chunk(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.pump_until(lambda: len(rig.sim.emissions) >= 3)
    assert rig.sim.running
    assert rig.sim.mo_on
    before = len(rig.sim.records)

    rig.link.stop("the pedal was pressed")

    # The very next transfers: the oscillator off, then StopExecute (ruling 2).
    assert wire(rig.sim, before, polls=True)[:2] == OFF_THEN_STOP
    stopped = rig.clock.now()
    marks = len(rig.sim.emissions)
    stopped_safely(rig, marks_before=marks)
    assert marks < len(plan_lines(rig.plan))
    # The simulated board lets the vector it is in finish: one 5 mm line at most, 10 ms at
    # 500 mm/s in both dialects.
    assert max(e.end_time for e in rig.sim.emissions) < stopped + 0.014


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_during_a_chunk_on_a_board_that_cuts_the_vector(name):
    rig = Rig(name, options=SimOptions(stop_mid_vector="cut")).ready()
    rig.engrave()
    rig.pump_until(lambda: len(rig.sim.emissions) >= 3)

    rig.link.stop("the pedal was pressed")

    assert max(e.end_time for e in rig.sim.emissions) <= rig.clock.now()
    stopped_safely(rig)


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_between_chunks(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.leave_alone(0.2)  # the first chunk ends; nobody has pumped
    assert not rig.sim.running
    assert rig.sim.memory_can_emit  # the finished chunk is still in the board's memory
    marks = len(rig.sim.emissions)
    assert 0 < marks < len(plan_lines(rig.plan))

    rig.link.stop("the pedal was pressed")

    stopped_safely(rig, marks_before=marks)


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_during_a_preview_keeps_the_job_for_another_look(name):
    rig = Rig(name).ready()
    rig.link.start_preview()
    rig.pump(0.05)
    assert rig.sim.running

    rig.link.stop("tap")

    assert rig.link.mode is LinkMode.IDLE
    assert not rig.sim.running
    assert_left_safe(rig)
    rig.link.start_preview()
    rig.pump(0.2)
    rig.engrave()
    rig.finish()
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_while_idle_sends_the_safe_state_and_nothing_else(name):
    rig = Rig(name).ready()
    rig.link.red_light(True)
    start = len(rig.sim.records)

    rig.link.stop("nothing was running")
    rig.link.stop("again")

    safe = as_wire(dialect.safe_state(rig.settings))
    assert wire(rig.sim, start, polls=True) == [*safe, *safe]
    assert rig.link.mode is LinkMode.IDLE
    assert rig.sim.port_word == 0


def test_stop_twice_is_harmless():
    rig = Rig().ready()
    rig.engrave()
    rig.pump(0.03)
    rig.link.stop("first")
    rig.link.stop("second")

    assert rig.link.mode is LinkMode.IDLE
    assert_left_safe(rig)
    safe = as_wire(dialect.safe_state(rig.settings))
    assert wire(rig.sim)[-len(safe) - 9 :] == [*expected_exit(rig.settings), *safe]
    rig.leave_alone(0.5)
    assert_left_safe(rig)
    assert bad_flags(rig.sim) == []


def test_stop_on_a_closed_link_is_refused():
    with pytest.raises(ControllerError):
        Rig().link.stop("nothing to stop")


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_that_cannot_get_through_is_a_fault(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.pump(0.03)
    # The oscillator-off and StopExecute get through; the write after them fails.
    rig.sim.faults = SimFaults(fail_write=rig.sim.write_count + 3)

    with pytest.raises(ControllerError):
        rig.link.stop("the pedal was pressed")

    assert rig.link.mode is LinkMode.FAULT
    assert not rig.sim.running
    assert rig.sim.mo_on is False
    assert len(rig.sim.lost_writes) == 1  # nothing was tried after the write that failed


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_whose_stop_execute_is_lost_leaves_a_list_that_runs_dark_and_ends(name):
    # Rule S9 at the transfer where the contract's order had its hole (the safety
    # verifier's defect SP-2). The oscillator-off got through and the link died before
    # StopExecute: the chunk runs on, dark, and ends by itself. (With StopExecute first,
    # the list was stopped and the oscillator stayed on.)
    rig = Rig(name, options=QUIET).ready()
    rig.engrave()
    rig.pump_until(lambda: len(rig.sim.emissions) >= 2)
    assert rig.sim.running
    assert rig.sim.mo_on
    rig.sim.faults = SimFaults(fail_write=rig.sim.write_count + 2)

    with pytest.raises(ControllerError):
        rig.link.stop("the pedal was pressed")

    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.records[-1].opcode == op.Fiber_SetMo
    assert rig.sim.mo_on is False  # already, with the list still running
    assert rig.sim.running
    cut = rig.clock.now()
    rig.leave_alone(1.0)
    assert not rig.sim.running
    assert rig.sim.mo_on is False
    assert max(e.end_time for e in rig.sim.emissions) <= cut + SHORT_CHUNKS + 0.005
    assert all(change.value == 0 for change in rig.sim.mo_log if change.time >= cut)
    # What the list marked after the cut, it marked with the oscillator off.
    assert all(not e.mo_on for e in rig.sim.emissions if e.start_time > cut)
    assert bad_flags(rig.sim) == []


# ============================================================================== close


def drive_to(rig: Rig, mode: str) -> None:
    if mode == "closed":
        return
    rig.ready()
    if mode in ("preview", "engraving from preview"):
        rig.link.start_preview()
        rig.pump(0.05)
    if mode.startswith("engraving"):
        rig.engrave()
        rig.pump(0.03)
    if mode == "between chunks":
        rig.engrave()
        rig.leave_alone(0.2)
    if mode == "fault":
        rig.sim.faults = SimFaults(all_ones_reply_at=rig.sim.read_count + 1)
        with pytest.raises(ControllerError):
            rig.link.poll()
        assert rig.link.mode is LinkMode.FAULT
    if mode == "red light":
        rig.link.red_light(True)


CLOSE_FROM = (
    "idle",
    "preview",
    "engraving",
    "engraving from preview",
    "between chunks",
    "fault",
    "red light",
)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("mode", CLOSE_FROM)
def test_close_from_any_mode_leaves_the_board_safe_and_the_link_closed(name, mode):
    rig = Rig(name)
    drive_to(rig, mode)
    before = len(rig.sim.records)

    rig.link.close()

    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.is_open is False
    assert wire(rig.sim, before, polls=True)[:2] == OFF_THEN_STOP
    assert wire(rig.sim, before) == expected_exit(rig.settings)
    marks = len(rig.sim.emissions)
    rig.leave_alone(1.0)
    assert len(rig.sim.emissions) == marks
    assert not rig.sim.running
    assert_left_safe(rig)
    assert bad_flags(rig.sim) == []
    for call in (rig.link.pump, rig.link.poll, rig.link.start_preview, lambda: rig.link.stop("x")):
        with pytest.raises(ControllerError):
            call()
    # And the row of the table in force is the closed one: nothing at all is admitted.
    attempts = rig.sim.write_count
    for command in ((op.StopExecute,), (op.ReadPort,), (op.Fiber_SetMo, 0)):
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    assert rig.sim.write_count == attempts


def test_close_on_a_link_that_was_never_opened_does_nothing():
    rig = Rig()
    rig.link.close()
    rig.link.close()
    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.write_count == 0


def test_close_with_a_dead_controller_does_not_raise_and_tries_nothing():
    rig = Rig().ready()
    rig.engrave()
    rig.sim.vanish()
    attempts = rig.sim.write_count

    rig.link.close()

    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.write_count == attempts


def test_close_whose_exit_sequence_fails_half_way_still_closes():
    rig = Rig().ready()
    rig.link.start_preview()
    rig.pump(0.05)
    rig.sim.faults = SimFaults(fail_write=rig.sim.write_count + 3)

    rig.link.close()

    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.is_open is False
    assert len(rig.sim.lost_writes) == 1


@pytest.mark.parametrize("name", DIALECTS)
def test_link_can_be_opened_again_after_close_and_needs_a_new_prepare(name):
    rig = Rig(name).ready()
    rig.link.close()
    rig.link.open()
    assert rig.link.mode is LinkMode.IDLE
    with pytest.raises(ControllerError):
        rig.link.start_preview()  # what was prepared before the close is gone
    rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.engrave()
    rig.finish()
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)


# ============================================================================== faults

QUIET = SimOptions(power_on_mo=False, power_on_port=0)
"""A board whose oscillator and outputs are off at power-on, so that in the fault tests an
oscillator found on was switched on by this software and by nothing else."""


def session(rig: Rig) -> None:
    """A whole session as the station drives it: connect, look, engrave, disconnect."""
    link_ = rig.link
    link_.open()
    link_.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    link_.start_preview()
    rig.pump(0.13)
    rig.release()
    link_.start_engrave(rig.permit())
    rig.finish()
    link_.close()


SESSION_PLAN = make_plan(
    (
        PlanPass("fill", FILL, rows(5)),
        PlanPass("outline", OUTLINE, (MarkPath(((-5.0, -5.0), (5.0, -5.0))),)),
    ),
    digest="34" * 32,
)


@functools.cache
def reference_session(name: str) -> tuple[int, int, int]:
    """How many writes and reads a clean session makes, and how many chunks it marks."""
    rig = Rig(name, plan=SESSION_PLAN, options=QUIET)
    session(rig)
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(SESSION_PLAN)
    return rig.sim.write_count, rig.sim.read_count, len(rig.mark.chunks)


WRITE_FAULTS = {
    "write fails": lambda n: SimFaults(fail_write=n),
    "write fails but arrives": lambda n: SimFaults(fail_write=n, fail_write_delivered=True),
    "gone at a write": lambda n: SimFaults(vanish_at_write=n),
}
READ_FAULTS = {
    "read fails": lambda n: SimFaults(fail_read=n),
    "gone at a read": lambda n: SimFaults(vanish_at_read=n),
    "short reply": lambda n: SimFaults(short_reply_at=n),
    "all ones": lambda n: SimFaults(all_ones_reply_at=n),
}
FAULT_KINDS = {**WRITE_FAULTS, **READ_FAULTS}
VANISHING_KINDS = ("gone at a write", "gone at a read")
"""The faults with which the board leaves USB (the cable out, the laser switched off), so
that nothing more can reach it, not even a stop's oscillator-off. Until the review of
2026-11-18 the three below were counted with these, as ``CUT_OFF_KINDS``."""
FAILED_TRANSFER_KINDS = ("write fails", "write fails but arrives", "read fails")
"""The faults with which one transfer fails and closes the transport, the board staying on
USB. The link never opens it again; if it says its oscillator-on may be in force, the
laser loop makes one attempt through safeoff's routine, a new link opened and closed
(``the_stations_attempt``; the oscillator rule's "A failed transfer", after review,
2026-11-18). The two garbled replies leave the transport alive."""


class OpenCountingSim(SimLmc):
    """The simulated board, counting how often a transport was opened on it. Added after
    review (2026-11-18): the failed link opens it once, and only the station's attempt, a
    new link, opens it a second time."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.opens = 0

    def open(self) -> None:
        super().open()
        self.opens += 1


def oscillator_stranded(rig: Rig) -> bool:
    """True if the board was left with its oscillator on and no list that will close it.

    Until 2026-11-16 there were two moments, each one transfer long, at which a dead link
    left it so, and this function said whether the board had been cut off in one of them
    (after the galvoplotter dialect's Fiber_SetMo(1) and before its ExecuteList; after a
    StopExecute and before the Fiber_SetMo(0) that followed it). The designer's rulings 1
    to 3 close both: no single command opens the oscillator, and a stop begins with the
    oscillator-off. So there is no such moment left, and the callers demand that this is
    never true.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): this now holds for the galvoplotter
    dialect only. In ezcad a cut inside a chunk's window of the host's oscillator leaves it
    on, the accepted trade-off; ``check_the_host_oscillator_after_a_cut`` says when, and
    the callers demand exactly those cuts and no others."""
    return rig.sim.mo_on and not rig.sim.running


@functools.cache
def windows_of_a_clean_session(name: str, kind: str) -> tuple[int, ...]:
    """Added 2026-11-18 (the oscillator, EZCAD2's way): the indexes, over the session's
    writes or reads, at which a fault of this kind, one that ends the transport, leaves the
    host's oscillator open.

    Worked out from the clean session's own record, not from the faulted runs. The board
    keeps what reached it before the fault (the faulted write too, if it still arrives; for
    a read, the command whose reply failed) and nothing after. Every read answers one single
    command, in order (no WriteCorLine here, which has no reply). The windows are where the
    rule puts them: from a chunk's delivered oscillator-on to the next delivered off."""
    rig = Rig(name, plan=SESSION_PLAN, options=QUIET)
    session(rig)
    records = rig.sim.records
    if kind in WRITE_FAULTS:
        kept = [n - 1 + (kind == "write fails but arrives") for n in range(1, len(records) + 1)]
    else:
        answered = [
            index
            for index, record in enumerate(records)
            if record.kind == "single" and record.opcode != op.WriteCorLine
        ]
        assert len(answered) == rig.sim.read_count
        kept = [index + 1 for index in answered]
    return tuple(n for n, upto in enumerate(kept, 1) if left_open_by_the_host(records[:upto]))


@functools.cache
def unsure_writes_of_a_clean_session(name: str) -> tuple[int, ...]:
    """Added after review (2026-11-18): the numbers of the writes, in a clean session, at
    which a failed write leaves the link unsure whether the host's oscillator is open: a
    chunk's oscillator-on, and the first oscillator-off after it. A write that fails may or
    may not have reached the board, so the link must count the oscillator as possibly open
    after either (the on it began, the off it could not be sure of)."""
    rig = Rig(name, plan=SESSION_PLAN, options=QUIET)
    session(rig)
    unsure = []
    open_ = False
    for number, record in enumerate(rig.sim.records, 1):
        if record.kind != "single" or record.opcode != op.Fiber_SetMo:
            continue
        if (record.opcode, *record.data) == OPEN:
            unsure.append(number)
            open_ = True
        elif open_:
            unsure.append(number)
            open_ = False
    return tuple(unsure)


def check_after_a_fault(
    rig: Rig, error: BaseException | None, kind: str, index: int
) -> tuple[bool, bool, bool]:
    """Everything that must hold once a session has met a fault. Returns whether the
    oscillator was left on by the cut, whether the station made its attempt after it, and
    whether the oscillator is still on after that, which the caller counts.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad it is left on exactly when
    the cut fell inside a window of the host's oscillator, and the checks of
    ``check_the_host_oscillator_after_a_cut`` hold around it. The galvoplotter checks are
    unchanged. Changed again after review (2026-11-18): then the station's part, as the
    laser loop does it (``the_stations_attempt``)."""
    where = (rig.settings.dialect, kind, index)
    sim, link_ = rig.sim, rig.link
    cut = rig.clock.now()
    alive = sim.is_open
    if error is None:
        assert link_.mode is LinkMode.CLOSED, where  # the fault fell inside close()
    else:
        assert isinstance(error, ControllerError), where
        assert link_.mode in (LinkMode.FAULT, LinkMode.CLOSED), where

    # Silence: whatever is called now, nothing more is written or read.
    writes, reads = sim.write_count, sim.read_count
    for call in (
        link_.pump,
        link_.poll,
        link_.start_preview,
        lambda: link_.stop("x"),
        lambda: link_.start_engrave(rig.permit()),
        lambda: link_.prepare(rig.mark, rig.preview, rig.plan, LIMITS),
        lambda: link_.red_light(True),
        link_.last_mark_time_s,
        link_.forget,
    ):
        with pytest.raises(ControllerError):
            call()
    assert (sim.write_count, sim.read_count) == (writes, reads), where

    # Nothing was retried, and nothing was tried on a transport that had failed.
    undelivered = kind in ("write fails", "gone at a write")
    assert len(sim.lost_writes) == (1 if undelivered else 0), where
    if link_.mode is LinkMode.FAULT and alive:
        # The link lived: it sent the exit sequence, once, as the last thing it did.
        tail = expected_exit(rig.settings)
        assert wire(sim)[-len(tail) :] == tail, where
        assert wire(sim)[-2 * len(tail) : -len(tail)] != tail, where

    # No emission without the gate's yes, and no mark packet twice.
    if sim.emissions or any(change.value for change in sim.mo_log):
        assert rig.gate.said_yes, where
    assert max(packet_counts(rig).values()) <= 1, where
    assert bad_flags(sim) == [], where

    # Rule S9: with nobody talking to it, the board ends emission by itself within one
    # chunk, and is left with the oscillator off.
    rig.leave_alone(1.0)
    assert not sim.running, where
    if sim.emissions:
        assert max(e.end_time for e in sim.emissions) <= cut + rig.settings.max_chunk_s + 0.005, (
            where
        )
    assert bad_flags(sim) == [], where
    assert getattr(sim, "opens", 1) == 1, where  # after review: the link never opens it again
    if link_.mode is LinkMode.FAULT and alive:
        assert_left_safe(rig)
    elif error is None and kind in ("short reply", "all ones"):
        # The garbled reply fell inside close(): the exit sequence went on past it. If it
        # was the poll for READY, the harmless packet was left out and memory is empty.
        assert_left_safe(rig, or_empty=True)
    if rig.settings.dialect == "ezcad":
        window = check_the_host_oscillator_after_a_cut(rig, alive=alive, where=where)
    else:
        window = oscillator_stranded(rig)
    attempted = the_stations_attempt(rig, where)
    return window, attempted, oscillator_stranded(rig)


def the_stations_attempt(rig: Rig, where) -> bool:
    """Added after review (2026-11-18): what the laser loop does once a link has failed
    (station.md, step 5; lmc.md, the oscillator rule, "A failed transfer"), here on the
    simulated board. It closes the failed link, which sends nothing more if the transport
    is dead. If the link then says its oscillator-on may still be in force and the board is
    still on USB, it makes one attempt through safeoff's routine: a new SafeLink on the
    same board, whose permit check refuses everything, opened (the safe state first) and
    closed (the exit sequence). Modelled here, not imported: tests/lmc does not reach into
    the station. The attempt must leave the board as safe as any exit sequence leaves it.
    Returns whether it was made."""
    sim, link_ = rig.sim, rig.link
    alive = sim.is_open
    writes, reads, opens = sim.write_count, sim.read_count, getattr(sim, "opens", 1)
    link_.close()
    assert link_.mode is LinkMode.CLOSED, where
    if not alive:
        assert (sim.write_count, sim.read_count) == (writes, reads), where
    if not link_.oscillator_may_be_open or sim.vanished:
        return False
    assert not alive, where  # a live transport took the exit sequence, the off first
    attempt = SafeLink(
        sim,
        rig.settings,
        FIELD,
        cor=None,
        redeem=lambda *_: False,
        clock=rig.clock.now,
        sleep=rig.clock.sleep,
    )
    first = len(sim.records)
    try:
        attempt.open()
    finally:
        attempt.close()
    assert getattr(sim, "opens", 2) == opens + 1, where
    assert not sim.is_open, where
    assert sim.records[first].kind == "single", where
    assert (sim.records[first].opcode, *sim.records[first].data) == full((op.Fiber_SetMo, 0))
    assert not attempt.oscillator_may_be_open, where
    assert_left_safe(rig)
    return True


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("kind", list(FAULT_KINDS))
def test_fault_at_every_transfer_of_a_session(name, kind):
    writes, reads, chunks = reference_session(name)
    count = writes if kind in WRITE_FAULTS else reads
    windows = []
    attempts = []
    stranded = []
    faulted = 0
    for index in range(1, count + 1):
        rig = Rig(
            name,
            plan=SESSION_PLAN,
            options=QUIET,
            faults=FAULT_KINDS[kind](index),
            board=OpenCountingSim,
        )
        try:
            session(rig)
            error = None
        except ControllerError as caught:
            error = caught
            faulted += 1
        window, attempted, left_on = check_after_a_fault(rig, error, kind, index)
        for found, seen in ((windows, window), (attempts, attempted), (stranded, left_on)):
            if seen:
                found.append(index)

    assert faulted > count - 15  # only a fault inside close() goes by without an error
    assert chunks >= 2
    if name == "ezcad" and kind in VANISHING_KINDS + FAILED_TRANSFER_KINDS:
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the host opens the
        # oscillator for each chunk and closes it once the chunk has ended. A fault that
        # ends the transport inside that window leaves it on, with the chunk ending by
        # itself and nothing marked after it: the accepted trade-off. The test used to
        # demand no such cut at all. It now demands exactly the cuts that the clean
        # session's own record puts inside a window, none outside, and windows that are
        # neither empty nor everything; check_after_a_fault holds every cut to the rest.
        expected = windows_of_a_clean_session(name, kind)
        assert 0 < len(expected) < count
        assert windows == list(expected), (kind, windows)
        if kind in VANISHING_KINDS:
            # Changed after review (2026-11-18): the cost stays only with a board that has
            # left USB. Nothing can reach it, so the station makes no attempt.
            assert attempts == [], (kind, attempts)
            assert stranded == list(expected), (kind, stranded)
            return
        # Changed after review (2026-11-18): one failed transfer with the board still on
        # USB. This test accepted every window left open then. Now the station makes its
        # one attempt exactly where the link says its oscillator-on may be in force: at
        # every cut inside a window, plus, for a failed write, at the oscillator's own
        # writes, whose arrival the link cannot tell (an on that did not arrive, an off
        # that did); nowhere else. After it no cut leaves the oscillator on, as before
        # 2026-11-18.
        wanted = set(expected)
        if kind in WRITE_FAULTS:
            wanted |= set(unsure_writes_of_a_clean_session(name))
            assert len(wanted) > len(expected)  # such writes are really met
        assert attempts == sorted(wanted), (kind, attempts)
        assert stranded == [], (kind, stranded)
        return
    # Both dialects open the oscillator only from inside a list that also closes it. (Until
    # 2026-11-16 the galvoplotter dialect opened it with a single command just before
    # ExecuteList, and this test pinned one stranded transfer for each chunk and each kind
    # of fault that kills the transport. Ruling 1 removed that command.)
    # Changed 2026-11-18: that first sentence now holds for galvoplotter alone. In ezcad a
    # garbled reply leaves the transport alive, and the exit sequence's first transfer, the
    # oscillator-off, closes the host's oscillator: no cut may leave it on, as before. And
    # (after review) the station makes no attempt: the link knows its oscillator is closed.
    assert windows == [], (kind, windows)
    assert attempts == [], (kind, attempts)
    assert stranded == [], (kind, stranded)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("kind", list(FAULT_KINDS))
def test_fault_at_every_transfer_of_a_stop_during_a_chunk(name, kind):
    """Ruling 2 of 2026-11-16: a stop sends the oscillator-off first, then StopExecute.
    Cut the link at every single write and read of a stop: the board is left with the
    oscillator off, or with a list that runs on and closes it by itself. (Until then the
    exit sequence stopped the list first, as the contract orders it, and this test pinned
    the one transfer at which a dead link left the oscillator on.)

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad no list closes the
    oscillator; the host's off does. So one cut is a window again: the stop's very first
    transfer, its oscillator-off, lost with the transport ("write fails", "gone at a
    write"). The chunk then runs to its end with the oscillator on, and nothing closes it:
    the accepted trade-off. The test now demands exactly that one cut and no other, and
    holds it to the checks of ``check_the_host_oscillator_after_a_cut``; every other cut,
    and every cut in galvoplotter, must leave the oscillator off, as before.

    Changed again after review (2026-11-18): with the board still on USB ("write fails")
    the station's one attempt closes it, so that cut leaves it off too; only the board that
    left USB keeps it on. The attempt is made at the stop's first write and nowhere else:
    a failed write of the off, delivered or not, leaves the link unsure; once the off has
    gone out, it is sure."""

    def marking(faults=None) -> Rig:
        rig = Rig(name, plan=SESSION_PLAN, options=QUIET, board=OpenCountingSim).ready()
        rig.engrave()
        rig.release()
        rig.pump_until(lambda: len(rig.sim.emissions) >= 2)
        assert rig.sim.running
        assert rig.sim.mo_on
        if faults is not None:
            rig.sim.faults = faults(rig.sim.write_count, rig.sim.read_count)
        return rig

    clean = marking()
    writes, reads = clean.sim.write_count, clean.sim.read_count
    clean.link.stop("the pedal was pressed")
    count = clean.sim.write_count - writes if kind in WRITE_FAULTS else clean.sim.read_count - reads
    assert count >= 9

    windows = []
    attempts = []
    stranded = []
    for offset in range(1, count + 1):
        rig = marking(
            lambda written, read: FAULT_KINDS[kind](
                (written if kind in WRITE_FAULTS else read) + offset  # noqa: B023
            )
        )
        with pytest.raises(ControllerError):
            rig.link.stop("the pedal was pressed")
        window, attempted, left_on = check_after_a_fault(
            rig, ControllerError("stop failed"), kind, offset
        )
        for found, seen in ((windows, window), (attempts, attempted), (stranded, left_on)):
            if seen:
                found.append(offset)

    ezcad = name == "ezcad"
    lost_off = ezcad and kind in ("write fails", "gone at a write")
    assert windows == ([1] if lost_off else []), kind  # changed 2026-11-18: the stop's off
    unsure = ezcad and kind in ("write fails", "write fails but arrives")
    assert attempts == ([1] if unsure else []), kind  # after review: the station's attempt
    assert stranded == ([1] if ezcad and kind == "gone at a write" else []), kind


@pytest.mark.parametrize("name", DIALECTS)
def test_after_a_fault_the_link_refuses_everything_but_close(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.pump(0.03)
    rig.sim.faults = SimFaults(short_reply_at=rig.sim.read_count + 1)
    with pytest.raises(ControllerProtocolError):
        rig.link.pump()
    assert rig.link.mode is LinkMode.FAULT
    assert_left_safe(rig)  # the transport lived, so the exit sequence went out
    sent = rig.sim.write_count

    for call in (rig.link.pump, rig.link.poll, rig.link.open, lambda: rig.link.stop("x")):
        with pytest.raises(ControllerError):
            call()
    assert rig.sim.write_count == sent

    rig.link.close()
    assert rig.link.mode is LinkMode.CLOSED
    rig.link.open()  # after a close the link may be opened afresh
    assert rig.link.mode is LinkMode.IDLE
    with pytest.raises(ControllerError):
        rig.link.start_preview()  # and nothing is resumed: the jobs are gone


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("mode", ["preview", "engraving"])
def test_error_nobody_expected_is_a_fault_too(name, mode, monkeypatch):
    # Not a ControllerError at all: something broke in a way nobody planned for. The link
    # still makes the controller safe and gives up, and the error is not swallowed.
    rig = Rig(name)
    drive_to(rig, mode)
    real_read = rig.sim.read
    calls = []

    def read_once_broken():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("a bug")
        return real_read()

    monkeypatch.setattr(rig.sim, "read", read_once_broken)

    with pytest.raises(RuntimeError, match="a bug"):
        rig.link.pump()

    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    marks = len(rig.sim.emissions)
    rig.leave_alone(0.5)  # the harmless list the exit sequence started runs out
    assert not rig.sim.running
    assert len(rig.sim.emissions) == marks
    assert rig.sim.memory_can_emit is False
    with pytest.raises(ControllerError):
        rig.link.pump()


def test_stop_goes_through_its_whole_exit_sequence_whatever_one_step_raises(monkeypatch):
    rig = Rig().ready()
    rig.engrave()
    rig.pump(0.03)
    real_read = rig.sim.read
    calls = []

    def read_once_broken():
        calls.append(1)
        if len(calls) == 1:  # the reply to StopExecute
            raise RuntimeError("a bug")
        return real_read()

    monkeypatch.setattr(rig.sim, "read", read_once_broken)

    with pytest.raises(RuntimeError, match="a bug"):
        rig.link.stop("the pedal was pressed")

    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.mo_on is False  # the steps after the broken one still went out
    assert rig.sim.port_word == 0
    rig.leave_alone(0.5)
    assert not rig.sim.running
    assert rig.sim.memory_can_emit is False


# -------------------------------------------------------------------------- watchdogs


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_that_never_gets_ready_is_a_fault_after_two_seconds(name):
    rig = Rig(name).ready()
    rig.sim.faults = SimFaults(never_ready=True)
    rig.link.start_preview()
    started = rig.clock.now()

    with pytest.raises(ControllerTimeout):
        rig.pump(5.0)

    assert 2.0 <= rig.clock.now() - started < 2.4
    assert rig.link.mode is LinkMode.FAULT
    # The exit sequence without its harmless packet, which could not be written, and so
    # also without the two commands that would have committed and run it.
    off = (op.Fiber_SetMo, 0)
    assert wire(rig.sim)[-6:] == as_wire(
        [off, (op.StopExecute,), off, (op.ResetList,), off, (op.WritePort, 0)]
    )
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    assert rig.sim.memory == ()  # reset, and nothing could be loaded: nothing to replay
    assert not rig.sim.busy


@pytest.mark.parametrize("name", DIALECTS)
def test_upload_that_never_gets_ready_is_a_fault_after_two_seconds(name):
    rig = Rig(name, plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()
    rig.pump_until(lambda: not rig.sim.running)
    rig.sim.faults = SimFaults(never_ready=True)
    started = rig.clock.now()
    marks = len(rig.sim.emissions)

    with pytest.raises(ControllerTimeout):
        rig.pump(5.0)

    assert 2.0 <= rig.clock.now() - started < 2.4
    assert rig.link.mode is LinkMode.FAULT
    rig.leave_alone(1.0)
    assert len(rig.sim.emissions) == marks
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    assert rig.sim.memory_can_emit is False


@pytest.mark.parametrize("name", DIALECTS)
def test_start_engrave_that_cannot_upload_is_a_fault_not_a_refusal(name):
    rig = Rig(name).ready()
    rig.sim.faults = SimFaults(never_ready=True)
    rig.release()

    with pytest.raises(ControllerTimeout):
        rig.link.start_engrave(rig.permit())

    assert rig.link.mode is LinkMode.FAULT
    assert rig.gate.said_yes  # the permit was spent, so this is not a StartRefused
    rig.leave_alone(1.0)
    assert rig.sim.emissions == ()
    assert rig.sim.mo_on is False
    assert rig.sim.memory_can_emit is False


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("previewing", [False, True], ids=["from idle", "from preview"])
def test_start_engrave_gives_up_if_the_controller_stays_busy_when_told_to_stop(name, previewing):
    # A list must never be loaded while the controller shows another one running. On the
    # recorded board StopExecute's own reply shows it stopped; here it never does.
    rig = Rig(name).ready()
    if previewing:
        rig.link.start_preview()
        rig.pump(0.05)
    rig.sim.faults = SimFaults(busy_forever=True)
    rig.release()
    started = rig.clock.now()

    with pytest.raises(ControllerTimeout):
        rig.link.start_engrave(rig.permit())

    # The 0.25 s wait after the StopExecute before the start, and since lmc D3 a second one
    # of the same length in the exit sequence that the fault sends, before it would load
    # the harmless list. (Until D3 the bound was 0.25 to 0.3 s.)
    assert 0.5 <= rig.clock.now() - started < 0.55
    assert rig.link.mode is LinkMode.FAULT
    assert emitting(rig.sim) == []  # not one packet of the mark job went out
    rig.leave_alone(0.5)
    assert rig.sim.emissions == ()
    assert rig.sim.mo_on is False


def test_start_preview_gives_up_if_the_controller_stays_busy_when_told_to_stop():
    rig = Rig().ready()
    rig.sim.faults = SimFaults(busy_forever=True)

    with pytest.raises(ControllerTimeout):
        rig.link.start_preview()

    assert rig.link.mode is LinkMode.FAULT
    assert not any(record.kind == "list" for record in rig.sim.records[-9:-5])


@pytest.mark.parametrize("name", DIALECTS)
def test_chunk_that_stays_busy_is_stopped_and_is_a_fault(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.sim.faults = SimFaults(busy_forever=True)
    started = rig.clock.now()

    with pytest.raises(ControllerTimeout):
        rig.pump(10.0)

    # 1.5 times the longest chunk the verifier allowed (at most 0.05 s here), plus 1 s; and,
    # since lmc D3, the exit sequence's own wait of up to 0.25 s for the board to stop
    # being busy (until D3 the bound had no such term).
    waited = rig.clock.now() - started
    assert 1.0 < waited < 1.0 + 1.5 * 1.25 * SHORT_CHUNKS + link.STOP_IDLE_WAIT_S + 0.02
    assert rig.link.mode is LinkMode.FAULT
    # Changed by lmc D3: the harmless list is loaded but not run on a board that still
    # shows busy (until D3 its ExecuteList went out regardless).
    tail = [step for step in expected_exit(rig.settings) if step != (op.ExecuteList, *ZEROS)]
    assert wire(rig.sim)[-len(tail) :] == tail
    assert tail[:2] == OFF_THEN_STOP
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    assert len(rig.sim.emissions) < len(plan_lines(rig.plan))  # the job did not go on


@pytest.mark.parametrize("name", DIALECTS)
def test_preview_that_stays_busy_is_a_fault(name):
    rig = Rig(name).ready()
    rig.link.start_preview()
    rig.link.pump()
    rig.sim.faults = SimFaults(busy_forever=True)
    started = rig.clock.now()

    with pytest.raises(ControllerTimeout):
        rig.pump(10.0)

    # 1.5 times the preview list's estimate (about 0.1 s) plus 1 s; and, since lmc D3, the
    # exit sequence's own wait of up to 0.25 s (until D3 the bound was 1.3 s).
    assert 1.0 < rig.clock.now() - started < 1.3 + link.STOP_IDLE_WAIT_S
    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.port_word == 0


@pytest.mark.parametrize("name", DIALECTS)
def test_stop_that_leaves_the_controller_busy_is_a_fault(name):
    rig = Rig(name).ready()
    rig.link.start_preview()
    rig.pump(0.05)
    rig.sim.faults = SimFaults(busy_forever=True)
    started = rig.clock.now()

    with pytest.raises(ControllerTimeout):
        rig.link.stop("tap")

    assert 0.25 <= rig.clock.now() - started < 0.3
    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0


# ===================================================================== rule S9 again


@pytest.mark.parametrize("name", DIALECTS)
def test_host_that_goes_quiet_at_any_pump_call_leaves_the_board_to_end_safely(name):
    """Rule S9: stop calling the link at any point of a job of many chunks. Emission ends
    within one chunk, the oscillator is off, and no command was needed for it.

    Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the oscillator is off after
    a cut unless the cut fell inside a chunk's window, from its delivered Fiber_SetMo(1) to
    the next delivered Fiber_SetMo(0). Then it is on, the accepted trade-off, with
    nothing marked after that chunk. The board's own record says which, and the oscillator
    must be exactly that (``check_the_host_oscillator_after_a_cut``). With these one-packet
    chunks a single pump sends a chunk's off, the next chunk and its on, so every cut before
    the job's end falls inside a window and the cut after it does not; the test demands
    exactly that. The next test cuts during uploads. Emission still ends within one chunk."""
    reference = Rig(name, options=QUIET).ready()
    reference.engrave()
    calls = len(reference.finish(step=0.004))
    assert len(reference.mark.chunks) >= 4
    cut_while_marking = 0
    windows = []

    for quiet_after in range(calls + 1):
        rig = Rig(name, options=QUIET).ready()
        rig.engrave()
        for _ in range(quiet_after):
            rig.link.pump()
            rig.clock.sleep(0.004)
        cut = rig.clock.now()
        cut_while_marking += rig.sim.running
        sent = rig.sim.write_count

        rig.leave_alone(2.0)

        assert rig.sim.write_count == sent
        assert not rig.sim.running, quiet_after
        if name == "galvoplotter":
            assert rig.sim.mo_on is False, quiet_after
        elif check_the_host_oscillator_after_a_cut(rig, alive=True, where=quiet_after):
            windows.append(quiet_after)
        assert max(e.end_time for e in rig.sim.emissions) <= cut + SHORT_CHUNKS + 0.005
        assert bad_flags(rig.sim) == [], quiet_after
        assert all(e.mo_on for e in rig.sim.emissions)
    assert cut_while_marking > calls // 2
    if name == "ezcad":
        assert windows == list(range(calls))  # every cut but the one after the last chunk


@pytest.mark.parametrize("name", DIALECTS)
def test_host_that_goes_quiet_during_an_upload_leaves_the_oscillator_off(name):
    """Added 2026-11-18 (the oscillator, EZCAD2's way): rule S9 at every pump call of a job
    whose second chunk, six packets, goes out one packet a pump. In ezcad the host closes
    the first chunk's oscillator before anything of the second, and opens it again only once
    the second is whole in the board. So a cut during that upload, in the middle of the job,
    must leave the oscillator off. A cut while a chunk runs, or after it ended and before
    its off, leaves it on (the accepted cost) with nothing marked after that chunk. Both
    kinds of cut must occur. In galvoplotter the oscillator must be off after every cut."""
    big = {"plan": BIG_PLAN, "max_chunk_s": 1.0, "options": QUIET}
    reference = Rig(name, **big).ready()
    reference.engrave()
    calls = len(reference.finish(step=0.004))
    inside, outside = [], []

    for quiet_after in range(calls + 1):
        rig = Rig(name, **big).ready()
        rig.engrave()
        for _ in range(quiet_after):
            rig.link.pump()
            rig.clock.sleep(0.004)
        cut = rig.clock.now()
        mid_job = rig.link.mode is LinkMode.ENGRAVING
        sent = rig.sim.write_count

        rig.leave_alone(2.0)

        assert rig.sim.write_count == sent
        assert not rig.sim.running, quiet_after
        assert max(e.end_time for e in rig.sim.emissions) <= cut + 1.0 + 0.005
        assert bad_flags(rig.sim) == [], quiet_after
        if name == "galvoplotter":
            assert rig.sim.mo_on is False, quiet_after
        elif check_the_host_oscillator_after_a_cut(rig, alive=True, where=quiet_after):
            inside.append(quiet_after)
        elif mid_job:
            outside.append(quiet_after)
    if name == "ezcad":
        assert inside
        assert len(outside) == 5  # after each pump that left the second chunk part-uploaded
        assert len(inside) + len(outside) == calls  # all but the cut after the job's end


@pytest.mark.parametrize("name", DIALECTS)
def test_no_chunk_emits_for_longer_than_the_limit(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.finish(step=0.002)

    opened = [change.time for change in rig.sim.mo_log if change.value == 1]
    if name == "ezcad":
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the host opens the
        # oscillator just before each chunk's ExecuteList and closes it at its first pump
        # after the chunk has ended; no list closes it. The chunk's own list, from that on
        # to its end, must still last at most the limit, with every mark inside it, as
        # before. The oscillator then stays on with no list running for at most one pump
        # period (2 ms here), and the host's off closes it. So what can emit is bounded as
        # before, and the host's moment after it is bounded too.
        offs = [change.time for change in rig.sim.mo_log if change.value == 0]
        closed = [time for time in offs if time >= opened[0]]
        assert len(opened) == len(closed) == len(rig.mark.chunks)
        for on, off in zip(opened, closed, strict=True):
            ended = next(start for start, end in rig.sim.mo_idle_spans if end == off)
            assert 0 < ended - on <= SHORT_CHUNKS
            assert 0 <= off - ended <= 0.002 + 1e-9
            marks = [e for e in rig.sim.emissions if on <= e.start_time < off]
            assert all(e.end_time <= ended for e in marks)
        check_ezcad_oscillator_per_chunk(rig, chunks=len(rig.mark.chunks), pump_s=0.002)
        return
    closed = [
        change.time for change in rig.sim.mo_log if change.value == 0 and change.source == "list"
    ]
    assert len(opened) == len(closed) == len(rig.mark.chunks)
    for on, off in zip(opened, closed, strict=True):
        assert 0 < off - on <= SHORT_CHUNKS


def test_galvoplotter_oscillator_opens_one_transfer_before_the_list_starts():
    # The name is from the contract's table, in which this dialect opened the oscillator
    # with the single command Fiber_SetMo(1), one transfer before ExecuteList; a link that
    # died between the two left it on for ever (the safety verifier's defect SP-1). The
    # designer's ruling 1 of 2026-11-16: the link never sends a single command that
    # switches the oscillator on. Every chunk's own list opens it, at its head, and closes
    # it. What is still sent just before ExecuteList is output bit 0, which cannot emit.
    rig = Rig("galvoplotter", plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()
    rig.finish()

    sent = wire(rig.sim)
    assert full((op.Fiber_SetMo, 1)) not in sent
    assert all(step[1] == 0 for step in sent if step[0] == op.Fiber_SetMo)
    arms = [index for index, step in enumerate(sent) if step == full((op.WritePort, 1))]
    assert len(arms) == len(rig.mark.chunks) == 2
    for index in arms:
        assert sent[index + 1] == full((op.ExecuteList,))
        assert sent[index - 1] == full((op.SetEndOfList, 0))
    opened = [change for change in rig.sim.mo_log if change.value == 1]
    assert [change.source for change in opened] == ["list", "list"]
    assert all(emission.mo_on for emission in rig.sim.emissions)


@pytest.mark.parametrize("name", ["galvoplotter"])
def test_no_single_command_ever_opens_the_oscillator_in_a_whole_session(name):
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): galvoplotter only, unchanged. In
    # ezcad the host now opens the oscillator for each chunk; the next test holds the same
    # session to that rule.
    rig = Rig(name).ready()
    rig.link.start_preview()
    rig.pump(0.1)
    rig.engrave()
    rig.pump(0.03)
    rig.link.stop("in the middle")
    rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.engrave()
    rig.finish()
    rig.link.close()
    singles = [record for record in rig.sim.records if record.kind == "single"]
    assert all(record.data == ZEROS for record in singles if record.opcode == op.Fiber_SetMo)
    assert all(change.source == "list" for change in rig.sim.mo_log if change.value == 1)
    # One oscillator-on and one oscillator-off of its own for every chunk that was started.
    started = sum(
        1
        for record in rig.sim.records
        if record.kind == "list"
        and any(opcode == op.listMarkTo for opcode, _ in iter_packet(record.data))
    )
    assert sum(1 for change in rig.sim.mo_log if change.value == 1) == started


def test_ezcad_host_opens_the_oscillator_once_for_each_chunk_started_in_a_whole_session():
    """Added 2026-11-18 (the oscillator, EZCAD2's way), in place of the ezcad case of the
    test above, on the same session: a red dot, a job stopped in its first chunk, the job
    again to its end, a close. Where that test demanded an oscillator-on of the chunk's own
    list for every chunk started, this one demands the host's: every on is exactly as the
    rule says, one for each chunk started, none at connect, for the red dot or at close.
    Each is closed by the host's off: the stopped chunk's by the stop's very first transfer
    while it still ran, every other once its chunk had ended. No mark begins sooner than
    the open-oscillator wait after its on, and the board is left with the oscillator off."""
    rig = Rig("ezcad").ready()
    rig.link.start_preview()
    rig.pump(0.1)
    assert host_oscillator_ons(rig.sim) == []  # not at connect, not for the red dot
    rig.engrave()
    rig.pump(0.03)
    assert rig.sim.running
    assert rig.sim.mo_on
    stopping = len(rig.sim.records)
    rig.link.stop("in the middle")
    assert wire(rig.sim, stopping, polls=True)[:2] == OFF_THEN_STOP
    rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.engrave()
    rig.finish()
    closing = len(rig.sim.records)
    rig.link.close()
    assert host_oscillator_ons(rig.sim, closing) == []

    ons = check_the_host_oscillator_rule(rig)
    assert len(ons) == len(list_starts_of_marks(rig)) == 1 + len(rig.mark.chunks)
    log = rig.sim.mo_log
    opened = [position for position, change in enumerate(log) if change.value == 1]
    assert [log[position].source for position in opened] == ["single"] * len(ons)
    spans = rig.sim.mo_idle_spans
    for number, position in enumerate(opened):
        on, off = log[position], log[position + 1]
        assert (off.value, off.source) == (0, "single")
        assert any(end == off.time for _, end in spans) is (number > 0)  # the chunk had ended
        marks = [e for e in rig.sim.emissions if on.time <= e.start_time < off.time]
        assert marks
        assert min(e.start_time for e in marks) - on.time >= 0.008 - 1e-9
    assert rig.sim.mo_on is False
    assert bad_flags(rig.sim) == []


def test_ezcad_sends_the_oscillator_on_only_while_engraving_and_only_before_a_chunk_runs():
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): this was
    # test_ezcad_never_sends_the_single_command_that_opens_the_oscillator. In ezcad the host
    # now sends it, under the oscillator rule, so "never" became "only here": not at
    # connect, not for the red dot, not at close, and while engraving exactly once for each
    # chunk, straight before its ExecuteList, closed by the host once the chunk had ended.
    # The old test checked only the "never"; this checks every on against the rule.
    rig = Rig("ezcad").ready()
    rig.link.start_preview()
    rig.pump(0.1)
    engraving = len(rig.sim.records)
    rig.engrave()
    rig.finish()
    closing = len(rig.sim.records)
    rig.link.close()

    ons = host_oscillator_ons(rig.sim)
    assert ons
    assert all(engraving <= index < closing for index in ons)
    check_ezcad_oscillator_per_chunk(rig, chunks=len(rig.mark.chunks), pump_s=0.01)
    assert wire(rig.sim, closing, polls=True)[:2] == OFF_THEN_STOP
    assert rig.sim.mo_on is False


# ============================================================================= ReMark

REMARK_BIT = 15


def remark_rig(name: str) -> Rig:
    return Rig(name, options=SimOptions(remark_bit=REMARK_BIT), idle_input_word=None)


def press_remark(rig: Rig) -> None:
    rig.sim.set_input(REMARK_BIT, 0)
    rig.leave_alone(1.0)
    rig.sim.set_input(REMARK_BIT, 1)


@pytest.mark.parametrize("name", DIALECTS)
def test_remark_after_a_finished_engraving_does_not_emit(name):
    rig = remark_rig(name).ready()
    rig.engrave()
    rig.finish()
    marks = len(rig.sim.emissions)
    assert marks == len(plan_lines(rig.plan))

    press_remark(rig)  # with the link open and idle
    rig.link.close()
    press_remark(rig)  # and with the service gone

    assert len(rig.sim.flags_of(REMARK)) == 2  # the board did run its memory again
    assert len(rig.sim.emissions) == marks
    assert all(change.value == 0 for change in rig.sim.mo_log[-4:])
    assert rig.sim.mo_on is False


@pytest.mark.parametrize("name", DIALECTS)
def test_remark_after_an_aborted_engraving_does_not_emit(name):
    rig = remark_rig(name).ready()
    rig.engrave()
    rig.pump_until(lambda: len(rig.sim.emissions) >= 3)
    rig.link.stop("the pedal was pressed")
    rig.leave_alone(0.05)
    marks = len(rig.sim.emissions)

    press_remark(rig)

    assert len(rig.sim.flags_of(REMARK)) == 1
    assert len(rig.sim.emissions) == marks
    assert rig.sim.mo_on is False


@pytest.mark.parametrize("name", DIALECTS)
def test_remark_after_a_fault_with_a_live_link_does_not_emit(name):
    rig = remark_rig(name).ready()
    rig.engrave()
    rig.pump_until(lambda: len(rig.sim.emissions) >= 3)
    rig.sim.faults = SimFaults(all_ones_reply_at=rig.sim.read_count + 1)
    with pytest.raises(ControllerError):
        rig.link.pump()
    rig.leave_alone(0.05)
    marks = len(rig.sim.emissions)

    press_remark(rig)

    assert len(rig.sim.emissions) == marks
    assert rig.sim.mo_on is False


@pytest.mark.parametrize("name", DIALECTS)
def test_remark_after_a_preview_and_after_connecting_does_not_emit(name):
    rig = remark_rig(name)
    rig.link.open()
    press_remark(rig)
    rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.link.start_preview()
    rig.pump(0.1)
    rig.link.stop("tap")
    press_remark(rig)
    assert rig.sim.emissions == ()
    assert rig.sim.mo_on is False


# ============================================================================ threads


def in_another_thread(call):
    caught = []

    def run():
        try:
            call()
        except BaseException as error:
            caught.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    return caught[0] if caught else None


@pytest.mark.parametrize("mode", ["idle", "preview", "engraving"])
def test_call_from_a_thread_that_does_not_own_the_link_is_refused_before_usb(mode):
    rig = Rig()
    drive_to(rig, mode)
    sent, received = rig.sim.write_count, rig.sim.read_count
    calls = {
        "open": rig.link.open,
        "close": rig.link.close,
        "poll": rig.link.poll,
        "prepare": lambda: rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS),
        "forget": rig.link.forget,
        "start_preview": rig.link.start_preview,
        "start_engrave": lambda: rig.link.start_engrave(rig.permit()),
        "pump": rig.link.pump,
        "stop": lambda: rig.link.stop("x"),
        "red_light": lambda: rig.link.red_light(True),
        "run_jump_list": lambda: rig.link.run_jump_list(rig.preview),
        "last_mark_time_s": rig.link.last_mark_time_s,
    }
    for what, call in calls.items():
        error = in_another_thread(call)
        assert isinstance(error, ControllerError), what
        assert "thread" in str(error), what
    assert (rig.sim.write_count, rig.sim.read_count) == (sent, received)
    assert rig.link.mode.value == mode
    assert in_another_thread(lambda: rig.link.mode) is None  # looking is allowed
    rig.link.pump()  # the owner is not disturbed


def test_thread_that_opens_the_link_owns_it():
    rig = Rig()
    opened = []

    def run():
        rig.link.open()
        opened.append(rig.link.mode)
        rig.link.close()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    assert opened == [LinkMode.IDLE]

    with pytest.raises(ControllerError, match="thread"):
        rig.link.open()


def test_link_starts_no_thread():
    before = threading.active_count()
    rig = Rig().ready()
    rig.engrave()
    rig.finish()
    assert threading.active_count() == before


# ==================================================================== the allow-lists
#
# The contract's table, written out again here as data. SINGLE_ALWAYS and the two commands
# that are allowed only with zero:

ALWAYS = {
    op.GetVersion,
    op.GetSerialNo,
    op.ReadPort,
    op.GetPositionXY,
    op.GetMarkTime,
    op.Fiber_GetStMO_AP,
    op.StopExecute,
    op.ResetList,
}
ZERO_ONLY = {op.Fiber_SetMo, op.WritePort}
INIT = {
    op.EzcadReset,
    op.Reset,
    op.WriteCorTable,
    op.WriteCorLine,
    op.EnableLaser,
    op.SetControlMode,
    op.SetLaserMode,
    op.SetDelayMode,
    op.SetTiming,
    op.SetStandby,
    op.SetFirstPulseKiller,
    op.SetPwmHalfPeriod,
    op.SetPwmPulseWidth,
    op.SetFpkParam2,
    op.SetFlyRes,
    op.EnableZ,
    op.WriteAnalogPort1,
    op.InputPort,
}
LIST_CONTROL = {op.SetEndOfList, op.SetControlMode}  # and ExecuteList, which has its own tests
EXIT_ONLY = {
    (op.StopExecute, *ZEROS),
    (op.Fiber_SetMo, *ZEROS),
    (op.WritePort, *ZEROS),
    (op.ResetList, *ZEROS),
    (op.SetEndOfList, *ZEROS),
    (op.ReadPort, *ZEROS),  # to wait for READY before the harmless packet
    (op.GetMarkTime, 3, 0, 0, 0, 0),  # asked once after a job's last chunk
}
ROWS = (
    "closed", "open", "idle", "jump list", "preview", "engraving", "exit", "harmless", "fault"
)  # fmt: skip
"""``harmless`` is in force while the harmless list is loaded outside the exit sequence: to
bring the beam home before a start, and over a job's last chunk. It admits what the exit
row admits."""
UNKNOWN_OPCODES = (0x0000, 0x0001, 0x0008, 0x0042, 0x00FF, 0x7FFF, 0x8000, 0x8052, 0xFFFF)
ARGUMENTS = (
    ZEROS,
    (1, 0, 0, 0, 0),
    (LIGHT, 0, 0, 0, 0),
    (0, 1, 0, 0, 0),
    (0xFFFF,) * 5,
    (3, 0, 0, 0, 0),
)


def allowed_by_the_contract(
    row: str, opcode: int, params: tuple, *, oscillator_open: bool = False
) -> bool:
    """Changed 2026-11-18 (the oscillator, EZCAD2's way): ``oscillator_open`` says that the
    link's own record has the host's oscillator open (ezcad, between a chunk's on and the
    off after it). Then a ResetList in the engraving row is refused: no chunk is begun with
    the oscillator open. The one single command that can emit which the rule admits, the
    exact Fiber_SetMo(1) for a whole chunk not yet run, never meets this table: in the
    engraving row the rig's start has already run its chunk. Tests of its own follow."""
    if row in ("closed", "fault"):
        return False
    if opcode == op.Fiber_SetMo and params != ZEROS:
        return False  # ruling 1: refused in every mode, whatever the row
    if row == "engraving" and opcode == op.ResetList and oscillator_open:
        return False
    if row in ("exit", "harmless"):
        return (opcode, *params) in EXIT_ONLY
    if opcode in ALWAYS or (opcode in ZERO_ONLY and params == ZEROS):
        return True
    if row == "open" and opcode in INIT:
        return True
    if row in ("open", "jump list", "preview", "engraving") and opcode in LIST_CONTROL:
        return True
    return row in ("idle", "jump list", "preview") and (opcode, *params) == (
        op.WritePort,
        LIGHT,
        0,
        0,
        0,
        0,
    )


def rig_in_row(row: str, name: str) -> Rig:
    """A link with the given row of the allow-list table in force."""
    rig = Rig(name)
    if row == "closed":
        return rig
    rig.ready()
    if row == "preview":
        rig.link.start_preview()
    elif row == "engraving":
        rig.engrave()
    elif row == "fault":
        rig.sim.faults = SimFaults(all_ones_reply_at=rig.sim.read_count + 1)
        with pytest.raises(ControllerError):
            rig.link.poll()
    elif row == "open":
        rig.link._row = link._Row.OPENING  # the rows that exist only inside one call
    elif row == "jump list":
        rig.link._row = link._Row.JUMP_LIST
    elif row == "exit":
        rig.link._row = link._Row.EXIT
    elif row == "harmless":
        rig.link._row = link._Row.HARMLESS
    return rig


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("row", ROWS)
def test_every_single_command_against_the_allow_list_of_every_mode(name, row):
    rig = rig_in_row(row, name)
    opcodes = [code for code in op.NAMES if code != op.ExecuteList] + list(UNKNOWN_OPCODES)
    checked = 0
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the rig's start opened
    # its first chunk's oscillator, and nothing has closed it yet. The table here keeps
    # that state itself: ResetList is refused in this row until the table's own
    # Fiber_SetMo(0) goes out. ResetList comes before Fiber_SetMo in op.NAMES, so every
    # form of it is tried while the oscillator is open, and once more after it is closed.
    oscillator_open = name == "ezcad" and row == "engraving"
    refused_resets = 0
    for opcode in opcodes:
        for params in ARGUMENTS:
            if (opcode, *params) == (op.WritePort, 1, 0, 0, 0, 0):
                continue  # the galvoplotter dialect's arming command: tested below
            before = len(rig.sim.records) + len(rig.sim.lost_writes)
            expected = allowed_by_the_contract(row, opcode, params, oscillator_open=oscillator_open)
            if expected:
                rig.link._write(encode_command(opcode, *params))
                assert len(rig.sim.records) + len(rig.sim.lost_writes) == before + 1
                if (opcode, *params) == OFF:
                    oscillator_open = False
            else:
                with pytest.raises(InterlockError):
                    rig.link._write(encode_command(opcode, *params))
                assert len(rig.sim.records) + len(rig.sim.lost_writes) == before, (
                    op.opcode_name(opcode),
                    params,
                )
                refused_resets += opcode == op.ResetList
            checked += 1
    assert checked > 500
    assert rig.sim.emissions == () or row == "engraving"
    if name == "ezcad" and row == "engraving":
        assert refused_resets == len(ARGUMENTS)
        assert oscillator_open is False
        rig.link._write(encode_command(op.ResetList))  # closed now, so it goes
        assert rig.sim.records[-1].opcode == op.ResetList


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("row", ROWS)
def test_never_opcodes_and_emission_commands_are_refused_as_singles_in_every_mode(name, row):
    rig = rig_in_row(row, name)
    sent = len(rig.sim.records)
    for opcode in [*op.NEVER, *UNKNOWN_OPCODES, op.listMarkTo, op.listFiberOpenMO, op.listJumpTo]:
        for params in ARGUMENTS:
            with pytest.raises(InterlockError):
                rig.link._write(encode_command(opcode, *params))
    for value in (2, 3, 0xFFFF):
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(op.Fiber_SetMo, value))
    assert len(rig.sim.records) == sent


@pytest.mark.parametrize("row", [row for row in ROWS if row != "engraving"])
@pytest.mark.parametrize("name", DIALECTS)
def test_single_command_that_opens_the_oscillator_is_refused_outside_engraving(name, row):
    rig = rig_in_row(row, name)
    for command in ((op.Fiber_SetMo, 1), (op.WritePort, 1), (op.WritePort, LIGHT | 1)):
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    assert emitting(rig.sim) == []


OSCILLATOR_ON_IN_ANY_FORM = (
    (op.Fiber_SetMo, 1),
    (op.Fiber_SetMo, 2),
    (op.Fiber_SetMo, 0xFFFF),
    (op.Fiber_SetMo, 0, 1),
    (op.Fiber_SetMo, 0, 0, 0, 0, 1),
    (op.Fiber_SetMo, 1, 1, 1, 1, 1),
)


@pytest.mark.parametrize("row", ROWS)
@pytest.mark.parametrize("name", DIALECTS)
def test_single_command_that_opens_the_oscillator_is_refused_in_every_mode(name, row):
    # The designer's ruling 1 of 2026-11-16: Fiber_SetMo with any non-zero argument is
    # refused in every mode, engraving included, in both dialects. The oscillator is opened
    # only from inside a mark chunk's own list.
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): every form is still refused in
    # every row as the rig leaves it; in the engraving row its start has already run its
    # chunk. But in ezcad that start itself sent one oscillator-on, its first chunk's, as
    # the rule says; the record is held to exactly that one. The rule's one moment, the
    # exact on for a whole chunk not yet run, has tests of its own below.
    rig = rig_in_row(row, name)
    sent = len(rig.sim.records) + len(rig.sim.lost_writes)
    for command in OSCILLATOR_ON_IN_ANY_FORM:
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    assert len(rig.sim.records) + len(rig.sim.lost_writes) == sent
    if name == "ezcad" and row == "engraving":
        assert len(check_the_host_oscillator_rule(rig)) == 1
        return
    assert all(
        record.data == ZEROS
        for record in rig.sim.records
        if record.kind == "single" and record.opcode == op.Fiber_SetMo
    )


@pytest.mark.parametrize("name", ["galvoplotter"])
def test_single_command_that_opens_the_oscillator_is_refused_for_a_loaded_chunk_too(name):
    # The moment at which the contract's table admitted it in the galvoplotter dialect: a
    # chunk wholly uploaded and not yet started.
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): galvoplotter only, unchanged. In
    # ezcad the rule admits the exact on here, once:
    # test_ezcad_admits_only_the_exact_oscillator_on_for_a_loaded_chunk_and_only_once.
    rig = begun(name)
    rig.link._write(encode_command(op.ResetList))
    rig.link._write(rig.mark.chunks[0].packets[0])
    rig.link._write(encode_command(op.SetEndOfList, 0))
    for command in OSCILLATOR_ON_IN_ANY_FORM:
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    rig.link._write(encode_command(op.ExecuteList))
    for command in OSCILLATOR_ON_IN_ANY_FORM:
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))


def test_refusal_by_the_allow_list_is_logged_at_the_highest_level(caplog):
    # errors.py: an InterlockError "must always be logged at the highest level".
    rig = Rig().ready()
    caplog.set_level(logging.DEBUG, logger="laserstation.lmc.link")
    with pytest.raises(InterlockError, match="refused"):
        rig.link._write(encode_command(op.Fiber_SetMo, 1))
    assert [record.levelno for record in caplog.records] == [logging.CRITICAL]
    assert "Fiber_SetMo" in caplog.records[0].getMessage()


def test_fault_is_logged_as_an_error(caplog):
    rig = Rig().ready()
    rig.sim.faults = SimFaults(all_ones_reply_at=rig.sim.read_count + 1)
    caplog.set_level(logging.ERROR, logger="laserstation.lmc.link")
    with pytest.raises(ControllerError):
        rig.link.poll()
    assert any("fault" in record.getMessage() for record in caplog.records)


def test_ezcad_refuses_the_oscillator_on_once_its_chunk_has_been_started():
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): this was
    # test_ezcad_never_allows_the_single_command_that_opens_the_oscillator. The name no
    # longer holds: the rule admits the exact on once, for a whole chunk not yet run. The
    # assertions still do, because here the start has already run its chunk; one is added:
    # the start's own on is the only one, as the rule says.
    rig = Rig("ezcad").ready()
    rig.engrave()
    for command in ((op.Fiber_SetMo, 1), (op.WritePort, 1)):
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    assert len(check_the_host_oscillator_rule(rig)) == 1


def test_galvoplotter_allows_the_arming_commands_once_for_each_chunk_and_only_when_loaded():
    # "The arming commands" were two in the contract's table: WritePort(bit 0) and
    # Fiber_SetMo(1). Ruling 1 of 2026-11-16 leaves one: output bit 0, once for each loaded
    # chunk. The oscillator-on is refused always.
    rig = Rig("galvoplotter", plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()  # the first chunk is loaded, armed and running: its allowance is spent
    arming = (encode_command(op.WritePort, 1), encode_command(op.Fiber_SetMo, 1))
    for command in arming:
        with pytest.raises(InterlockError):
            rig.link._write(command)

    rig.pump_until(lambda: not rig.sim.running)
    for _ in range(3):  # the second chunk is half uploaded: still not allowed
        rig.link.pump()
        rig.clock.sleep(0.01)
        for command in arming:
            with pytest.raises(InterlockError):
                rig.link._write(command)
    rig.finish()
    sent = wire(rig.sim)
    assert [step for step in sent if step == full((op.WritePort, 1))] == [
        full((op.WritePort, 1))
    ] * 2
    assert full((op.Fiber_SetMo, 1)) not in sent


def begun(name: str) -> Rig:
    """A link that has just entered ENGRAVING and has sent nothing of the job yet. The
    test reaches in for this: from outside, the first chunk goes out in the same call."""
    rig = Rig(name).ready()
    rig.link._begin_job(rig.link._prepared)
    assert rig.link.mode is LinkMode.ENGRAVING
    return rig


PORT_ON, MO_ON = encode_command(op.WritePort, 1), encode_command(op.Fiber_SetMo, 1)
OTHER_ROWS = ("OPENING", "IDLE", "JUMP_LIST", "PREVIEW", "EXIT", "HARMLESS")


def test_galvoplotter_arming_commands_and_execute_list_go_once_for_a_loaded_chunk():
    rig = begun("galvoplotter")
    packet = rig.mark.chunks[0].packets[0]
    for early in (PORT_ON, MO_ON, encode_command(op.ExecuteList)):
        with pytest.raises(InterlockError):
            rig.link._write(early)  # nothing is loaded yet
    rig.link._write(encode_command(op.ResetList))
    for early in (PORT_ON, MO_ON, encode_command(op.ExecuteList)):
        with pytest.raises(InterlockError):
            rig.link._write(early)  # still nothing
    rig.link._write(packet)
    rig.link._write(encode_command(op.SetEndOfList, 0))

    # The chunk is whole. In any other row of the table the two commands stay refused.
    for row in OTHER_ROWS:
        rig.link._row = link._Row[row]
        for command in (PORT_ON, MO_ON):
            with pytest.raises(InterlockError):
                rig.link._write(command)
    rig.link._row = link._Row.ENGRAVING

    # Output bit 0 goes once. The oscillator-on does not go at all (ruling 1 of
    # 2026-11-16; the contract's table admitted it here, once).
    with pytest.raises(InterlockError):
        rig.link._write(MO_ON)
    rig.link._write(PORT_ON)
    with pytest.raises(InterlockError):
        rig.link._write(PORT_ON)  # once
    assert rig.sim.mo_on is False
    rig.link._write(encode_command(op.ExecuteList))
    for command in (PORT_ON, MO_ON, encode_command(op.ExecuteList)):
        with pytest.raises(InterlockError):
            rig.link._write(command)  # and not again once the chunk was started
    assert rig.sim.running
    rig.clock.sleep(0.001)
    assert rig.sim.mo_on  # opened by the chunk's own list
    assert [change.source for change in rig.sim.mo_log if change.value == 1] == ["list"]


def test_ezcad_admits_no_arming_command_and_runs_a_loaded_chunk_only_right_after_its_on():
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): this was
    # test_ezcad_never_admits_the_arming_commands_even_for_a_loaded_chunk. It refused both
    # of the contract's old arming commands, output bit 0 and Fiber_SetMo(1), and then ran
    # the chunk with ExecuteList alone; the chunk's own list opened the oscillator. Now
    # output bit 0 is still refused, and so is ExecuteList until the on has gone out
    # (tried twice; a refusal spends nothing). The on goes once, and after it neither
    # arming command again. What can emit is the chunk's marks and the host's one on: the
    # chunk holds no listFiberOpenMO.
    rig = begun("ezcad")
    rig.link._write(encode_command(op.ResetList))
    rig.link._write(rig.mark.chunks[0].packets[0])
    rig.link._write(encode_command(op.SetEndOfList, 0))
    for command in (PORT_ON, EXECUTE, EXECUTE):
        with pytest.raises(InterlockError):
            rig.link._write(command)
    rig.link._write(MO_ON)
    for command in (PORT_ON, MO_ON):
        with pytest.raises(InterlockError):
            rig.link._write(command)
    rig.link._write(EXECUTE)
    marks = rig.mark.chunks[0].marks
    assert emitting(rig.sim) == [*["listMarkTo"] * marks, "Fiber_SetMo"]
    rig.clock.sleep(0.1)
    assert len(rig.sim.emissions) == marks
    assert all(emission.mo_on for emission in rig.sim.emissions)
    assert [change.source for change in rig.sim.mo_log if change.value == 1] == ["single"]


# ---------------------------------------------- the oscillator rule (ezcad, 2026-11-18)
#
# Added 2026-11-18 (the oscillator, EZCAD2's way; owner decision). In the ezcad dialect
# SafeLink admits one single command that can emit: Fiber_SetMo(1), exactly (1, 0, 0, 0,
# 0), in ENGRAVING, once for each chunk, when the whole chunk is in the board and has not
# run, as the very last write before that chunk's ExecuteList. After it, nothing but that
# ExecuteList; and in ezcad an ExecuteList only right after it. A ResetList in ENGRAVING is
# refused while the link's own record has the oscillator open. Every other row, moment and
# form refuses it, and galvoplotter refuses it always. These tests pin it from each side.

OTHER_OSCILLATOR_FORMS = (
    *(command for command in OSCILLATOR_ON_IN_ANY_FORM if full(command) != OPEN),
    (op.Fiber_SetMo, 1, 0, 0, 0, 1),
    (op.Fiber_SetMo, 1, 1),
    (op.Fiber_SetMo, 3),
)
"""Every non-zero Fiber_SetMo of these tests but the exact on. Refused everywhere, at the
rule's one moment too."""

ZIGZAG_PLAN = make_plan([PlanPass("outline", OUTLINE, (MarkPath(ZIGZAG),))], digest="12" * 32)
"""One chunk of six packets, with ``max_chunk_s=1.0``."""


def loaded(rig: Rig, chunk: int = 0) -> Rig:
    """Upload one chunk of the job whole, as the link does, through its one write: the
    ResetList, then each packet with its SetEndOfList. Nothing of the chunk has run."""
    rig.link._command(op.ResetList)
    for packet in rig.mark.chunks[chunk].packets:
        rig.clock.sleep(0.001)  # READY is clear for half a millisecond after a commit
        rig.link._write(packet)
        rig.link._command(op.SetEndOfList, 0)
    return rig


def test_ezcad_admits_only_the_exact_oscillator_on_for_a_loaded_chunk_and_only_once():
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): this was the ezcad case of
    # test_single_command_that_opens_the_oscillator_is_refused_for_a_loaded_chunk_too,
    # which demanded every form refused at this moment. The rule now admits one form here,
    # the exact Fiber_SetMo(1), once. Every other form is still refused, and is tried first,
    # so that no refusal can spend the allowance. After the on every form is refused again,
    # the exact one included, and so after the chunk's ExecuteList.
    rig = loaded(begun("ezcad"))
    sent = len(rig.sim.records)
    for command in OTHER_OSCILLATOR_FORMS:
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    assert len(rig.sim.records) == sent
    rig.link._write(MO_ON)
    for command in OSCILLATOR_ON_IN_ANY_FORM:
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    rig.link._write(EXECUTE)
    for command in OSCILLATOR_ON_IN_ANY_FORM:
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    assert wire(rig.sim, sent, polls=True) == [OPEN, EXECUTE_LIST]
    assert (rig.sim.running, rig.sim.mo_on, rig.sim.mo_source) == (True, True, "single")


@pytest.mark.parametrize("name", DIALECTS)
def test_oscillator_on_goes_only_in_the_engraving_row_for_a_whole_chunk_not_yet_run(name):
    """Added 2026-11-18: at the rule's one moment, a whole chunk in the board and not yet
    run, the exact on is refused in every other row of the table, and those refusals write
    and spend nothing. Back in the engraving row ezcad admits it; galvoplotter refuses it
    there too, because its lists open the oscillator themselves."""
    rig = loaded(begun(name))
    sent = len(rig.sim.records)
    for row in ("NOTHING", *OTHER_ROWS):
        rig.link._row = link._Row[row]
        with pytest.raises(InterlockError):
            rig.link._write(MO_ON)
    rig.link._row = link._Row.ENGRAVING
    assert len(rig.sim.records) == sent
    if name == "galvoplotter":
        with pytest.raises(InterlockError):
            rig.link._write(MO_ON)
        assert rig.sim.mo_on is False
        return
    rig.link._write(MO_ON)
    assert wire(rig.sim, sent, polls=True) == [OPEN]
    assert (rig.sim.mo_on, rig.sim.mo_source, rig.sim.running) == (True, "single", False)


def test_ezcad_oscillator_on_is_refused_until_the_whole_chunk_is_in_the_board():
    """Added 2026-11-18: with nothing loaded, after the chunk's ResetList, after each of the
    first five of its six packets, and after the sixth while it is written but not yet
    committed, the on is refused, and so is ExecuteList; the refusals write and spend
    nothing. Once the sixth is in and committed, the on goes, then ExecuteList, and the whole
    chunk marks. (The moment between the last packet and its SetEndOfList used to admit both:
    the link's record counted the chunk whole once its last packet was written. Found by
    this file's rewrite and closed the same day; the link itself never sent them there.)"""
    rig = Rig("ezcad", plan=ZIGZAG_PLAN, max_chunk_s=1.0).ready()
    rig.link._begin_job(rig.link._prepared)
    (packets,) = [chunk.packets for chunk in rig.mark.chunks]
    assert len(packets) == 6

    def refused() -> None:
        before = len(rig.sim.records)
        for command in (MO_ON, EXECUTE):
            with pytest.raises(InterlockError):
                rig.link._write(command)
        assert len(rig.sim.records) == before

    refused()  # nothing loaded
    rig.link._command(op.ResetList)
    refused()  # an empty memory
    for packet in packets[:5]:
        rig.clock.sleep(0.001)
        rig.link._write(packet)
        rig.link._command(op.SetEndOfList, 0)
        refused()  # part of the chunk
    rig.clock.sleep(0.001)
    rig.link._write(packets[5])
    refused()  # the whole chunk written, its last packet not yet committed
    assert rig.sim.pending_packets == 1
    rig.link._command(op.SetEndOfList, 0)
    rig.link._write(MO_ON)
    rig.link._write(EXECUTE)
    rig.clock.sleep(1.5)
    assert len(rig.sim.emissions) == 1400
    assert all(emission.mo_on for emission in rig.sim.emissions)
    assert bad_flags(rig.sim) == []


def test_ezcad_oscillator_on_goes_once_for_each_chunk_and_never_after_its_execute_list():
    """Added 2026-11-18: the on goes once for a loaded chunk. A second is refused at once,
    after the chunk's ExecuteList while it runs, after it has ended, and after the host's
    off while nothing new is loaded. Only once the next chunk is whole in the board does
    the next on go."""
    rig = loaded(begun("ezcad"))
    rig.link._command(op.Fiber_SetMo, 1)
    with pytest.raises(InterlockError):
        rig.link._write(MO_ON)  # twice for one chunk
    rig.link._command(op.ExecuteList)
    assert rig.sim.running
    with pytest.raises(InterlockError):
        rig.link._write(MO_ON)  # after its ExecuteList, while it runs
    rig.clock.sleep(0.1)
    assert rig.link.poll().busy is False
    with pytest.raises(InterlockError):
        rig.link._write(MO_ON)  # after it has ended
    rig.link._command(op.Fiber_SetMo, 0)
    with pytest.raises(InterlockError):
        rig.link._write(MO_ON)  # closed, and nothing new loaded
    loaded(rig, chunk=1)
    rig.link._command(op.Fiber_SetMo, 1)
    rig.link._command(op.ExecuteList)
    assert len(check_the_host_oscillator_rule(rig)) == 2
    changes = [(change.value, change.source) for change in rig.sim.mo_log]
    assert changes[-3:] == [(1, "single"), (0, "single"), (1, "single")]


def test_ezcad_after_the_oscillator_on_only_that_chunks_execute_list_goes():
    """Added 2026-11-18: right after the on, the engraving row refuses every single command
    but the chunk's ExecuteList (the oscillator-off, StopExecute, ReadPort, WritePort(0) and
    ResetList among them), every list packet, and ExecuteList with a parameter; nothing is
    written. Then ExecuteList goes, and the chunk's first mark comes at least the
    open-oscillator wait after the on."""
    rig = loaded(begun("ezcad"))
    rig.link._command(op.Fiber_SetMo, 1)
    opened = rig.sim.records[-1].time
    sent = len(rig.sim.records)
    for opcode in [code for code in op.NAMES if code != op.ExecuteList] + list(UNKNOWN_OPCODES):
        for params in ARGUMENTS:
            with pytest.raises(InterlockError):
                rig.link._write(encode_command(opcode, *params))
    # The preview's two packets, the lead-in's and (added 2026-11-19, after review) the
    # loop list's.
    preview_packet, loop_packet = preview_packets(rig.preview)
    for packet in (
        dialect.harmless_packet(rig.settings, FIELD),
        preview_packet,
        loop_packet,
        rig.mark.chunks[0].packets[0],
        rig.mark.chunks[1].packets[0],
    ):
        with pytest.raises(InterlockError):
            rig.link._write(packet)
    for params in ((1,), (0, 0, 0, 0, 1)):
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(op.ExecuteList, *params))
    assert len(rig.sim.records) == sent
    rig.link._command(op.ExecuteList)
    assert wire(rig.sim, sent - 1, polls=True)[:2] == [OPEN, EXECUTE_LIST]
    rig.clock.sleep(0.1)
    assert rig.sim.emissions
    wait_s = rig.settings.open_mo_delay_ms / 1000
    assert rig.sim.emissions[0].start_time - opened >= wait_s - 1e-9


def test_ezcad_a_stop_right_after_the_oscillator_on_closes_it_first_and_runs_nothing():
    """Added 2026-11-18: a failure between a chunk's on and its ExecuteList goes to the exit
    row, which admits the oscillator-off that the engraving row refuses there. A stop at
    that moment sends the off as its very next transfer, never runs the chunk, and leaves
    the harmless list in its place."""
    rig = loaded(begun("ezcad"))
    rig.link._command(op.Fiber_SetMo, 1)
    with pytest.raises(InterlockError):
        rig.link._write(encode_command(op.Fiber_SetMo, 0))  # not in the engraving row
    stopping = len(rig.sim.records)

    rig.link.stop("the pedal was pressed")

    assert wire(rig.sim, stopping, polls=True)[:2] == OFF_THEN_STOP
    assert list_starts_of_marks(rig) == []
    assert rig.link.mode is LinkMode.IDLE
    rig.leave_alone(0.5)
    assert rig.sim.emissions == ()
    assert_left_safe(rig)
    assert bad_flags(rig.sim) == []


def test_ezcad_reset_list_in_engraving_is_refused_while_the_oscillator_is_open():
    """Added 2026-11-18: once a chunk's on has gone out, a ResetList in the engraving row is
    refused, with or without a parameter, while the chunk runs and after it has ended,
    until the host's off: no chunk is begun with the oscillator open. The link's own pump
    then sends that off first, before the chunk's GetMarkTime and anything of the next."""
    rig = Rig("ezcad").ready()
    rig.engrave()
    assert rig.sim.running
    resets = (encode_command(op.ResetList), encode_command(op.ResetList, 1))
    for command in resets:
        with pytest.raises(InterlockError):
            rig.link._write(command)
    rig.leave_alone(0.2)
    assert rig.link.poll().busy is False
    assert rig.sim.mo_on
    for command in resets:
        with pytest.raises(InterlockError):
            rig.link._write(command)
    before = len(rig.sim.records)

    rig.link.pump()

    (packet,) = rig.mark.chunks[1].packets
    reset = full((op.ResetList,))
    expected = [OFF, full((op.GetMarkTime, 3)), reset, packet, COMMIT, OPEN, EXECUTE_LIST]
    assert wire(rig.sim, before) == expected


def test_ezcad_oscillator_on_is_refused_while_the_link_counts_the_oscillator_open():
    """Added 2026-11-18: the rule's last guard, by itself. A whole chunk not yet run, but
    the link's own record still has an earlier chunk's oscillator open: the on is refused,
    and with it the ExecuteList. No path of the link reaches this, since the ResetList that
    begins a chunk is refused while the oscillator is open (the test above). The test
    forces the record, to show that this guard holds alone."""
    rig = loaded(begun("ezcad"))
    rig.link._mo_open = True  # as if an earlier chunk's off had not gone out
    sent = len(rig.sim.records)
    for command in (MO_ON, EXECUTE):
        with pytest.raises(InterlockError):
            rig.link._write(command)
    assert len(rig.sim.records) == sent
    rig.link._mo_open = False
    rig.link._write(MO_ON)
    rig.link._write(EXECUTE)
    assert wire(rig.sim, sent, polls=True) == [OPEN, EXECUTE_LIST]


def test_ezcad_oscillator_on_needs_a_fresh_status_that_shows_no_list_running():
    """Added after review (2026-11-18), finding 3, the rule's own guard by itself: a whole
    chunk not yet run, but the link's last status shows BUSY, or was not read in the call
    now running: the on is refused, and with it the ExecuteList, and nothing is written.
    The test forces the link's record; from outside, ``_start_chunk`` faults first (the
    next test)."""
    rig = loaded(begun("ezcad"))
    sent = len(rig.sim.records)
    status = rig.link._status
    assert not status & STATUS_BUSY
    assert rig.link._fresh
    for forced in ({"_status": status | STATUS_BUSY}, {"_fresh": False}):
        for field, value in forced.items():
            setattr(rig.link, field, value)
        for command in (MO_ON, EXECUTE):
            with pytest.raises(InterlockError):
                rig.link._write(command)
        rig.link._status, rig.link._fresh = status, True
    assert len(rig.sim.records) == sent
    rig.link._write(MO_ON)
    rig.link._write(EXECUTE)
    assert wire(rig.sim, sent, polls=True) == [OPEN, EXECUTE_LIST]


class RemarkJustBeforeTheOn(SimLmc):
    """Added after review (2026-11-18), finding 3: a board whose ReMark input goes active
    once, when armed, at the first status poll that comes straight after a commit. For a
    later chunk of one packet that is the poll the link makes just before the chunk's
    oscillator-on: the board then runs the chunk by itself, before the host has opened the
    oscillator (as the head's Mark button would)."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.armed = False
        self.fired_at: int | None = None  # how many records the board had then

    def write(self, data: bytes) -> None:
        if self.armed and len(data) == COMMAND_BYTES and self.records:
            last = self.records[-1]
            opcode, _ = decode_command(data)
            if opcode == op.ReadPort and last.kind == "single" and last.opcode == op.SetEndOfList:
                self.armed = False
                self.fired_at = len(self.records)
                self.set_input(REMARK_BIT, 0)
                self.set_input(REMARK_BIT, 1)
        super().write(data)


def test_ezcad_no_oscillator_on_for_a_chunk_the_board_started_by_itself():
    """Added after review (2026-11-18), finding 3: the oscillator-on goes out only when the
    status poll just before it shows no list running. Here the board runs a later chunk by
    itself (its ReMark input goes active between the chunk's commit and that poll). The
    link sends no oscillator-on for it and faults (``ControllerProtocolError``), and its
    exit sequence, the oscillator-off first, stops the list: the chunk ran dark for as long
    as it ran, and the oscillator ends off."""
    rig = Rig(
        "ezcad",
        plan=PLAN,
        max_chunk_s=0.05,
        board=RemarkJustBeforeTheOn,
        options=SimOptions(remark_bit=REMARK_BIT, power_on_mo=False, power_on_port=0),
        idle_input_word=None,
    ).ready()
    assert len(rig.mark.chunks) >= 3
    assert all(len(chunk.packets) == 1 for chunk in rig.mark.chunks)
    rig.engrave()
    ons = host_oscillator_ons(rig.sim)
    assert len(ons) == 1  # the first chunk's
    rig.sim.armed = True

    with pytest.raises(ControllerProtocolError, match="did not start"):
        rig.finish()

    fired = rig.sim.fired_at
    assert fired is not None
    assert len(rig.sim.flags_of(REMARK)) == 1  # the board did run the chunk by itself
    assert host_oscillator_ons(rig.sim) == ons  # and got no oscillator-on for it
    assert rig.link.mode is LinkMode.FAULT
    assert wire(rig.sim, fired)[:2] == OFF_THEN_STOP  # the poll, then the exit sequence
    began = rig.sim.records[fired].time
    assert all(not e.mo_on for e in rig.sim.emissions if e.start_time >= began)
    rig.leave_alone(1.0)
    assert not rig.sim.running
    assert rig.sim.mo_on is False


@pytest.mark.parametrize("kind", ["write fails", "write fails but arrives"])
def test_ezcad_a_link_opened_again_counts_the_oscillator_open_until_its_off_has_gone_out(kind):
    """Added after review (2026-11-18): ``oscillator_may_be_open`` is cleared only by an
    oscillator-off that has gone out, the safe state's when the link is opened again
    included, and by nothing else: not by ``close()``, not by the start of ``open()``.
    Here a read fails while a chunk runs with the host's oscillator open, which closes the
    transport; the link is closed (nothing goes out) and opened again, and that open's
    very first write, the safe state's oscillator-off, fails too. The link must still
    count the oscillator open: if it arrived, nobody can tell (the second case). Opened
    once more, with the board answering, the off goes out and only then does it say
    closed."""
    rig = Rig("ezcad").ready()
    rig.engrave()
    assert rig.sim.running
    rig.sim.faults = SimFaults(fail_read=rig.sim.read_count + 1)
    with pytest.raises(ControllerTimeout):
        rig.link.pump()
    assert rig.link.mode is LinkMode.FAULT
    rig.leave_alone(1.0)
    assert left_open_by_the_host(rig.sim.records)
    assert rig.sim.mo_on is True
    sent = len(rig.sim.records)
    rig.link.close()
    assert len(rig.sim.records) == sent
    assert rig.link.oscillator_may_be_open

    rig.sim.faults = FAULT_KINDS[kind](rig.sim.write_count + 1)
    with pytest.raises(ControllerTimeout):
        rig.link.open()

    assert rig.link.mode is LinkMode.CLOSED
    assert rig.link.oscillator_may_be_open
    arrived = rig.sim.records[sent:]
    if kind == "write fails":
        assert arrived == ()
        assert rig.sim.mo_on is True
    else:
        assert [(r.opcode, *r.data) for r in arrived] == [OFF]
        assert rig.sim.mo_on is False

    rig.sim.faults = SimFaults()
    reopening = len(rig.sim.records)
    rig.link.open()
    assert wire(rig.sim, reopening)[0] == OFF
    assert not rig.link.oscillator_may_be_open
    assert rig.sim.mo_on is False


@pytest.mark.parametrize("name", DIALECTS)
def test_oscillator_on_is_refused_at_every_moment_between_the_links_own_calls(name):
    """Added 2026-11-18: from outside the link's own calls there is no moment at which the
    on is admitted. Between every two calls of a whole session (connect, the red dot, a job
    whose second chunk of six packets goes out over several pumps, the close) it is
    refused, and nothing is written. In ezcad the link's own calls send it, once for each
    chunk, as the rule says; in galvoplotter never."""
    rig = Rig(name, plan=BIG_PLAN, max_chunk_s=1.0)
    attempts = []

    def try_it() -> None:
        before = len(rig.sim.records)
        with pytest.raises(InterlockError):
            rig.link._write(MO_ON)
        assert len(rig.sim.records) == before
        attempts.append(rig.link.mode)

    try_it()
    rig.link.open()
    try_it()
    rig.link.prepare(rig.mark, rig.preview, rig.plan, LIMITS)
    rig.link.start_preview()
    for _ in range(30):
        rig.link.pump()
        try_it()
        rig.clock.sleep(0.003)
    rig.release()
    rig.link.start_engrave(rig.permit())
    try_it()
    while not rig.link.pump().finished:
        try_it()
        rig.clock.sleep(0.003)
    try_it()
    rig.link.close()
    try_it()

    assert attempts.count(LinkMode.ENGRAVING) > 10
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)
    ons = check_the_host_oscillator_rule(rig)
    assert len(ons) == (len(rig.mark.chunks) if name == "ezcad" else 0)


class SlowToOpen(SimLmc):
    """Added 2026-11-18: a board on which the transfer of Fiber_SetMo(1) takes ``delay_s``
    once the board has taken it: a host pause inside that one transfer."""

    delay_s = 0.2

    def write(self, data: bytes) -> None:
        super().write(data)
        if data == MO_ON:
            self.clock.sleep(self.delay_s)


def test_ezcad_first_light_is_checked_again_after_the_oscillator_on():
    """Added 2026-11-18: the start checks first light once more after the on. Here the on's
    own transfer takes 0.2 s: not a stall, but too long for first light within half a second
    of a permit 0.35 s old. No ExecuteList goes out, the link faults, and the exit
    sequence's first transfer, straight after the on, is the oscillator-off."""
    rig = Rig("ezcad", board=SlowToOpen).ready()
    rig.release()

    with pytest.raises(ControllerTimeout, match="half a second"):
        rig.link.start_engrave(rig.permit(age_s=0.35))

    assert rig.link.mode is LinkMode.FAULT
    assert rig.gate.said_yes
    (index,) = host_oscillator_ons(rig.sim)
    assert wire(rig.sim, index, polls=True)[:3] == [OPEN, *OFF_THEN_STOP]
    assert list_starts_of_marks(rig) == []
    rig.leave_alone(0.5)
    assert rig.sim.emissions == ()
    assert_left_safe(rig)


def test_ezcad_host_lost_in_a_chunks_window_leaves_the_oscillator_on_until_a_link_opens():
    """Added 2026-11-18: the accepted trade-off, whole. The host is lost while a chunk's
    oscillator is open; here it stops calling the link. The chunk ends by itself, nothing is
    marked after it, and the oscillator stays on with no list running. A link opened again
    on the board (a restarted station, or safeoff) closes it as its very first transfer."""
    rig = Rig("ezcad", options=QUIET).ready()
    rig.engrave()
    assert rig.sim.running
    rig.leave_alone(1.0)
    assert check_the_host_oscillator_after_a_cut(rig, alive=True, where="quiet") is True
    marks = len(rig.sim.emissions)
    rig.leave_alone(2.0)
    assert rig.sim.mo_on
    assert len(rig.sim.emissions) == marks

    rig.sim.close()  # the lost host's handle goes with it
    again = SafeLink(
        rig.sim,
        rig.settings,
        FIELD,
        cor=None,
        redeem=Gate(),
        clock=rig.clock.now,
        sleep=rig.clock.sleep,
    )
    reopening = len(rig.sim.records)
    again.open()

    assert wire(rig.sim, reopening, polls=True)[0] == OFF
    assert_left_safe(rig)
    assert len(rig.sim.emissions) == marks


@pytest.mark.parametrize(
    ("name", "which", "commands"),
    [
        ("ezcad", "chunk_open", ()),
        ("ezcad", "chunk_open", ((op.Fiber_SetMo, 2),)),
        ("ezcad", "chunk_open", ((op.Fiber_SetMo, 1), (op.Fiber_SetMo, 1))),
        ("ezcad", "chunk_open", ((op.WritePort, 1), (op.Fiber_SetMo, 1))),
        ("galvoplotter", "chunk_open", ((op.Fiber_SetMo, 1),)),
        ("ezcad", "chunk_after", ()),
        ("galvoplotter", "chunk_after", ()),
        ("ezcad", "chunk_after", ((op.Fiber_SetMo, 0), (op.WritePort, 0))),
        ("ezcad", "chunk_after", ((op.Fiber_SetMo, 1),)),
    ],
    ids=[
        "ezcad opens nothing",
        "ezcad opens with 2",
        "ezcad opens twice",
        "ezcad arms, then opens",
        "galvoplotter opens",
        "ezcad closes nothing",
        "galvoplotter closes nothing",
        "ezcad closes, then more",
        "ezcad opens after a chunk",
    ],
)
def test_link_made_with_a_dialect_that_switches_the_oscillator_otherwise_is_refused(
    monkeypatch, name, which, commands
):
    """Added 2026-11-18: which dialect's host opens the oscillator, with what, and that the
    oscillator-off and only that follows every chunk, are written out in link.py. A dialect
    module that says otherwise is refused when the link is made."""
    monkeypatch.setattr(dialect, which, lambda settings_: commands)
    with pytest.raises(ConfigError, match="oscillator"):
        Rig(name)


def test_ezcad_job_goes_out_as_the_oscillator_rule_writes_it():
    """Added 2026-11-18 (the oscillator, EZCAD2's way): a whole ezcad job from the red dot,
    against the wire written out by hand from the rule, not taken from dialect.py. Before
    the first chunk: StopExecute and the harmless list (the red dot was stopped), then
    WritePort(0) and Fiber_GetStMO_AP. Each chunk: ResetList, its packets each with
    SetEndOfList(0), Fiber_SetMo(1), ExecuteList. After each chunk but the last:
    Fiber_SetMo(0), GetMarkTime(3). After the last: Fiber_SetMo(0), ResetList, the
    harmless packet, SetEndOfList(0), GetMarkTime(3), ExecuteList, WritePort(0)."""
    rig = Rig("ezcad", plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.link.start_preview()
    rig.pump(0.1)
    start = len(rig.sim.records)
    rig.engrave()
    rig.finish()

    assert [len(chunk.packets) for chunk in rig.mark.chunks] == [1, 6]
    harmless = dialect.harmless_packet(rig.settings, FIELD)
    reset, mark_time = full((op.ResetList,)), full((op.GetMarkTime, 3))
    port_off = full((op.WritePort, 0))
    expected = [full((op.StopExecute,)), reset, harmless, COMMIT, EXECUTE_LIST]
    expected += [port_off, full((op.Fiber_GetStMO_AP,))]
    for number, chunk in enumerate(rig.mark.chunks):
        if number:
            expected += [OFF, mark_time]
        expected.append(reset)
        for packet in chunk.packets:
            expected += [packet, COMMIT]
        expected += [OPEN, EXECUTE_LIST]
    expected += [OFF, reset, harmless, COMMIT, mark_time, EXECUTE_LIST, port_off]
    assert wire(rig.sim, start) == expected


@pytest.mark.parametrize("name", DIALECTS)
def test_chunk_that_was_reset_half_way_cannot_be_finished_or_run(name):
    rig = Rig(name, plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()
    rig.pump_until(lambda: not rig.sim.running)
    rig.link.pump()  # the first of the second chunk's six packets
    packets = rig.mark.chunks[1].packets

    rig.link._write(encode_command(op.ResetList))

    for packet in packets:
        with pytest.raises(InterlockError):
            rig.link._write(packet)
    with pytest.raises(InterlockError):
        rig.link._write(encode_command(op.ExecuteList))


# -------------------------------------------------------------------------- ExecuteList

EXECUTE = encode_command(op.ExecuteList)


@pytest.mark.parametrize("row", ["open", "jump list", "preview", "exit"])
def test_execute_list_with_an_argument_is_refused(row):
    rig = rig_in_row(row, "ezcad")
    rig.link._write(encode_command(op.ResetList))
    rig.link._write(dialect.harmless_packet(rig.settings, FIELD)) if row in (
        "open",
        "exit",
    ) else None
    for params in ((1,), (0, 0, 0, 0, 1)):
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(op.ExecuteList, *params))
    if row in ("open", "exit"):
        # Since 2026-11-20 the packet must be committed first, in every row, and the leave
        # is used up: a second ExecuteList without a new reset is refused.
        with pytest.raises(InterlockError):
            rig.link._write(EXECUTE)  # written, not committed
        rig.link._write(encode_command(op.SetEndOfList, 0))
        rig.link._write(EXECUTE)  # without an argument, and committed, it goes
        with pytest.raises(InterlockError):
            rig.link._write(EXECUTE)  # once


@pytest.mark.parametrize("row", ["closed", "idle", "fault"])
def test_execute_list_is_refused_where_no_list_may_run(row):
    rig = rig_in_row(row, "ezcad")
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)


@pytest.mark.parametrize("name", DIALECTS)
def test_execute_list_is_refused_when_memory_may_hold_marks(name):
    # A chunk has ended and is still in the board's memory. Whatever row is in force,
    # ExecuteList would run it again, so it is refused until the memory was reset and a
    # list that cannot emit was loaded.
    rig = Rig(name).ready()
    rig.engrave()
    rig.leave_alone(0.2)
    assert rig.sim.memory_can_emit
    marks = len(rig.sim.emissions)
    for row in (
        link._Row.ENGRAVING,
        link._Row.PREVIEW,
        link._Row.JUMP_LIST,
        link._Row.EXIT,
        link._Row.OPENING,
    ):
        rig.link._row = row
        with pytest.raises(InterlockError):
            rig.link._write(EXECUTE)
    rig.leave_alone(0.2)
    assert len(rig.sim.emissions) == marks


def test_execute_list_is_refused_on_an_empty_memory_and_before_the_first_reset():
    rig = Rig()
    rig.sim.open()
    rig.link._row = link._Row.OPENING
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)  # what the board holds from before is not known
    rig.link._write(encode_command(op.ResetList))
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)  # nothing to run
    rig.link._write(dialect.harmless_packet(rig.settings, FIELD))
    # Changed 2026-11-20 (stricter, for every list): a written packet is not enough; it
    # must be committed, and then ExecuteList goes once for each reset.
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)  # written, not yet committed
    rig.link._write(encode_command(op.SetEndOfList, 0))
    rig.link._write(EXECUTE)
    assert rig.sim.records[-1].opcode == op.ExecuteList
    sent = len(rig.sim.records)
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)  # a second one into the same list
    rig.link._write(encode_command(op.SetEndOfList, 0))
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)  # nor after another commit
    assert [r.opcode for r in rig.sim.records[sent:]] == [op.SetEndOfList]
    rig.link._write(encode_command(op.ResetList))
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)  # the reset emptied the memory


def test_execute_list_runs_a_chunk_once_and_only_when_it_is_whole():
    rig = Rig("ezcad", plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)  # the first chunk was already started
    rig.pump_until(lambda: not rig.sim.running)
    rig.link.pump()
    with pytest.raises(InterlockError):
        rig.link._write(EXECUTE)  # one of six packets of the second chunk is loaded


@pytest.mark.parametrize("name", DIALECTS)
def test_execute_list_waits_until_the_chunks_last_packet_is_committed(name):
    """Added 2026-11-18, while the link's tests were rewritten for the oscillator rule: a
    chunk whose last packet is written but not yet committed (no SetEndOfList after it) is
    not in the board's list memory. ExecuteList is refused until the commit, in both
    dialects, and so is the ezcad dialect's oscillator-on; the refusals write and spend
    nothing. Until then the link counted a chunk whole as soon as its last packet was
    written. The link itself never sent either there; this holds whoever asks."""
    rig = Rig(name).ready()
    rig.link._begin_job(rig.link._prepared)
    packet, *_ = rig.mark.chunks[0].packets
    assert len(rig.mark.chunks[0].packets) == 1
    rig.link._command(op.ResetList)
    rig.clock.sleep(0.001)
    rig.link._write(packet)
    assert rig.sim.pending_packets == 1
    before = len(rig.sim.records)
    for command in (EXECUTE, MO_ON):
        with pytest.raises(InterlockError):
            rig.link._write(command)
    assert len(rig.sim.records) == before
    rig.link._command(op.SetEndOfList, 0)
    for step in (*dialect.chunk_arm(rig.settings), *dialect.chunk_open(rig.settings)):
        rig.link._write(encode_command(*step))
    rig.link._write(EXECUTE)
    rig.clock.sleep(0.2)
    assert not rig.sim.running
    assert rig.sim.emissions
    assert all(emission.mo_on for emission in rig.sim.emissions)
    assert bad_flags(rig.sim) == []


# ------------------------------------------------------------------------ list packets


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("row", ROWS)
def test_list_packets_against_the_allow_list_of_every_mode(name, row):
    rig = rig_in_row(row, name)
    harmless = dialect.harmless_packet(rig.settings, FIELD)
    # The lead-in is the preview packet due right after start_preview. The loop list's
    # (since 2026-11-19) is due in no row here: in the preview row the beam is still at the
    # centre, where only the lead-in may begin.
    preview_packet, loop_packet = preview_packets(rig.preview)
    first, second = rig.mark.chunks[0].packets[0], rig.mark.chunks[1].packets[0]
    (padding,) = build_packets([])
    jump_only = build_packets(
        [(op.listReadyMark,), (op.listJumpSpeed, 100), (op.listJumpTo, 1, 1)]
    )[0]
    twin = bytes(bytearray(preview_packet))  # the same bytes in another object
    if name == "ezcad" and row == "engraving":
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): the start opened its first
        # chunk's oscillator and nothing has closed it, so the ResetList below is refused
        # first. The host's off lets it go, as the link's own pump sends it after a chunk.
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(op.ResetList))
        rig.link._write(encode_command(op.Fiber_SetMo, 0))
    rig.link._write(encode_command(op.ResetList)) if row not in ("closed", "fault") else None
    allowed = {
        "open": [harmless],
        "exit": [harmless],
        "harmless": [harmless],
        "preview": [preview_packet],
        # The first chunk has gone out and, as far as the link has seen, still runs: the
        # second chunk's first packet is not due before a status shows that it has ended.
        "engraving": [],
    }.get(row, [])
    candidates = {
        "harmless": harmless,
        "preview": preview_packet,
        "preview twin": twin,
        "preview loop": loop_packet,
        "first mark": first,
        "second mark": second,
        "padding": padding,
        "jumps": jump_only,
    }
    # A packet of padding only was the galvoplotter dialect's harmless packet until
    # 2026-11-16. The harmless packet now jumps home in both dialects (ruling 5), and
    # padding alone is refused in every row of both.
    for what, packet in candidates.items():
        if any(packet is good or (what == "harmless" and packet == good) for good in allowed):
            continue
        before = len(rig.sim.records)
        with pytest.raises(InterlockError):
            rig.link._write(packet)
        assert len(rig.sim.records) == before, (row, what)
    for packet in allowed:
        rig.link._write(packet)
        assert rig.sim.records[-1].data == packet
        with pytest.raises(InterlockError):
            rig.link._write(packet)  # one packet for each reset


def test_mark_packets_go_out_in_order_and_each_once():
    rig = Rig("ezcad", plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()
    rig.pump_until(lambda: not rig.sim.running)
    packets = rig.mark.chunks[1].packets
    assert rig.link.poll().busy is False  # the link has seen the first chunk end
    with pytest.raises(InterlockError):
        rig.link._write(packets[0])  # no reset since the chunk before: it would go behind it
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): the first chunk's oscillator is
    # still open, so the ResetList is refused until the host's off, which the link's own
    # pump sends first once it sees a chunk end. Then the test goes on as it did.
    with pytest.raises(InterlockError):
        rig.link._write(encode_command(op.ResetList))
    rig.link._write(encode_command(op.Fiber_SetMo, 0))
    rig.link._write(encode_command(op.ResetList))
    for wrong in (packets[1], packets[5], rig.mark.chunks[0].packets[0]):
        with pytest.raises(InterlockError):
            rig.link._write(wrong)
    rig.link._write(packets[0])
    for wrong in (packets[0], packets[2]):
        with pytest.raises(InterlockError):
            rig.link._write(wrong)
    rig.link._write(packets[1])
    with pytest.raises(InterlockError):
        rig.link._write(dialect.harmless_packet(rig.settings, FIELD))


@pytest.mark.parametrize(
    "data", [b"", b"\x00" * 11, b"\x00" * 13, b"\x00" * 3071, bytearray(12), "x" * 12]
)
def test_write_refuses_anything_that_is_not_a_command_or_a_packet(data):
    rig = Rig().ready()
    sent = rig.sim.write_count
    with pytest.raises(InterlockError):
        rig.link._write(data)
    assert rig.sim.write_count == sent


def test_first_packet_of_a_chunk_waits_until_the_link_has_seen_the_chunk_before_end():
    rig = Rig("ezcad", plan=BIG_PLAN, max_chunk_s=1.0).ready()
    rig.engrave()
    rig.pump_until(lambda: not rig.sim.running)
    packets = rig.mark.chunks[1].packets
    # The chunk has ended, but the last status the link read still showed it running.
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): its oscillator is still open too,
    # so the ResetList is refused until the host's off. Then the test goes on as it did.
    with pytest.raises(InterlockError):
        rig.link._write(encode_command(op.ResetList))
    rig.link._write(encode_command(op.Fiber_SetMo, 0))
    rig.link._write(encode_command(op.ResetList))
    with pytest.raises(InterlockError):
        rig.link._write(packets[0])
    rig.link.poll()
    rig.link._write(packets[0])


def test_link_made_with_a_harmless_list_that_could_mark_is_refused(monkeypatch):
    def bad_packet(settings_, field):
        return build_packets([(op.listReadyMark,), (op.listMarkTo, CENTRE, CENTRE, 0, 0)])[0]

    monkeypatch.setattr(dialect, "harmless_packet", bad_packet)
    with pytest.raises(ConfigError):
        Rig()


def test_link_made_with_a_harmless_list_that_jumps_away_from_the_centre_is_refused(monkeypatch):
    def bad_packet(settings_, field):
        return build_packets([(op.listReadyMark,), (op.listJumpTo, CENTRE + 1, CENTRE)])[0]

    monkeypatch.setattr(dialect, "harmless_packet", bad_packet)
    with pytest.raises(ConfigError):
        Rig()


@pytest.mark.parametrize(
    "extra", [(op.listWritePort, LIGHT), (op.listDelayTime, 1), (op.listMarkSpeed, 9)]
)
def test_link_made_with_a_harmless_list_that_holds_anything_else_is_refused(monkeypatch, extra):
    def bad_packet(settings_, field):
        return build_packets([(op.listReadyMark,), extra])[0]

    monkeypatch.setattr(dialect, "harmless_packet", bad_packet)
    with pytest.raises(ConfigError):
        Rig()


def test_link_made_with_an_exit_sequence_that_does_not_stop_first_is_refused(monkeypatch):
    real = dialect.exit_sequence

    def bad_exit(settings_, field):
        return real(settings_, field)[1:]

    monkeypatch.setattr(dialect, "exit_sequence", bad_exit)
    with pytest.raises(ConfigError):
        Rig()


def test_link_made_with_an_exit_sequence_that_opens_the_oscillator_is_refused(monkeypatch):
    real = dialect.exit_sequence

    def bad_exit(settings_, field):
        return (*real(settings_, field), (op.Fiber_SetMo, 1))

    monkeypatch.setattr(dialect, "exit_sequence", bad_exit)
    with pytest.raises(ConfigError):
        Rig()


def test_dialect_that_asked_for_a_forbidden_command_would_fault_the_link(monkeypatch):
    # If the sequence data were ever wrong, the allow-list stops it and the link gives up.
    real = dialect.preview_before

    def bad_before(settings_):
        return (*real(settings_), (op.LaserSignalOn,))

    monkeypatch.setattr(dialect, "preview_before", bad_before)
    rig = Rig().ready()

    with pytest.raises(InterlockError):
        rig.link.start_preview()

    assert rig.link.mode is LinkMode.FAULT
    assert emitting(rig.sim) == []
    assert_left_safe(rig)


# ============================================================== commissioning helpers


@pytest.mark.parametrize("name", DIALECTS)
def test_red_light_switches_the_pointer_and_nothing_else(name):
    rig = Rig(name).ready()
    start = len(rig.sim.records)

    rig.link.red_light(True)
    assert rig.sim.port_word == LIGHT
    rig.link.red_light(False)
    assert rig.sim.port_word == 0

    assert wire(rig.sim, start, polls=True) == as_wire([(op.WritePort, LIGHT), (op.WritePort, 0)])
    assert rig.link.mode is LinkMode.IDLE


def test_red_light_uses_the_configured_bit():
    rig = Rig(red_light_bit=4).ready()
    rig.link.red_light(True)
    assert rig.sim.port_word == 0x0010


@pytest.mark.parametrize("name", DIALECTS)
def test_jump_list_runs_once_and_its_time_can_be_read(name):
    rig = Rig(name)
    rig.link.open()
    start = len(rig.sim.records)

    rig.link.run_jump_list(rig.preview)

    (packet,) = rig.preview.chunks[0].packets
    assert wire(rig.sim, start) == as_wire(
        [(op.ResetList,), packet, (op.SetEndOfList, 0), (op.ExecuteList,)]
    )
    assert rig.link.mode is LinkMode.IDLE
    assert rig.link.poll().busy is True
    while rig.link.poll().busy:
        rig.clock.sleep(0.005)
    ran = rig.sim.last_list_s
    assert ran > 0.05
    assert rig.link.last_mark_time_s() == pytest.approx(ran, abs=1e-5)
    rig.leave_alone(0.5)
    assert rig.sim.last_list_s == ran  # it did not run again
    # The row that let the list through is no longer in force: this is IDLE again.
    for command in ((op.SetEndOfList, 0), (op.ExecuteList,), (op.SetControlMode, 1)):
        with pytest.raises(InterlockError):
            rig.link._write(encode_command(*command))
    with pytest.raises(InterlockError):
        rig.link._write(packet)
    assert rig.sim.emissions == ()
    assert emitting(rig.sim) == []
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_jump_list_that_is_not_a_verified_preview_is_refused(name):
    rig = Rig(name)
    rig.link.open()
    sent = rig.sim.write_count
    for job in (rig.mark, with_mark_in_preview(rig.preview), tampered(rig.preview), "list"):
        with pytest.raises(PlanError):
            rig.link.run_jump_list(job)
    assert rig.sim.write_count == sent
    assert rig.link.mode is LinkMode.IDLE


@pytest.mark.parametrize("mode", ["closed", "preview", "engraving", "fault"])
def test_commissioning_helpers_work_only_while_idle(mode):
    rig = Rig()
    drive_to(rig, mode)
    sent = rig.sim.write_count
    for call in (
        lambda: rig.link.red_light(True),
        lambda: rig.link.run_jump_list(rig.preview),
        rig.link.last_mark_time_s,
    ):
        with pytest.raises(ControllerError):
            call()
    assert rig.sim.write_count == sent


def test_no_commissioning_helper_can_emit():
    rig = Rig().ready()
    rig.link.red_light(True)
    rig.link.run_jump_list(rig.preview)
    rig.leave_alone(0.3)
    rig.link.last_mark_time_s()
    rig.link.red_light(False)
    assert rig.sim.emissions == ()
    assert emitting(rig.sim) == []
    assert all(change.value == 0 for change in rig.sim.mo_log)


# ======================================================== random sessions (contract 9)

ACTIONS = (
    "open",
    "close",
    "prepare",
    "prepare bad",
    "forget",
    "preview",
    "press",
    "release",
    "engrave",
    "engrave stale",
    "pump",
    "pump a while",
    "wait",
    "wait long",
    "stop",
    "poll",
    "red on",
    "red off",
    "jump list",
    "gate no",
    "gate yes",
    "write fails",
    "write fails but arrives",
    "read fails",
    "garbled reply",
    "short reply",
    "vanish",
    "mend",
)


def act(rig: Rig, action: str) -> None:
    link_, sim = rig.link, rig.sim
    simple = {
        "open": link_.open,
        "close": link_.close,
        "prepare": lambda: link_.prepare(rig.mark, rig.preview, rig.plan, LIMITS),
        "prepare bad": lambda: link_.prepare(tampered(rig.mark), rig.preview, rig.plan, LIMITS),
        "forget": link_.forget,
        "preview": link_.start_preview,
        "press": rig.press,
        "release": rig.release,
        "engrave": lambda: link_.start_engrave(rig.permit()),
        "engrave stale": lambda: link_.start_engrave(rig.permit(age_s=0.6)),
        "pump": link_.pump,
        "pump a while": lambda: rig.pump(0.06, step=0.003),
        "wait": lambda: rig.clock.sleep(0.004),
        "wait long": lambda: rig.leave_alone(0.2),
        "stop": lambda: link_.stop("random"),
        "poll": link_.poll,
        "red on": lambda: link_.red_light(True),
        "red off": lambda: link_.red_light(False),
        "jump list": lambda: link_.run_jump_list(rig.preview),
    }
    if action in simple:
        simple[action]()
    elif action == "gate no":
        rig.gate.answer = False
    elif action == "gate yes":
        rig.gate.answer = True
    elif action == "write fails":
        sim.faults = SimFaults(fail_write=sim.write_count + 1 + rig.spread)
    elif action == "write fails but arrives":
        sim.faults = SimFaults(
            fail_write=sim.write_count + 1 + rig.spread, fail_write_delivered=True
        )
    elif action == "short reply":
        sim.faults = SimFaults(short_reply_at=sim.read_count + 1 + rig.spread)
    elif action == "read fails":
        sim.faults = SimFaults(fail_read=sim.read_count + 1 + rig.spread)
    elif action == "garbled reply":
        sim.faults = SimFaults(all_ones_reply_at=sim.read_count + 1 + rig.spread)
    elif action == "vanish":
        sim.vanish()
    elif action == "mend":
        sim.faults = SimFaults()


# Pumping and waiting are what a session mostly is, so they are drawn more often; and a
# sequence may start from a link that is already previewing or engraving, or the random
# part would hardly ever get that far.
WEIGHTED_ACTIONS = (*ACTIONS, *["pump"] * 6, *["pump a while"] * 4, *["wait"] * 3)
LEAD_INS = ("closed", "idle", "preview", "engraving", "engraving from preview", "between chunks")


@settings(max_examples=400, deadline=None)
@given(
    name=st.sampled_from(DIALECTS),
    lead_in=st.sampled_from(LEAD_INS),
    actions=st.lists(st.sampled_from(WEIGHTED_ACTIONS), min_size=1, max_size=45),
    spread=st.integers(min_value=0, max_value=6),
)
def test_no_sequence_of_calls_and_faults_makes_the_laser_emit_unasked(
    name, lead_in, actions, spread
):
    rig = Rig(name, plan=SESSION_PLAN, options=QUIET)
    rig.spread = spread
    drive_to(rig, lead_in)
    yes_answers = len(rig.gate.calls)  # the lead-in's own start, if it made one
    quiet_since = None  # the write count when the link was first seen in FAULT

    for action in actions:
        asked = len(rig.gate.calls)
        # Refusals are the link doing its job; any other exception fails the test. So is a
        # stop for a stall, added with the stall guard (interlock D1, the confirmation of
        # 2026-11-16): "wait long" twice is 0.4 s with no transfer while a preview or job
        # runs, and the next pump then stops it and raises Stalled. That stop must leave the
        # link IDLE, not in fault; every check below still holds after it.
        stalled = False
        with suppress(ControllerError, StartRefused, PlanError):
            try:
                act(rig, action)
            except Stalled:
                stalled = True
        if stalled:
            assert rig.link.mode is LinkMode.IDLE
        yes_answers += sum(1 for _ in rig.gate.calls[asked:] if rig.gate.answer is True)
        sim = rig.sim

        # No emission, and no open oscillator, without the gate's yes for this job.
        if sim.emissions or any(change.value for change in sim.mo_log):
            assert yes_answers > 0
        assert all(digest == rig.mark.digest for _, digest, _ in rig.gate.calls)
        # No mark packet more often than there were permits.
        assert max(packet_counts(rig).values()) <= yes_answers
        assert bad_flags(sim) == []
        # Outside ENGRAVING the oscillator is off, and an idle link has left nothing in
        # the board's memory that could mark.
        if rig.link.mode in (LinkMode.IDLE, LinkMode.PREVIEW):
            assert sim.mo_on is False
        if rig.link.mode is LinkMode.IDLE:
            assert sim.memory_can_emit is False
        # Added 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the board's oscillator
        # is exactly the host's, and the host leaves it open only while the link engraves,
        # or with a transport that died while it was open.
        if name == "ezcad":
            window = left_open_by_the_host(sim.records)
            assert sim.mo_on is window
            if window:
                assert rig.link.mode is LinkMode.ENGRAVING or not sim.is_open
                assert rig.link.oscillator_may_be_open  # after review: the link knows
        # After a fault nothing more is written, except by close().
        if rig.link.mode is LinkMode.FAULT:
            if quiet_since is None:
                quiet_since = sim.write_count
            assert sim.write_count == quiet_since
        else:
            quiet_since = None

    # However it ended: leave it alone, and it ends by itself with the oscillator off.
    alive = rig.sim.is_open
    cut = rig.clock.now()
    rig.leave_alone(1.0)
    assert not rig.sim.running
    if rig.sim.emissions:
        assert max(e.end_time for e in rig.sim.emissions) <= cut + SHORT_CHUNKS + 0.005
    if name == "galvoplotter":
        assert rig.sim.mo_on is False  # rulings 1 to 3: whatever happened, and dead link or not
    else:
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the oscillator is off
        # unless the run ended inside a chunk's window of the host's oscillator, left open
        # by a link that is cut off (a dead transport, or a link left engraving with nobody
        # calling it). Then it is on, the accepted trade-off, with nothing marked after
        # that chunk. The board's own record says which, and the oscillator must be exactly
        # that; every on of the run is held to the rule.
        check_the_host_oscillator_after_a_cut(rig, alive=alive, where=(lead_in, actions))
    rig.sim.faults = SimFaults()
    if rig.link.mode is LinkMode.FAULT:
        # Added after review (2026-11-18): the station closes a link that failed, and makes
        # its one attempt where the link says its oscillator-on may be in force and the
        # board is still on USB. Then only a board gone from USB keeps the oscillator on.
        the_stations_attempt(rig, (lead_in, actions))
        assert rig.sim.mo_on is False or rig.sim.vanished
    # And a session whose transport is still alive is closed down safe.
    rig.link.close()
    rig.leave_alone(0.2)
    if alive:
        assert rig.sim.mo_on is False
        assert rig.sim.port_word == 0
        assert rig.sim.memory_can_emit is False
    assert bad_flags(rig.sim) == []
    check_the_host_oscillator_rule(rig)  # added 2026-11-18: the close's own writes too


# ============================================== galvoplotter as the oracle (contract 2)
#
# The galvoplotter library is driven against a connection that only records, and SafeLink
# in the ``galvoplotter`` dialect against the simulator, for the same four things. After
# the status polls are taken out (galvoplotter polls with GetVersion, SafeLink with
# ReadPort) the two must send the same commands, apart from the differences written out
# in each test. They are all on purpose:
#
#   1. On connect SafeLink sends the safe state first, and the harmless list last. The
#      safe state begins with the oscillator-off, before StopExecute (ruling 2).
#   2. SafeLink never sends the single command that opens the oscillator. galvoplotter
#      sends Fiber_SetMo(1) before its upload; ours opens it from inside the list, with
#      listFiberOpenMO(1) straight after listReadyMark (ruling 1). Output bit 0 is set
#      after the upload, as the last thing before ExecuteList; galvoplotter sets it before.
#   3. A mark list ends with the end delay, an in-list oscillator-off and a jump to the
#      centre; a red-light list ends with a jump to the centre (ruling 5).
#   4. The harmless list is a jump to the centre that says the longest length there is,
#      where galvoplotter's abort() sends a list of padding only (ruling 5).
#   5. After a job, and on every stop, SafeLink overwrites the board's memory with the
#      harmless list, as the first thing once the oscillator is off (ruling 4); the mark
#      time is asked before that list is run, and the outputs go off after it.
#   6. A stop begins with the oscillator-off, before StopExecute (ruling 2), and ends
#      with the output port at 0, where galvoplotter leaves the red pointer's bit as it was.


class RecordingConnection:
    """Stands in for galvoplotter's USB connection: records every write, answers idle."""

    def __init__(self) -> None:
        self.writes: list[bytes] = []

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

    def take(self, *, polls: bool) -> list:
        """What was written since the last call, decoded as ``wire()`` decodes it."""
        out = []
        for data in self.writes:
            if len(data) == LIST_BYTES:
                out.append(data)
            else:
                words = struct.unpack("<6H", data)
                if polls or words[0] != op.GetVersion:
                    out.append(words)
        self.writes = []
        return out


ORACLE_PLAN = make_plan(
    (
        PlanPass(
            "fill",
            FILL,
            (
                MarkPath(((1.0, 0.0), (10.0, 0.0), (10.0, 5.0))),
                MarkPath(((-5.0, -5.0), (5.0, -5.0))),
            ),
        ),
    ),
    preview=((1.0, 0.0), (5.0, 0.0), (5.0, 4.0)),
    digest="56" * 32,
)


def galvoplotter_controller(**changes):
    galvo_controller = pytest.importorskip("galvo.controller")
    controller = galvo_controller.GalvoController(
        galvos_per_mm=512,  # the same units per mm as FIELD, so speeds divide exactly
        mark_speed=500.0,
        travel_speed=2000.0,
        power=50.0,
        frequency=40.0,
        delay_laser_on=100.0,
        delay_laser_off=100.0,
        delay_polygon=100.0,
        delay_open_mo=8.0,
        delay_jump_short=8,
        **changes,
    )
    connection = RecordingConnection()
    controller.connection = connection  # never a real USB connection
    return controller, connection


def oracle_rig() -> Rig:
    # One speed count taken as 1 ms, as galvoplotter takes it: then the dialect's speed
    # words are galvoplotter's own.
    # The start-up constants are galvoplotter's own; ours default to this B4's since A12.
    return Rig(
        "galvoplotter",
        plan=ORACLE_PLAN,
        max_chunk_s=1.0,
        options=QUIET,
        speed_tick_ms=1.0,
        pwm_half_period=125,
        pwm_pulse_width=125,
        fly_res=(0, 99, 1000, 25),
    )


def test_oracle_connect_and_init():
    controller, connection = galvoplotter_controller()
    controller.init_laser()
    theirs = connection.take(polls=True)  # init has no polls; its GetVersion is a question

    rig = oracle_rig()
    rig.link.open()

    assert theirs[:3] == as_wire([(op.GetSerialNo,), (op.GetVersion, 0), (op.Reset,)])
    assert wire(rig.sim) == [
        *as_wire(dialect.safe_state(rig.settings)),  # difference 1
        *theirs,
        *as_wire(dialect.harmless_list(rig.settings, FIELD)),  # difference 1
    ]


def test_oracle_red_light_list_and_abort():
    controller, connection = galvoplotter_controller(light_speed=3000.0)
    rig = oracle_rig().ready()
    packet, loop_packet = preview_packets(rig.preview)

    def jumps_in(list_packet: bytes) -> int:
        return sum(1 for opcode, _ in iter_packet(list_packet) if opcode == op.listJumpTo)

    loops = (jumps_in(packet) - 1) // 3

    controller.lighting_configuration()
    words = [dialect.to_galvo(point, FIELD) for point in ORACLE_PLAN.preview]
    controller.light(*words[0])
    for _ in range(loops):
        for word in [*words[1:], words[0]]:
            controller.light(*word)
    # Until 2026-11-19 a jump home followed here (difference 3, made with galvoplotter's own
    # call), so that our list could be run again. Since then the lead-in ends on the
    # outline's first point, as galvoplotter's own red light does: no difference is left.
    controller.initial_configuration()
    theirs = connection.take(polls=False)

    start = len(rig.sim.records)
    rig.link.start_preview()
    rig.link.pump()
    ours = wire(rig.sim, start)

    upload = as_wire([(op.ResetList,), packet, (op.SetEndOfList, 0), (op.ExecuteList,)])
    assert ours == upload
    assert theirs[:4] == upload
    # galvoplotter then leaves lighting like this; SafeLink leaves a preview by its stop.
    left_lighting = as_wire([(op.Fiber_SetMo, 0), (op.WritePort, LIGHT), (op.GetMarkTime, 3)])
    assert theirs[4:] == left_lighting

    # Added 2026-11-19: the loop list is what galvoplotter writes when it lights on from
    # where it is. It remembers the beam on the outline's first point and measures its next
    # jump from there; SafeLink sends the loop list once the lead-in has run to its own end.
    assert controller.get_last_xy() == words[0]
    controller.lighting_configuration()
    for _ in range(jumps_in(loop_packet) // 3):
        for word in [*words[1:], words[0]]:
            controller.light(*word)
    controller.initial_configuration()
    theirs = connection.take(polls=False)
    start = len(rig.sim.records)
    rig.pump_until(lambda: len(wire(rig.sim, start)) >= 4)
    loop_upload = as_wire([(op.ResetList,), loop_packet, (op.SetEndOfList, 0), (op.ExecuteList,)])
    assert wire(rig.sim, start) == loop_upload
    assert theirs == [*loop_upload, *left_lighting]

    controller.abort()
    stop, mo_off, reset, padding, commit, execute, mo_off_again, port = connection.take(polls=False)
    assert port == full((op.WritePort, LIGHT))
    assert padding == build_packets([])[0]
    start = len(rig.sim.records)
    rig.link.stop("abort")
    port_off = full((op.WritePort, 0))
    assert wire(rig.sim, start) == [
        mo_off,  # difference 6: the oscillator-off first
        stop,
        mo_off,
        reset,
        dialect.harmless_packet(rig.settings, FIELD),  # difference 4, where theirs is padding
        commit,
        execute,
        mo_off_again,
        port_off,  # difference 6: 0, where galvoplotter leaves the red pointer on
    ]


def test_oracle_mark_of_a_plan_that_fits_one_chunk():
    controller, connection = galvoplotter_controller()
    controller.marking_configuration()
    for path in ORACLE_PLAN.passes[0].paths:
        words = [dialect.to_galvo(point, FIELD) for point in path.points]
        controller.goto(*words[0])
        for word in words[1:]:
            controller.mark(*word)
    controller.list_delay_time(30)  # difference 3, made with galvoplotter's own list calls
    controller.list_fiber_open_mo(0)
    controller.goto(CENTRE, CENTRE)
    controller.initial_configuration()
    theirs = connection.take(polls=False)
    reset, port_on, mo_on, packet, commit, execute, mo_off, port_off, mark_time = theirs
    assert (reset, port_on, mo_on) == tuple(
        as_wire([(op.ResetList,), (op.WritePort, 1), (op.Fiber_SetMo, 1)])
    )
    assert (mo_off, port_off, mark_time) == tuple(
        as_wire([(op.Fiber_SetMo, 0), (op.WritePort, 0), (op.GetMarkTime, 3)])
    )

    rig = oracle_rig().ready()
    # Difference 2, in the bytes: our list opens the oscillator itself, straight after
    # listReadyMark. That one command apart, the two lists are the same.
    ((ours,),) = [chunk.packets for chunk in rig.mark.chunks]
    theirs_list = [c for c in iter_packet(packet) if c[0] != op.listEndOfList]
    ours_list = [c for c in iter_packet(ours) if c[0] != op.listEndOfList]
    assert ours_list == [theirs_list[0], (op.listFiberOpenMO, (1, 0, 0, 0, 0)), *theirs_list[1:]]
    start = len(rig.sim.records)
    rig.engrave()
    rig.finish()

    assert (
        wire(rig.sim, start)
        == [
            reset,
            ours,
            commit,
            port_on,  # difference 2: after the upload; and galvoplotter's mo_on is never sent
            execute,
            mo_off,
            *as_wire(dialect.harmless_list(rig.settings, FIELD)[:3]),  # difference 5
            mark_time,
            full((op.ExecuteList,)),
            port_off,
        ]
    )
    assert mo_on not in wire(rig.sim)
    assert len(rig.sim.emissions) == 3


# ============================================== a list never seen running (lmc D2)
#
# The review of 2026-11-16, defect D2: a chunk counted as finished on the first status that
# showed not BUSY, even if BUSY had never been seen. A board that did not start a chunk was
# reported as having engraved it. The designer's ruling 2: after every ExecuteList (a mark
# chunk, a preview loop, the harmless list) the board must show BUSY in its reply or in a
# few status reads; otherwise it is a protocol error and a fault, and a list never seen
# running is never counted as engraved, as a preview loop, or as having brought the beam
# home.


class StartsListsWhenItLikes(SimLmc):
    """A board that, while ``refuse(memory)`` is true of the list it is told to run,
    answers ExecuteList with its plain status (no BUSY) and runs nothing; or, with
    ``late_s``, starts the list that long after the command instead."""

    refuse = staticmethod(lambda memory: False)
    late_s: float | None = None

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.ignored = 0
        self._start_at: float | None = None

    def _execute(self, now: float) -> None:
        if not self.refuse(self._memory):
            super()._execute(now)
            return
        self._executed_once = True
        self.ignored += 1
        if self.late_s is not None:
            self._start_at = now + self.late_s

    def _advance(self, target: float) -> None:
        if self._start_at is not None and target >= self._start_at:
            at, self._start_at = self._start_at, None
            super()._advance(at)
            self._start_run(at)
        super()._advance(target)


def holds_marks(memory) -> bool:
    return any(opcode == op.listMarkTo for opcode, _ in memory)


def holds_packet(packet: bytes):
    """A test of the board's memory: whether it holds exactly this packet."""
    commands = tuple(iter_packet(packet))
    return lambda memory: tuple(memory) == commands


@pytest.mark.parametrize("name", DIALECTS)
def test_a_chunk_the_board_does_not_start_is_a_fault_and_not_engraved(name):
    # The reviewer's reproduction (r3_execute_not_started.py): the board ignores ExecuteList
    # whenever its memory holds marks. Until D2 the link reported the job finished, with
    # progress 1.0 and a mark time, and nothing had been marked.
    rig = Rig(name, board=StartsListsWhenItLikes).ready()
    rig.sim.refuse = holds_marks
    rig.release()

    with pytest.raises(ControllerProtocolError, match="was not seen running the list"):
        rig.link.start_engrave(rig.permit())

    assert rig.sim.ignored == 1
    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.emissions == ()
    assert_left_safe(rig)


@pytest.mark.parametrize("name", DIALECTS)
def test_a_later_chunk_the_board_does_not_start_is_a_fault_and_the_job_never_finishes(name):
    rig = Rig(name, board=StartsListsWhenItLikes).ready()
    assert len(rig.mark.chunks) > 2
    second = rig.mark.chunks[1].packets[0]
    rig.sim.refuse = holds_packet(second)
    rig.engrave()
    results = []

    def pump_on() -> None:
        for _ in range(500):
            results.append(rig.link.pump())
            rig.clock.sleep(0.01)

    with pytest.raises(ControllerProtocolError, match="was not seen running the list"):
        pump_on()

    assert rig.sim.ignored == 1
    assert rig.link.mode is LinkMode.FAULT
    assert not any(result.finished for result in results)
    assert all(result.progress < 1 for result in results)
    assert len(rig.sim.emissions) < len(plan_lines(rig.plan))


@pytest.mark.parametrize("name", DIALECTS)
def test_a_preview_loop_the_board_does_not_start_is_a_fault_and_not_counted(name):
    rig = Rig(name, board=StartsListsWhenItLikes).ready()
    # The loop list's packet (since 2026-11-19 every loop after the first is that list).
    _, packet = preview_packets(rig.preview)
    rig.link.start_preview()
    results = rig.pump(0.3)  # several loops run
    loops = results[-1].loops
    assert loops >= 2
    rig.sim.refuse = holds_packet(packet)  # from the next loop on, the board ignores it

    with pytest.raises(ControllerProtocolError, match="was not seen running the list"):
        rig.pump(0.3)

    assert rig.sim.ignored == 1
    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.port_word == 0


def test_a_harmless_list_the_board_does_not_start_at_connect_is_refused():
    rig = Rig(board=StartsListsWhenItLikes)
    rig.sim.refuse = holds_packet(dialect.harmless_packet(rig.settings, FIELD))

    with pytest.raises(ControllerProtocolError, match="was not seen running the list"):
        rig.link.open()

    assert rig.link.mode is LinkMode.CLOSED
    assert rig.sim.is_open is False


@pytest.mark.parametrize("name", DIALECTS)
def test_a_stop_whose_harmless_list_the_board_does_not_start_is_a_fault(name):
    # Never counted as having brought the beam home: the link does not go back to IDLE
    # believing the beam is at the centre.
    rig = Rig(name, board=StartsListsWhenItLikes).ready()
    rig.link.start_preview()
    rig.pump(0.05)
    rig.sim.refuse = holds_packet(dialect.harmless_packet(rig.settings, FIELD))

    with pytest.raises(ControllerProtocolError, match="was not seen running the list"):
        rig.link.stop("tap")

    assert rig.sim.ignored == 1
    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    assert wire(rig.sim)[-2:] == [(op.Fiber_SetMo, *ZEROS), (op.WritePort, *ZEROS)]


@pytest.mark.parametrize("name", DIALECTS)
def test_a_board_that_starts_each_list_two_milliseconds_late_still_engraves(name):
    # The reply to ExecuteList need not show BUSY, if a status read a little later does.
    rig = Rig(name, board=StartsListsWhenItLikes)
    rig.sim.refuse = lambda memory: True
    rig.sim.late_s = 0.002
    rig.ready()
    rig.engrave()
    results = rig.finish()

    assert results[-1].finished
    assert rig.sim.ignored == len(rig.mark.chunks) + 2  # every list, the harmless ones too
    assert sorted(rig.sim.emissions, key=lambda e: e.start_time) == list(rig.sim.emissions)
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)
    assert bad_flags(rig.sim) == []
    assert_left_safe(rig)


# ==================================== the exit sequence and a board slow to stop (lmc D3)
#
# The review of 2026-11-16, defect D3: the exit sequence reset the board's memory, loaded
# the harmless list and ran it straight after StopExecute, while the board could still show
# BUSY, and then took the beam to be home. The designer's ruling 3: the exit sequence waits,
# bounded, until the board is no longer BUSY after StopExecute before it resets and loads
# the harmless list; the beam counts as home only when the harmless list was seen to run
# and end; a board that stays busy is a fault, and the link says so.


class SlowToStop(SimLmc):
    """A board on which StopExecute takes ``delay_s`` to take effect on a running list: its
    reply, and every status until then, still show BUSY. (The reviewer's r6_slow_stop.py.
    Research report 03 confirms "stops at once" for a preview list only; a forum report says
    a vector finishes.)"""

    delay_s = 0.003

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.stop_at: float | None = None
        self.stopped_at: float | None = None

    def _single(self, now, opcode, params) -> None:
        if opcode == op.StopExecute and self._running and self.stop_at is None:
            self.stop_at = now + self.delay_s
            self._replies.append(struct.pack("<4H", 0, *self._data, self._status(now)))
            return
        super()._single(now, opcode, params)

    def _advance(self, target: float) -> None:
        if self.stop_at is not None and target >= self.stop_at:
            at, self.stop_at = self.stop_at, None
            super()._advance(at)
            self._stop(at)
            self.stopped_at = at
        super()._advance(target)


@pytest.mark.parametrize("name", DIALECTS)
def test_the_exit_sequence_waits_for_a_board_slow_to_stop_before_it_loads_the_harmless_list(name):
    rig = Rig(name, board=SlowToStop, options=SimOptions(transfer_s=0.0003)).ready()
    rig.engrave()
    rig.clock.sleep(0.02)  # into the first chunk's marks
    assert rig.sim.running
    start = len(rig.sim.records)

    rig.link.stop("operator")

    assert rig.sim.stopped_at is not None
    resets = [r.time for r in rig.sim.records[start:] if r.opcode == op.ResetList]
    assert resets[0] >= rig.sim.stopped_at  # not one transfer after StopExecute, as before
    assert rig.sim.flags_of(RESET_WHILE_RUNNING) == ()
    assert rig.sim.flags_of(EXECUTE_WHILE_RUNNING) == ()
    assert bad_flags(rig.sim) == []
    assert rig.link.mode is LinkMode.IDLE
    rig.leave_alone(0.5)
    assert rig.sim.position == (CENTRE, CENTRE)  # the harmless list did run, and ended
    assert_left_safe(rig)


@pytest.mark.parametrize("name", DIALECTS)
def test_the_exit_sequence_never_runs_a_list_on_a_board_that_stays_busy(name):
    rig = Rig(name).ready()
    rig.engrave()
    rig.clock.sleep(0.02)
    rig.sim.faults = SimFaults(busy_forever=True)
    start = len(rig.sim.records)

    with pytest.raises(ControllerTimeout, match="stayed busy after it was stopped"):
        rig.link.stop("operator")

    sent = wire(rig.sim, start)
    assert sent[:2] == OFF_THEN_STOP
    assert (op.ExecuteList, *ZEROS) not in sent  # the harmless list was loaded, not run
    assert sent[-2:] == [(op.Fiber_SetMo, *ZEROS), (op.WritePort, *ZEROS)]
    assert rig.link.mode is LinkMode.FAULT
    assert rig.sim.mo_on is False
    assert rig.sim.port_word == 0
    assert rig.sim.memory == harmless_memory(rig.settings)


# ================================== floors and bands on the settings (lmc D4, D5, D7)
#
# The review of 2026-11-16: the open-oscillator wait (D4), the jump speed against the stop
# logic (D5) and the speed tick (D7) were only checked to be numbers. The designer's ruling
# 4: refuse them, with a plain sentence, where the settings enter this package: SafeLink,
# the compiler (through dialect.py) and the verifier.


def made_link(settings_: ControllerSettings) -> SafeLink:
    return SafeLink(SimLmc(SimClock()), settings_, FIELD, cor=None, redeem=Gate())


@pytest.mark.parametrize("open_mo_delay_ms", [0.0, 1.0, 3.99])
@pytest.mark.parametrize("name", DIALECTS)
def test_an_open_oscillator_wait_under_four_milliseconds_is_refused(name, open_mo_delay_ms):
    # D4: the reviewer's r1_short_open_mo.py found light after stop() with waits of 1 ms
    # and less. The floor is the reviewer's, 4 ms.
    low = settings_for(name, open_mo_delay_ms=open_mo_delay_ms)
    mark, _preview = compiled(settings_for(name), PLAN)

    with pytest.raises(ConfigError, match="open-oscillator delay"):
        made_link(low)
    with pytest.raises(PlanError, match="open-oscillator delay"):
        compiler.compile_mark(PLAN, FIELD, low)
    with pytest.raises(PlanError, match="open-oscillator delay"):
        verify.verify_mark(mark, PLAN, FIELD, low, LIMITS)


@pytest.mark.parametrize("name", DIALECTS)
def test_an_open_oscillator_wait_of_four_milliseconds_engraves(name):
    rig = Rig(name, open_mo_delay_ms=4.0).ready()
    rig.engrave()
    assert rig.finish()[-1].finished
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("jump_speed_mm_s", [300.0, 450.0, 600.0, 1000.0])
def test_a_jump_speed_whose_harmless_list_outlasts_half_a_stops_wait_is_refused(jump_speed_mm_s):
    # D5: the reviewer's r7_slow_jump_speed.py, where every stop at 450 mm/s ended in FAULT:
    # the harmless list's jump home says the longest length there is, 0xFFFF, and outlasted
    # the 250 ms a stop waits. The link now refuses any setting whose harmless list would
    # take more than half that wait: here 655 counts give 128 ms at 1000 mm/s.
    with pytest.raises(ConfigError, match="jump speed"):
        made_link(settings_for("ezcad", jump_speed_mm_s=jump_speed_mm_s))


@pytest.mark.parametrize("name", DIALECTS)
def test_a_jump_speed_whose_harmless_list_fits_half_a_stops_wait_stops_cleanly(name):
    rig = Rig(name, jump_speed_mm_s=1100.0)  # 720 counts: 116.6 ms
    rig.ready()
    rig.engrave()
    rig.clock.sleep(0.02)

    rig.link.stop("operator")

    assert rig.link.mode is LinkMode.IDLE
    assert_left_safe(rig)


@pytest.mark.parametrize("tick_ms", [0.5, 0.99, 1.51, 2.0])
@pytest.mark.parametrize("name", DIALECTS)
def test_a_speed_tick_outside_one_to_one_and_a_half_milliseconds_is_refused(name, tick_ms):
    # D7: every timing guarantee scales with how wrong the tick is, and nobody has
    # measured it. 1.0 is what galvoplotter assumes, 1.28 what EZCAD2's numbers imply.
    off = settings_for(name, speed_tick_ms=tick_ms)
    mark, preview = compiled(settings_for(name), PLAN)

    with pytest.raises(ConfigError, match="speed tick"):
        made_link(off)
    with pytest.raises(ConfigError, match="speed tick"):
        compiler.compile_mark(PLAN, FIELD, off)
    with pytest.raises(ConfigError, match="speed tick"):
        compiler.compile_preview(PLAN, FIELD, off)
    with pytest.raises(PlanError, match="speed tick"):
        verify.verify_mark(mark, PLAN, FIELD, off, LIMITS)
    with pytest.raises(PlanError, match="speed tick"):
        verify.verify_preview(preview, FIELD, off)


@pytest.mark.parametrize("tick_ms", [1.0, 1.28, 1.5])
@pytest.mark.parametrize("name", DIALECTS)
def test_a_speed_tick_inside_the_band_engraves(name, tick_ms):
    rig = Rig(name, speed_tick_ms=tick_ms, options=SimOptions(speed_tick_ms=tick_ms)).ready()
    rig.engrave()
    assert rig.finish()[-1].finished
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)


# ====================================== the pedal check at the start (interlock D4)
#
# The interlock review of 2026-11-16, defect D4: SafeLink's own pedal check compared all
# 16 input bits with the idle word, where the pedal monitor compares only the bits of its
# check_mask (0xFFF0 by default: the low four are the laser source's status lines). A
# status line that moved made every hold run its full warning and then be refused with
# "The pedal does not read as pressed." The designer's ruling 6: SafeLink takes the same
# mask, as a parameter beside the pedal settings, and refuses with a sentence of its own,
# naming the bit, when a bit other than the pedal's has moved from its resting value.

MONITOR_MASK = 0xFFF0
"""The pedal monitor's default check_mask (interlock.md, PedalConfig)."""


@pytest.mark.parametrize("name", DIALECTS)
def test_a_status_line_outside_the_pedal_mask_does_not_refuse_the_start(name):
    # The reviewer's r4_refused_start_dead_job.py: input bit 0 moves from its resting value
    # (0xFFFA has it at 0) during the hold, with the foot on the pedal throughout.
    rig = Rig(name, link_options={"pedal_check_mask": MONITOR_MASK}).ready()
    rig.sim.set_input(0, 1)
    rig.engrave()
    assert rig.finish()[-1].finished
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)


@pytest.mark.parametrize(
    ("mask", "bits", "sentence"),
    [
        (MONITOR_MASK, [5], "Input bit 5 is not at its resting value"),
        (0xFFFF, [0], "Input bit 0 is not at its resting value"),
        (MONITOR_MASK, [4, 9], "Input bits 4 and 9 are not at their resting values"),
    ],
)
def test_a_moved_input_inside_the_mask_refuses_the_start_and_names_the_bit(mask, bits, sentence):
    rig = Rig(link_options={"pedal_check_mask": mask}).ready()
    for bit in bits:
        rig.sim.set_input(bit, 1 - ((IDLE_INPUTS >> bit) & 1))
    rig.release()
    start = len(rig.sim.records)

    with pytest.raises(StartRefused, match=sentence) as refused:
        rig.link.start_engrave(rig.permit())

    assert "pedal" not in str(refused.value)
    assert rig.gate.calls == []  # refused before the permit was redeemed
    assert emitting(rig.sim, start) == []
    assert rig.link.mode is LinkMode.IDLE


def test_a_pedal_that_is_down_is_still_refused_as_pressed():
    # Flipped for the owner's decision of 2026-11-16: it was a pedal that is up, refused as
    # not pressed. With the monitor's mask the pedal's own bit is still checked.
    rig = Rig(link_options={"pedal_check_mask": MONITOR_MASK}).ready()
    rig.press()
    with pytest.raises(StartRefused, match=PEDAL_STILL_PRESSED):
        rig.link.start_engrave(rig.permit())


@pytest.mark.parametrize("mask", [-1, 0x10000, True, 1.0, None])
def test_a_pedal_mask_that_is_not_a_word_is_refused(mask):
    with pytest.raises(ConfigError, match="mask"):
        Rig(link_options={"pedal_check_mask": mask})


# =================================== every input reading kept for the pedal (interlock D5)
#
# The interlock review of 2026-11-16, defect D5: the laser loop fed the pedal monitor one
# reading per turn and threw away the input words SafeLink read inside pump(), stop(),
# start_preview() and start_engrave(). From about 3 ms per USB transfer that left gaps over
# the monitor's 40 ms debounce. The designer's ruling 7: SafeLink keeps every input sample
# its own status or port reads produced, in order, in a small bounded buffer, and
# drain_samples() returns and clears them.


def readport_times(sim: SimLmc, start: int = 0) -> list[float]:
    return [record.time for record in sim.records[start:] if record.opcode == op.ReadPort]


@pytest.mark.parametrize("name", DIALECTS)
def test_every_input_reading_of_a_session_is_kept_in_order_for_the_pedal(name):
    rig = Rig(name).ready()
    drained = list(rig.link.drain_samples())
    assert drained  # open() waited for the harmless list with status reads
    assert rig.link.drain_samples() == ()  # returned and cleared

    rig.link.start_preview()
    for turn in range(30):
        if turn == 10:
            rig.press()  # the hold
        rig.link.poll()
        rig.link.pump()
        drained += rig.link.drain_samples()
        rig.clock.sleep(0.01)
    # Changed for the owner's decision of 2026-11-16: the foot lifts, then the start.
    rig.release()
    before_start = len(rig.sim.records)
    rig.link.start_engrave(rig.permit())
    started_reads = readport_times(rig.sim, before_start)
    while not rig.link.pump().finished:
        drained += rig.link.drain_samples()
        rig.clock.sleep(0.01)
    rig.link.stop("done")
    drained += rig.link.drain_samples()

    assert len(drained) == len(readport_times(rig.sim))  # one for every ReadPort, no more
    assert all(isinstance(sample, PortSample) for sample in drained)
    assert [s.at for s in drained] == sorted(s.at for s in drained)
    pressed = [s for s in drained if not (s.inputs >> PEDAL) & 1]
    assert pressed  # the readings of the hold are among them
    assert started_reads  # and the start's own, which read the pedal released
    released = [s for s in drained if s.at == started_reads[0]]
    assert released
    assert all((s.inputs >> PEDAL) & 1 for s in released)
    assert {s.inputs for s in drained} == {IDLE_INPUTS, IDLE_INPUTS & ~(1 << PEDAL)}


def test_with_slow_transfers_the_kept_readings_leave_no_gap_a_foot_could_hide_in():
    # The reviewer's r3_slow_usb.py: with 3 ms per transfer, a loop that reads the port once
    # a turn and calls pump() saw gaps of 43 ms in a preview, over the monitor's 40 ms
    # debounce. With every reading the link made, the gaps are those of a few transfers.
    rig = Rig(options=SimOptions(transfer_s=0.003)).ready()
    rig.link.drain_samples()
    rig.link.start_preview()
    polled, drained = [], []
    for _ in range(100):
        polled.append(rig.link.poll().at)
        rig.link.pump()
        drained += [sample.at for sample in rig.link.drain_samples()]
        rig.clock.sleep(0.01)

    # The loop's own readings alone leave gaps over the monitor's 40 ms debounce. Every
    # reading the link made leaves gaps of a few transfers plus the loop's own 10 ms sleep:
    # at most the 21 ms of re-uploading the preview list, the sleep and one poll, 37 ms.
    assert max(b - a for a, b in pairwise(polled)) > 0.040
    assert max(b - a for a, b in pairwise(drained)) <= 0.037 + 1e-9


def test_the_kept_readings_are_bounded_and_the_newest_are_kept():
    rig = Rig().ready()
    for _ in range(link.SAMPLE_BUFFER + 50):
        rig.link.poll()
        rig.clock.sleep(0.001)
    kept = rig.link.drain_samples()
    assert len(kept) == link.SAMPLE_BUFFER
    assert kept[-1].at == rig.clock.now() - 0.001
    assert [s.at for s in kept] == readport_times(rig.sim)[-link.SAMPLE_BUFFER :]


# ============================================================================ imports


def test_link_imports_only_what_the_contract_allows():
    allowed_prefixes = (
        "laserstation.errors",
        "laserstation.model",
        "laserstation.lmc.opcodes",
        "laserstation.lmc.packets",
        "laserstation.lmc.dialect",
        "laserstation.lmc.verify",
        "laserstation.lmc.corfile",
        "laserstation.lmc.transport",
    )
    standard = {"__future__", "collections", "contextlib", "dataclasses", "enum", "hashlib",
                "logging", "math", "threading", "time", "types", "typing"}  # fmt: skip
    tree = ast.parse(Path(link.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
            if node.module == "laserstation.lmc":
                names = [f"laserstation.lmc.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            assert top in standard or name.startswith(allowed_prefixes), name


def test_link_is_the_only_module_of_the_package_that_writes_to_a_transport():
    package = Path(link.__file__).parent
    writers = [
        path.name
        for path in sorted(package.glob("*.py"))
        if "transport.write(" in path.read_text(encoding="utf-8")
    ]
    assert writers == ["link.py"]
    assert Path(link.__file__).read_text(encoding="utf-8").count("transport.write(") == 1


# ====================================== the red box stays on the outline (2026-11-19)
#
# owner requirement of 2026-11-19, after the first real marks: the red box must not
# "reset back to the center" every second, which EZCAD2's never did (the A12 recording:
# one jump from the centre to the first corner, then round the box until the stop). The
# preview is now two lists: a lead-in from the centre, and a loop list that begins and
# ends on the outline's first point. What these tests hold:
#
# * while a preview runs the beam never goes back to the centre, and every list after the
#   first is the loop list;
# * the loop list only ever follows a preview list that ran to its own end, and the board
#   never hears a false length (``DISTANCE_WORD`` is among ``BAD_FLAGS``);
# * whatever cuts a preview short, the next list is the harmless list, which brings the
#   beam home, and a new preview begins with its lead-in;
# * a mark job begins from the centre, as before, from a preview and from idle;
# * if the host stops, the dot stops within one list.

HOME_WORDS = (CENTRE, CENTRE)
CORNERS = tuple(dialect.to_galvo(point, FIELD) for point in SQUARE)
FIRST_CORNER = CORNERS[0]


def list_packets(sim: SimLmc, start: int = 0) -> list[bytes]:
    """Every list packet the board received, in order."""
    return [step for step in wire(sim, start) if isinstance(step, bytes)]


def jump_targets(packet: bytes) -> list[tuple[int, int]]:
    return [
        (params[0], params[1]) for opcode, params in iter_packet(packet) if opcode == op.listJumpTo
    ]


def previewing(name: str = "ezcad", **changes) -> Rig:
    rig = Rig(name, **changes).ready()
    rig.link.start_preview()
    return rig


def mid_list(rig: Rig) -> None:
    """Pump until a preview list is running with the beam away from the first corner."""
    rig.pump_until(lambda: rig.sim.running and rig.sim.position in CORNERS[1:])


def list_just_ended(rig: Rig) -> None:
    """Let a preview list run to its own end, without the link having seen it end."""
    rig.pump_until(lambda: rig.sim.running)
    while rig.sim.running:
        rig.clock.sleep(0.0005)
    assert rig.sim.position == FIRST_CORNER


def assert_begins_again_from_home(rig: Rig, start: int) -> None:
    """After a preview was cut short at record ``start``: the next list the board got is
    the harmless list, the beam is at the centre, and a new preview begins with the
    lead-in, with every length true."""
    harmless = dialect.harmless_packet(rig.settings, FIELD)
    lead_in, loop = preview_packets(rig.preview)
    rig.leave_alone(0.2)
    assert list_packets(rig.sim, start)[:1] == [harmless]
    assert rig.sim.position == HOME_WORDS
    assert rig.link.mode is LinkMode.IDLE
    again = len(rig.sim.records)
    rig.link.start_preview()
    results = rig.pump(0.35)
    assert results[-1].loops >= 2
    sent = list_packets(rig.sim, again)
    assert sent[0] is not loop
    assert sent[0] == lead_in
    assert set(sent[1:]) == {loop}
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_the_preview_lists_never_jump_to_the_centre(name):
    rig = Rig(name).ready()
    lead_in, loop = preview_packets(rig.preview)

    assert jump_targets(lead_in)[0] == FIRST_CORNER
    assert jump_targets(lead_in)[-1] == jump_targets(loop)[-1] == FIRST_CORNER
    assert HOME_WORDS not in jump_targets(lead_in)
    assert HOME_WORDS not in jump_targets(loop)
    assert set(jump_targets(lead_in)) == set(jump_targets(loop)) == set(CORNERS)


@pytest.mark.parametrize("name", DIALECTS)
def test_the_red_dot_never_visits_the_centre_between_preview_lists(name):
    """The requirement itself. Until 2026-11-19 every list ended with a jump home, so the
    board's beam stood at the centre once a second, between two lists; now it rests on the
    outline's first corner there, and no harmless list runs while the preview does."""
    rig = previewing(name)
    start = len(rig.sim.records)
    lead_in, loop = preview_packets(rig.preview)
    harmless = dialect.harmless_packet(rig.settings, FIELD)
    rig.pump_until(lambda: rig.sim.position != HOME_WORDS)  # the dot has left the centre

    seen, at_rest, lists_ended = set(), set(), 0
    was_running = True
    for _ in range(3000):  # 0.6 s in steps of 0.2 ms: about six lists
        rig.link.pump()
        rig.clock.sleep(0.0002)
        seen.add(rig.sim.position)
        if not rig.sim.running:
            at_rest.add(rig.sim.position)
            lists_ended += was_running
        was_running = rig.sim.running

    assert lists_ended >= 5
    assert HOME_WORDS not in seen
    assert seen == set(CORNERS)
    assert at_rest == {FIRST_CORNER}  # between two lists the dot waits on the outline
    sent = list_packets(rig.sim, start)
    assert sent[0] == lead_in
    assert set(sent[1:]) == {loop}
    assert harmless not in sent
    assert all(HOME_WORDS not in jump_targets(packet) for packet in sent)
    assert not any(command[0] == op.StopExecute for command in commands_of(rig.sim, start))
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_host_that_stops_leaves_the_red_dot_still_within_one_list(name):
    """The S9-like property of the red box, kept: every preview list is a whole list that
    ends by itself, so if the Pi stops talking the dot stops within about one list."""
    rig = previewing(name)
    report = verify.verify_preview(rig.preview, FIELD, rig.settings, rig.plan)
    one_list = report.longest_chunk_seconds
    assert one_list <= PREVIEW_SECONDS * 1.05
    mid_list(rig)
    sent = len(rig.sim.records)

    rig.clock.sleep(one_list + 0.005)  # the host has gone quiet

    assert not rig.sim.running
    assert rig.sim.position == FIRST_CORNER
    rig.leave_alone(0.5)
    assert not rig.sim.running
    assert len(rig.sim.records) == sent
    assert rig.sim.emissions == ()
    assert not rig.sim.mo_on
    assert rig.sim.memory_can_emit is False
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("moment", [mid_list, list_just_ended], ids=["mid list", "list ended"])
def test_after_a_stop_the_next_list_brings_the_beam_home(name, moment):
    rig = previewing(name)
    moment(rig)
    start = len(rig.sim.records)

    rig.link.stop("the pedal was tapped")

    assert wire(rig.sim, start) == expected_exit(rig.settings)
    assert_begins_again_from_home(rig, start)


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("moment", [mid_list, list_just_ended], ids=["mid list", "list ended"])
def test_after_a_stall_the_next_list_brings_the_beam_home(name, moment):
    rig = previewing(name)
    moment(rig)
    start = len(rig.sim.records)
    lead_in, loop = preview_packets(rig.preview)

    rig.clock.sleep(0.3)  # the station stalls: longer than the stall limit
    with pytest.raises(Stalled):
        rig.pump(0.05)

    # No loop list was begun after the stall: the stop came first.
    assert loop not in list_packets(rig.sim, start)
    assert lead_in not in list_packets(rig.sim, start)
    assert_begins_again_from_home(rig, start)


@pytest.mark.parametrize("name", DIALECTS)
def test_after_the_preview_watchdog_the_beam_is_brought_home_and_the_link_faults(name):
    # A list that never ends: the watchdog stops it. The exit sequence's harmless list is
    # loaded; the link is in FAULT and sends no loop list.
    rig = previewing(name)
    rig.pump_until(lambda: rig.sim.running)
    rig.sim.faults = SimFaults(busy_forever=True)
    start = len(rig.sim.records)
    began = rig.clock.now()
    _, loop = preview_packets(rig.preview)

    with pytest.raises(ControllerTimeout, match="stayed busy long after"):
        rig.pump(5.0)

    # The watchdog is for one list (1.5 times the longer list, plus a second), not for the
    # two lists' times together.
    assert 1.0 < rig.clock.now() - began < 1.0 + 1.5 * PREVIEW_SECONDS * 1.05 + 0.3
    assert rig.link.mode is LinkMode.FAULT
    assert loop not in list_packets(rig.sim, start)
    assert wire(rig.sim, start)[:2] == OFF_THEN_STOP


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("moment", [mid_list, list_just_ended], ids=["mid list", "list ended"])
def test_after_a_fault_and_a_new_connection_the_preview_begins_from_home(name, moment):
    rig = previewing(name)
    moment(rig)
    start = len(rig.sim.records)
    harmless = dialect.harmless_packet(rig.settings, FIELD)
    lead_in, loop = preview_packets(rig.preview)
    rig.sim.faults = SimFaults(all_ones_reply_at=rig.sim.read_count + 1)

    with pytest.raises(ControllerError):
        rig.pump(0.05)

    assert rig.link.mode is LinkMode.FAULT
    assert list_packets(rig.sim, start) == [harmless]  # the exit sequence, and no loop list
    rig.sim.faults = SimFaults()
    rig.link.close()
    rig.ready()
    again = len(rig.sim.records)
    rig.link.start_preview()
    rig.pump(0.25)
    sent = list_packets(rig.sim, again)
    assert sent[0] == lead_in
    assert set(sent[1:]) == {loop}
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("moment", [mid_list, list_just_ended], ids=["mid list", "list ended"])
def test_engraving_after_a_preview_still_begins_from_the_centre(name, moment):
    """The hand-over EZCAD2 makes too (A12, 22:55:29): park at the centre, then the mark
    list from the centre. The red dot now rests on the outline, not at the centre, so the
    harmless list between the preview and the first chunk is what makes the first chunk's
    jump from the centre true. It runs whether the preview list was cut short or had just
    ended by itself."""
    rig = previewing(name)
    moment(rig)
    start = len(rig.sim.records)
    harmless = dialect.harmless_packet(rig.settings, FIELD)

    rig.engrave()

    sent = wire(rig.sim, start)
    assert sent[: 1 + len(dialect.harmless_list(rig.settings, FIELD))] == as_wire(
        [(op.StopExecute,)], dialect.harmless_list(rig.settings, FIELD)
    )
    first_chunk = rig.mark.chunks[0].packets[0]
    packets_sent = list_packets(rig.sim, start)
    assert packets_sent[:2] == [harmless, first_chunk]
    # The board itself: its beam was at the centre when the first chunk began (it finds
    # the chunk's first length word true), and the job marks the plan.
    rig.finish()
    assert wire(rig.sim, start) == expected_engrave(rig.settings, rig.mark, from_preview=True)
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_engraving_from_idle_after_a_stopped_preview_begins_from_the_centre(name):
    rig = previewing(name)
    mid_list(rig)
    rig.link.stop("the pedal was tapped")
    rig.leave_alone(0.2)
    assert rig.sim.position == HOME_WORDS  # the stop's harmless list brought it home
    start = len(rig.sim.records)

    rig.engrave()
    rig.finish()

    assert wire(rig.sim, start) == expected_engrave(rig.settings, rig.mark, from_preview=False)
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_engraving_from_idle_after_a_trace_list_that_ended_on_the_outline_goes_home_first(name):
    """From IDLE the start sends no StopExecute, and it used to leave the harmless list out
    whenever the last list had run to its own end, because every list then ended at the
    centre. A commissioning trace's list ends on the outline: the link's record says so,
    and the harmless list runs before the first chunk."""
    rig = Rig(name).ready()
    rig.link.run_jump_list(rig.preview)
    rig.leave_alone(0.3)
    assert not rig.sim.running
    assert rig.sim.position == FIRST_CORNER
    assert rig.link.poll().busy is False  # the link has seen the list end: no StopExecute
    start = len(rig.sim.records)

    rig.engrave()
    rig.finish()

    harmless_first = as_wire(dialect.harmless_list(rig.settings, FIELD))
    assert wire(rig.sim, start)[: len(harmless_first)] == harmless_first
    assert wire(rig.sim, start)[len(harmless_first) :] == expected_engrave(
        rig.settings, rig.mark, from_preview=False
    )
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_start_preview_after_a_trace_list_that_ended_on_the_outline_goes_home_first(name):
    rig = Rig(name).ready()
    rig.link.run_jump_list(rig.preview)
    rig.leave_alone(0.3)
    assert rig.sim.position == FIRST_CORNER
    start = len(rig.sim.records)
    lead_in, _ = preview_packets(rig.preview)

    rig.link.start_preview()
    rig.pump(0.25)

    assert list_packets(rig.sim, start)[:2] == [
        dialect.harmless_packet(rig.settings, FIELD),
        lead_in,
    ]
    assert bad_flags(rig.sim) == []


# ------------------------------------------- the allow-list: which preview packet is due


@pytest.mark.parametrize("name", DIALECTS)
def test_loop_packet_is_refused_until_the_lead_in_has_run_to_its_own_end(name):
    rig = previewing(name)
    lead_in, loop = preview_packets(rig.preview)
    before = len(rig.sim.records)

    # Right after start_preview the beam is at the centre: only the lead-in is due.
    with pytest.raises(InterlockError):
        rig.link._write(loop)
    assert len(rig.sim.records) == before
    rig.link._write(lead_in)
    for packet in (lead_in, loop):
        with pytest.raises(InterlockError):
            rig.link._write(packet)  # one packet for each reset
    rig.link._command(op.SetEndOfList, 0)
    rig.link._command(op.ExecuteList)
    assert rig.sim.running
    # While the lead-in runs nothing is due; a reset would be answered BUSY, a fault, so
    # none is sent here.
    for packet in (lead_in, loop):
        with pytest.raises(InterlockError):
            rig.link._write(packet)


@pytest.mark.parametrize("name", DIALECTS)
def test_loop_packet_goes_after_a_list_that_ran_to_its_own_end_and_the_lead_in_never_again(name):
    rig = previewing(name)
    lead_in, loop = preview_packets(rig.preview)
    rig.pump_until(lambda: rig.sim.running)
    while rig.sim.running:
        rig.clock.sleep(0.0005)
    assert rig.link.poll().busy is False  # the link has seen it end

    for _ in range(3):  # the loop list after the lead-in, and after itself
        rig.link._command(op.ResetList)
        with pytest.raises(InterlockError):
            rig.link._write(lead_in)  # its jump from the centre would be false from here
        rig.link._write(loop)
        rig.link._command(op.SetEndOfList, 0)
        rig.link._command(op.ExecuteList)
        while rig.sim.running:
            rig.clock.sleep(0.0005)
        assert rig.link.poll().busy is False
        assert rig.sim.position == FIRST_CORNER
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("cut", ["StopExecute", "a status that shows a list running"])
def test_loop_packet_after_a_list_that_was_cut_short_is_refused(name, cut):
    """The attack the task names: a loop list may only follow a preview list that ran to
    its own end. After a StopExecute nobody knows where the beam is, so neither preview
    packet is due, whatever ``pump()`` or anyone else asks for; the same while the last
    status still shows a list running."""
    rig = previewing(name)
    lead_in, loop = preview_packets(rig.preview)
    mid_list(rig)
    if cut == "StopExecute":
        rig.link._command(op.StopExecute)
        assert not rig.sim.running
        assert rig.sim.position != FIRST_CORNER
        rig.link._command(op.ResetList)
    else:
        # The link's last status says BUSY and no reset has gone out.
        assert rig.link._busy()
    before = len(rig.sim.records)

    for packet in (loop, lead_in):
        with pytest.raises(InterlockError):
            rig.link._write(packet)
    assert len(rig.sim.records) == before

    if cut == "StopExecute":
        # The same through the link's own pump: it finds the board not busy and asks for
        # the loop list, and the allow-list refuses it: a fault, and no loop list.
        with pytest.raises(InterlockError):
            rig.link.pump()
        assert rig.link.mode is LinkMode.FAULT
        assert loop not in list_packets(rig.sim, before)


@pytest.mark.parametrize("name", DIALECTS)
def test_loop_packet_is_refused_when_the_board_never_showed_the_lead_in_running(name):
    # lmc D2 for the new rule: a list never seen running leaves no record of where the
    # beam rests, so nothing may follow it but the harmless list.
    rig = Rig(name, board=StartsListsWhenItLikes).ready()
    lead_in, loop = preview_packets(rig.preview)
    rig.sim.refuse = holds_packet(lead_in)
    rig.link.start_preview()
    start = len(rig.sim.records)

    with pytest.raises(ControllerProtocolError, match="was not seen running the list"):
        rig.pump(0.3)

    assert rig.link.mode is LinkMode.FAULT
    assert loop not in list_packets(rig.sim, start)


def test_twin_of_the_loop_packet_and_the_loop_of_another_job_are_refused():
    rig = previewing()
    _, loop = preview_packets(rig.preview)
    other = compiler.compile_preview(
        make_plan(PLAN.passes, preview=((-5.0, -5.0), (4.0, -5.0), (4.0, 4.0)), digest="ef" * 32),
        FIELD,
        rig.settings,
        seconds=PREVIEW_SECONDS,
    )
    _, other_loop = preview_packets(other)  # it begins on the same corner
    rig.pump_until(lambda: rig.sim.running)
    while rig.sim.running:
        rig.clock.sleep(0.0005)
    assert rig.link.poll().busy is False
    rig.link._command(op.ResetList)

    for packet in (bytes(bytearray(loop)), other_loop):
        with pytest.raises(InterlockError):
            rig.link._write(packet)
    rig.link._write(loop)


def test_prepare_keeps_where_the_verifier_checked_each_preview_list_from():
    rig = Rig().ready()
    prepared = rig.link._prepared
    report = verify.verify_preview(rig.preview, FIELD, rig.settings, rig.plan)

    assert prepared.preview_starts == (HOME_WORDS, FIRST_CORNER) == report.list_starts
    assert prepared.preview_ends == (FIRST_CORNER, FIRST_CORNER) == report.list_ends
    # The watchdog is for one list: the longer of the two, not their sum.
    assert prepared.preview_watchdog_s == pytest.approx(
        link.CHUNK_WATCHDOG_FACTOR * report.longest_chunk_seconds + link.CHUNK_WATCHDOG_EXTRA_S
    )
    assert report.longest_chunk_seconds < report.est_seconds


@pytest.mark.parametrize("name", DIALECTS)
def test_prepare_refuses_a_preview_that_is_not_the_lead_in_and_the_loop_list(name):
    rig = Rig(name)
    rig.link.open()
    lead_in, loop = rig.preview.chunks

    def job_of(*chunks):
        return replace(
            rig.preview,
            chunks=tuple(chunks),
            digest=compiler.job_digest("preview", name, chunks),
        )

    for chunks in ((lead_in,), (loop,), (loop, lead_in), (lead_in, lead_in), (loop, loop)):
        with pytest.raises(PlanError):
            rig.link.prepare(rig.mark, job_of(*chunks), rig.plan, LIMITS)
        with pytest.raises(ControllerError):
            rig.link.start_preview()  # nothing was remembered
    rig.link.prepare(rig.mark, job_of(lead_in, loop), rig.plan, LIMITS)


# ------------------------------------------------- run_jump_list: the link picks the list


def run_to_its_end(rig: Rig) -> None:
    assert rig.sim.running
    while rig.sim.running:
        rig.clock.sleep(0.0005)


@pytest.mark.parametrize("name", DIALECTS)
def test_trace_run_again_each_time_it_has_ended_stays_on_the_outline(name):
    """What ``doctor square`` and ``doctor arrow`` do: call ``run_jump_list`` again each
    time the list has ended. The link runs the lead-in first and then the loop list, and
    the dot never goes back to the centre."""
    rig = Rig(name).ready()
    start = len(rig.sim.records)
    lead_in, loop = preview_packets(rig.preview)
    upload = [(op.SetEndOfList, 0), (op.ExecuteList,)]

    for _ in range(4):
        rig.link.run_jump_list(rig.preview)
        run_to_its_end(rig)
        assert rig.sim.position == FIRST_CORNER
        assert rig.link.poll().busy is False

    # After open() the beam is at home: no harmless list before the lead-in, and none later.
    assert wire(rig.sim, start) == as_wire(
        [(op.ResetList,), lead_in, *upload], [(op.ResetList,), loop, *upload] * 3
    )
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_trace_called_while_its_list_still_runs_starts_again_from_home(name):
    rig = Rig(name).ready()
    lead_in, _ = preview_packets(rig.preview)
    harmless = dialect.harmless_packet(rig.settings, FIELD)
    rig.link.run_jump_list(rig.preview)
    run_to_its_end(rig)
    rig.link.run_jump_list(rig.preview)  # the loop list
    rig.clock.sleep(0.02)
    assert rig.sim.running
    start = len(rig.sim.records)

    rig.link.run_jump_list(rig.preview)  # too early: the loop list is cut short

    assert wire(rig.sim, start)[0] == full((op.StopExecute,))
    assert list_packets(rig.sim, start) == [harmless, lead_in]
    run_to_its_end(rig)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_trace_after_a_stop_starts_again_from_home(name):
    rig = Rig(name).ready()
    lead_in, _ = preview_packets(rig.preview)
    harmless = dialect.harmless_packet(rig.settings, FIELD)
    rig.link.run_jump_list(rig.preview)
    rig.clock.sleep(0.02)
    rig.link.stop("doctor")  # from IDLE: the safe state, whose StopExecute stops the list
    rig.leave_alone(0.2)
    assert not rig.sim.running
    assert rig.sim.position != HOME_WORDS
    start = len(rig.sim.records)

    rig.link.run_jump_list(rig.preview)

    # Nobody knows where the stopped beam is: the harmless list first, then the lead-in.
    assert list_packets(rig.sim, start) == [harmless, lead_in]
    run_to_its_end(rig)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_another_jump_list_after_a_trace_list_goes_home_first(name):
    """A list that begins at the centre, after a trace list that ended on the outline: the
    harmless list runs first. So does the lead-in of a trace whose loop list begins
    elsewhere; only a loop list that begins where the beam rests follows without it."""
    rig = Rig(name).ready()
    harmless = dialect.harmless_packet(rig.settings, FIELD)
    # The one list of before 2026-11-19: from the centre round the square and home.
    speed = dialect.speed_word(rig.settings.preview_speed_mm_s, FIELD, rig.settings)
    commands = [(op.listReadyMark,), (op.listJumpSpeed, speed), (op.listJumpDelay, 0)]
    position = HOME_WORDS
    for target in (*CORNERS, CORNERS[0], HOME_WORDS):
        commands.append(dialect.jump(target, position))
        position = target
    chunk = compiler.Chunk(build_packets(commands), 0.0, 0)
    centre_to_centre = replace(
        rig.preview,
        chunks=(chunk,),
        digest=compiler.job_digest("preview", name, (chunk,)),
    )
    elsewhere = compiler.compile_preview(
        make_plan(PLAN.passes, preview=((2.0, 2.0), (6.0, 2.0), (6.0, 6.0))),
        FIELD,
        rig.settings,
        seconds=PREVIEW_SECONDS,
    )

    rig.link.run_jump_list(rig.preview)
    run_to_its_end(rig)
    start = len(rig.sim.records)
    rig.link.run_jump_list(centre_to_centre)
    assert list_packets(rig.sim, start) == [harmless, chunk.packets[0]]
    run_to_its_end(rig)
    assert rig.sim.position == HOME_WORDS

    rig.link.run_jump_list(rig.preview)  # at home again: the lead-in at once
    run_to_its_end(rig)
    start = len(rig.sim.records)
    rig.link.run_jump_list(elsewhere)
    assert list_packets(rig.sim, start) == [harmless, preview_packets(elsewhere)[0]]
    run_to_its_end(rig)
    start = len(rig.sim.records)
    rig.link.run_jump_list(elsewhere)
    assert list_packets(rig.sim, start) == [preview_packets(elsewhere)[1]]
    run_to_its_end(rig)
    assert bad_flags(rig.sim) == []


@pytest.mark.parametrize("name", DIALECTS)
def test_loop_packet_is_refused_while_the_board_still_shows_a_list_running(name):
    # The record says where the running list will end, not where the beam is now. A reset
    # that the board answers with BUSY is a fault of its own (a list nobody stopped); even
    # so, with the memory emptied, the loop packet does not go while a list shows running.
    rig = previewing(name)
    _, loop = preview_packets(rig.preview)
    mid_list(rig)
    with pytest.raises(ControllerProtocolError, match="did not start"):
        rig.link._command(op.ResetList)
    assert rig.link._busy()
    before = len(rig.sim.records)

    with pytest.raises(InterlockError):
        rig.link._write(loop)
    assert len(rig.sim.records) == before


@pytest.mark.parametrize("name", DIALECTS)
def test_list_the_board_was_never_seen_running_leaves_no_record_of_the_beam(name):
    # lmc D2: the record of where the beam rests is made when the board is seen running
    # the list, not when ExecuteList is sent. A lead-in the board ignored brought the beam
    # nowhere, so the loop list is not due after it.
    rig = Rig(name, board=StartsListsWhenItLikes).ready()
    lead_in, loop = preview_packets(rig.preview)
    rig.link.start_preview()
    rig.sim.refuse = holds_packet(lead_in)
    rig.link._write(lead_in)
    rig.link._command(op.SetEndOfList, 0)
    with pytest.raises(ControllerProtocolError, match="was not seen running the list"):
        rig.link._command(op.ExecuteList)
    assert rig.sim.position == HOME_WORDS
    rig.link._command(op.ResetList)
    before = len(rig.sim.records)

    for packet in (loop, lead_in):
        with pytest.raises(InterlockError):
            rig.link._write(packet)
    assert len(rig.sim.records) == before


@pytest.mark.parametrize("name", DIALECTS)
def test_jump_list_packet_is_admitted_only_with_the_beam_where_it_was_checked_from(name):
    # run_jump_list picks the list by the link's record and has it verified from there;
    # the allow-list holds the packet to the same record once more, whatever asked.
    rig = Rig(name).ready()
    lead_in, loop = preview_packets(rig.preview)
    rig.link._row = link._Row.JUMP_LIST  # the row that exists only inside run_jump_list
    rig.link._command(op.ResetList)

    rig.link._jump_packet = loop
    rig.link._jump_start = rig.link._jump_end = FIRST_CORNER
    with pytest.raises(InterlockError):
        rig.link._write(loop)  # the beam is at the centre, not on the corner
    rig.link._jump_start = None
    with pytest.raises(InterlockError):
        rig.link._write(loop)  # checked from nowhere
    rig.link._jump_packet, rig.link._jump_start = lead_in, HOME_WORDS
    rig.link._write(lead_in)
    assert rig.sim.records[-1].data == lead_in


class SaysBusy(SimLmc):
    """A board whose every status shows BUSY once ``lie`` is set, whatever it is doing."""

    lie = False

    def read(self) -> bytes:
        data = super().read()
        if self.lie:
            words = list(struct.unpack("<4H", data))
            words[3] |= STATUS_BUSY
            data = struct.pack("<4H", *words)
        return data


@pytest.mark.parametrize("name", DIALECTS)
@pytest.mark.parametrize("when", ["before the lead-in", "before a loop list"])
def test_board_that_shows_busy_when_a_preview_packet_is_due_is_a_fault_not_a_bug(name, when):
    """Found by the fault sweep of the safety properties (2026-11-19). A preview packet goes
    only with the last reply showing no list running. A board that shows BUSY then, with no
    list of the link's running, is the board's doing: ``ControllerProtocolError`` and a
    fault, as for a ResetList answered BUSY, not the ``InterlockError`` that is kept for a
    bug or an attack. No preview packet goes out."""
    rig = Rig(name, board=SaysBusy).ready()
    rig.link.start_preview()
    if when == "before a loop list":
        rig.pump_until(lambda: rig.sim.running)
        # The loop list's ResetList is answered ready and not busy; the lie begins with the
        # status poll of a later call, while the packet still waits for READY.
        rig.sim.faults = SimFaults(never_ready=True)
        rig.pump_until(lambda: not rig.sim.running)
        rig.pump(0.02)
        rig.sim.faults = SimFaults()
    start = len(rig.sim.records)
    rig.sim.lie = True

    with pytest.raises(ControllerProtocolError, match="did not start") as caught:
        rig.pump(0.05)

    assert not isinstance(caught.value, InterlockError)
    assert rig.link.mode is LinkMode.FAULT
    lead_in, loop = preview_packets(rig.preview)
    assert not {lead_in, loop} & set(list_packets(rig.sim, start))


@pytest.mark.parametrize("name", DIALECTS)
def test_between_two_preview_lists_the_dot_waits_about_one_pump_period(name):
    """Between two lists the dot rests on the outline's first corner (it rested at the
    centre until 2026-11-19) until a pump sees the list ended and has uploaded the next:
    with a pump every 10 ms, as the laser loop turns, at most about that long. A long wait
    would show as a brighter corner."""
    rig = previewing(name)
    start = len(rig.sim.records)
    rig.pump(1.0, step=0.01)
    lead_in = verify.verify_preview_list(rig.preview, 0, HOME_WORDS, FIELD, rig.settings)
    loop = verify.verify_preview_list(rig.preview, 1, FIRST_CORNER, FIELD, rig.settings)
    began = [
        record.time
        for record in rig.sim.records[start:]
        if record.kind == "single" and record.opcode == op.ExecuteList
    ]
    assert len(began) >= 8
    lasted = [lead_in.est_seconds, *[loop.est_seconds] * (len(began) - 1)]
    waits = [
        later - earlier - took
        for earlier, later, took in zip(began, began[1:], lasted, strict=False)
    ]
    assert all(-1e-6 <= wait <= 0.0105 for wait in waits), waits


# ------------------------------------ the first chunk only from the centre (2026-11-19)
#
# Added after review. Until then nothing on the mark path itself looked at where the beam
# rests: the first chunk of an engraving went out wherever the beam was, and only
# start_engrave's call of the home jump stood before it. A reviewer's mutant that left the
# home jump out after a trace list sent the first chunk with the beam on the trace's
# corner, and nothing refused it. The allow-list now holds the first packet of the first
# chunk to the link's own record: the centre, with no list showing as running.


def without_the_home_jump(rig: Rig) -> None:
    """The reviewer's mutant, for this one link: the home jump before a start is left out
    whenever the link has any record of where the beam rests."""
    real = rig.link._go_home

    def trusting() -> None:
        if rig.link._rests_at is None:
            real()

    rig.link._go_home = trusting


def assert_refused_before_anything_could_emit(rig: Rig, start: int) -> None:
    assert rig.link.mode is LinkMode.FAULT
    assert rig.mark.chunks[0].packets[0] not in list_packets(rig.sim, start)
    assert full((op.Fiber_SetMo, 1)) not in wire(rig.sim, start)
    assert emitting(rig.sim, start) == []
    rig.leave_alone(0.5)
    assert rig.sim.emissions == ()
    assert not rig.sim.mo_on


@pytest.mark.parametrize("name", DIALECTS)
def test_first_chunk_is_refused_when_the_home_jump_was_left_out_after_a_trace(name):
    rig = Rig(name).ready()
    rig.link.run_jump_list(rig.preview)
    rig.leave_alone(0.3)
    assert rig.sim.position == FIRST_CORNER
    assert rig.link.poll().busy is False
    without_the_home_jump(rig)
    start = len(rig.sim.records)

    rig.release()
    with pytest.raises(InterlockError, match="a list packet that is not the one due"):
        rig.link.start_engrave(rig.permit())

    assert rig.sim.position == FIRST_CORNER  # the beam was never moved, and never marked
    assert_refused_before_anything_could_emit(rig, start)


@pytest.mark.parametrize("name", DIALECTS)
def test_first_chunk_is_refused_when_no_home_jump_follows_the_previews_stop(name):
    # From a preview the start's StopExecute wipes the record; with no home jump at all
    # after it, nobody knows where the beam is, and the first chunk does not go.
    rig = previewing(name)
    mid_list(rig)
    rig.link._go_home = lambda: None
    start = len(rig.sim.records)

    rig.release()
    with pytest.raises(InterlockError, match="a list packet that is not the one due"):
        rig.link.start_engrave(rig.permit())

    assert_refused_before_anything_could_emit(rig, start)


@pytest.mark.parametrize("name", DIALECTS)
def test_first_packet_of_a_job_is_due_only_with_the_beam_on_record_at_the_centre(name):
    first = Rig(name).mark.chunks[0].packets[0]
    for record in (None, FIRST_CORNER, (CENTRE, CENTRE + 1)):
        rig = begun(name)
        rig.link._command(op.ResetList)
        rig.link._rests_at = record
        before = len(rig.sim.records)
        with pytest.raises(InterlockError):
            rig.link._write(first)
        assert len(rig.sim.records) == before, record
    # The record at the centre is not enough while the last reply shows a list running
    # (added 2026-11-19, re-review: this pins the busy half of the guard together with the
    # older busy check on every chunk's first packet).
    rig = begun(name)
    rig.link._command(op.ResetList)
    rig.link._rests_at = HOME_WORDS
    rig.link._status |= STATUS_BUSY
    before = len(rig.sim.records)
    with pytest.raises(InterlockError):
        rig.link._write(first)
    assert len(rig.sim.records) == before
    rig = begun(name)
    rig.link._command(op.ResetList)
    assert rig.link._rests_at == HOME_WORDS  # open() left the beam at the centre
    rig.link._write(rig.mark.chunks[0].packets[0])
    assert rig.sim.records[-1].data == rig.mark.chunks[0].packets[0]


@pytest.mark.parametrize("name", DIALECTS)
def test_later_chunks_are_not_held_to_the_record(name):
    # Rule 6, "Not as built": a later chunk follows a chunk that the verifier requires to
    # end at the centre and that the link saw end. Whole jobs of many chunks run as before.
    rig = Rig(name).ready()
    rig.engrave()
    rig.finish()
    assert len(rig.mark.chunks) >= 4
    assert [(e.start, e.end) for e in rig.sim.emissions] == plan_lines(rig.plan)
    assert bad_flags(rig.sim) == []


class BusyAfterTheReset(SimLmc):
    """A board that, once ``armed``, answers the next ResetList "not ready" and every
    status after it "ready and busy": a list it started by itself just then."""

    armed = False
    lying = False

    def write(self, data: bytes) -> None:
        self.resetting = (
            self.armed and len(data) == COMMAND_BYTES and decode_command(data)[0] == op.ResetList
        )
        super().write(data)

    def read(self) -> bytes:
        data = super().read()
        words = list(struct.unpack("<4H", data))
        if getattr(self, "resetting", False):
            self.resetting = False
            self.lying = True
            words[3] &= ~0x0020  # not READY yet, so the link reads the status again
        elif self.lying:
            words[3] |= STATUS_BUSY
        return struct.pack("<4H", *words)


@pytest.mark.parametrize("name", DIALECTS)
def test_board_busy_when_the_first_chunk_is_due_is_a_fault_not_a_bug(name):
    """A board that shows a list running as the first chunk's first packet is due (its
    ReMark input, the head's Mark button) is the board's doing: ControllerProtocolError,
    checked before the allow-list is asked, and nothing of the job goes out."""
    rig = Rig(name, board=BusyAfterTheReset).ready()
    rig.sim.armed = True
    start = len(rig.sim.records)

    rig.release()
    with pytest.raises(ControllerProtocolError, match="did not start") as caught:
        rig.link.start_engrave(rig.permit())

    assert not isinstance(caught.value, InterlockError)
    assert rig.sim.lying
    assert_refused_before_anything_could_emit(rig, start)
