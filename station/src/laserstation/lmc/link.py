"""SafeLink: the only code that writes to the laser controller. Trusted.

The contract is ``docs/superpowers/specs/contracts/lmc.md``, section "link.py". A job is
compiled to bytes and verified long before the pedal; after the pedal this class replays
exactly those bytes. Whatever asks, it sends nothing that the allow-list of the mode it is
in does not name.

How to read this file for safety:

* **One place writes.** ``_write`` is the only call of the transport's write. Before any
  byte leaves it decodes what it was given and asks ``_admit_single`` or ``_admit_packet``.
  Those two hold the contract's table (``_RULES``) and refuse with ``InterlockError``.
* **A list packet is admitted by identity.** The only packets that can leave are the
  harmless packet (one fixed packet for the life of the link), and the very ``bytes``
  objects of a job that passed the verifier, the mark job's in order and each once
  (``_Cursor``).
* **ExecuteList runs only what this link loaded.** Outside ENGRAVING it is admitted only
  when the board's memory was reset by this link and then given a packet that cannot emit
  (``_Memory``), that packet has been committed, and no ``ExecuteList`` has gone since the
  reset (since 2026-11-20, for every list: until then a written packet was enough and
  the leave was never used up). For a stream: both of its first two packets committed.
  In ENGRAVING it is admitted once for each chunk, when the chunk is whole,
  and in the ezcad dialect only right after that chunk's oscillator-on.
* **One single command that can emit is sent, under one rule** (the oscillator rule,
  owner decision of 2026-11-18): in the ezcad dialect, ``Fiber_SetMo(1)``, exactly
  ``(1, 0, 0, 0, 0)``, in ENGRAVING, once for a chunk that is wholly in the board and not
  yet run, as the very last write before its ``ExecuteList`` (``_may_open``). After it
  nothing but that ``ExecuteList`` is admitted in ENGRAVING. Which dialect may send it is
  this file's own table (``_CHUNK_OPEN``). Every other single command that can emit, and
  ``Fiber_SetMo`` with any other non-zero word, is refused in every mode.
* **Nothing can emit before the four checks of** ``start_engrave`` **have passed**: the
  mark job's packets and the oscillator-on are admitted in the ENGRAVING row only, and
  only ``_begin_job`` enters it.
* **An engraving's first chunk goes only with the beam on record at the centre** (added
  2026-11-19, after review): ``_packet_due`` admits its first packet only when
  ``_rests_at`` says the centre and the last reply shows no list running. Until then
  only ``start_engrave``'s call of ``_go_home`` stood between a trace list that ended on
  the outline and a first chunk measured from the centre. Refused, the chunk gets no
  oscillator-on and no ``ExecuteList``. Later chunks follow a chunk the verifier requires
  to end at the centre, and are not held to the record (the contract's rule 6, "Not as
  built").
* **Any error ends everything.** A transport error, a watchdog or a reply that makes no
  sense puts the link in FAULT: the exit sequence once, then nothing but ``close()``.
  Nothing is retried, re-sent or resumed.

**The oscillator and rule S9.** Rule S9 says that a host which stops talking at any instant
leaves a board that ends emission by itself within about one chunk. Since 2026-11-18 who
switches the oscillator depends on the dialect.

* ``ezcad``: **the host switches it, as EZCAD2 does on this B4** (A12). The chunk's list
  holds no oscillator command and begins with the open-oscillator wait; ``Fiber_SetMo(1)``
  goes out as the last write before the chunk's ``ExecuteList``, and ``Fiber_SetMo(0)`` as
  the first thing once the chunk has been seen to end (``_chunk_ended``), before anything
  of the next chunk: a ``ResetList`` in ENGRAVING is refused while this link's own record
  says the oscillator is open (``_mo_open``). Every stop, failure and exit path begins with
  the oscillator-off while the transport lives. A transfer that fails closes the transport
  first, so then nothing can go out: the link keeps the fact (``oscillator_may_be_open``,
  after review, 2026-11-18), never opens its transport again, and the laser loop, with
  the controller still on USB, makes one best-effort attempt through ``safeoff``'s
  routine, a new link opened and closed. **The accepted cost:** a host lost between
  a chunk's ``Fiber_SetMo(1)`` and the ``Fiber_SetMo(0)`` after it leaves the oscillator
  on, with the chunk ending by itself and no list running, until the laser is switched off
  or a link is opened again (its safe state closes it first; a killed station service is
  followed by ``safeoff``, which does exactly that). Nothing in the list can open the
  oscillator, so once a stop's oscillator-off has reached the board, nothing of the
  stopped chunk can light it again, however fast or slow the board runs.
* ``galvoplotter``: every mark chunk opens the oscillator itself, once, at the head of its
  list, before anything in it takes time (lmc D1, the designer's ruling 1 of 2026-11-16),
  and closes it itself. No single command opens it, so the oscillator is never on without
  a running list that closes it. ``prepare`` refuses a mark job in which the verifier found
  anything that takes time before a chunk's oscillator-on. A stop can only come after
  ``ExecuteList`` has been answered and the board has been seen running the chunk, so the
  oscillator-on is behind it: the stop's oscillator-off closes it, and no later command of
  the stopped list can open it again.
* In both, the exit sequence and the safe state at connect begin with ``Fiber_SetMo(0)``,
  before ``StopExecute``: a host that dies after one transfer has closed the oscillator.
  (Until lmc D1 the ezcad dialect opened the oscillator inside the list, after a chunk's
  first jump, as EZCAD2 did on Balor's board, and a stop held its ``StopExecute`` back for
  the verifier's estimate of that jump. On a board slower than the estimate that hold made
  the stranding more likely, not less.)

**A mark chunk left in the board's memory** can be run again by the board itself if a
hardware input is wired to do that (ReMark, the head's Mark button). This link cannot
prevent that; it keeps the time short. (In the ezcad dialect a replay lights only while the
host's oscillator is on: from a chunk's ``Fiber_SetMo(1)`` until the ``Fiber_SetMo(0)``
after it, and for a chunk abandoned by a host that died.) The harmless list is in memory
whenever the link is idle. After a job ends, stops or faults, writing the harmless list
over the last chunk is the first thing tried once the oscillator is off. What is left: the
moment between a chunk's end and the next ``ResetList`` (about one pump period), and a
chunk abandoned by a host that died. ``tests/lmc/test_lmc_safety_properties.py`` measures
both.

**Where the beam is.** A jump's length word is measured from where the beam is, so every
list is checked by the verifier from a stated start, and this link sends a preview's or
jump list's list, and an engraving's first chunk, only when its own record says the beam
rests there (``_rests_at``; later chunks: see above). The record is made of three things
only: where the list's last jump goes (the verifier's word for a preview's or jump list's
lists; the centre for the harmless list and for a mark chunk, which the verifier requires
to end there), the board having been seen running that list (``_see_it_running``), and
no ``StopExecute`` or ``ExecuteList``
since; and the board must show the list ended. Anything else is "not known".

* Every mark chunk, the harmless list and every commissioning jump list of one chunk
  begins at the centre of the field and ends with a jump back to it (``compiler.py``; the
  verifier holds every job to it). Whenever the record does not say "at the centre" (after
  connecting, after any ``StopExecute``, after a list that ends elsewhere), the link runs
  the harmless list, whose jump home relies on no position, before any such list
  (``_go_home``).
* **The red-dot preview is two lists** (since 2026-11-19; owner requirement: the red box
  must not go back to the centre every second, which EZCAD2's does not, by the A12
  recording). The lead-in begins at the centre and ends on the outline's first point; the
  loop list begins and ends on that point. ``pump()`` runs the lead-in once, then the
  loop list each time the list before it has ended, each as a list of its own (reset,
  packet, commit, run), so a host that stops still leaves a board that stops by itself
  within one list. ``_packet_due`` admits the lead-in only with the beam on record at the
  centre, and the loop list only with the beam on record at the position the verifier
  checked it from, after a list that ran to its own end. A preview that is stopped or cut
  short in any way (``stop()``, a hold that starts the engraving, a stall, a watchdog, a
  fault) ends with a ``StopExecute``, which wipes the record; the harmless list then
  brings the beam home before anything else, the lead-in of the next preview included.
  A board that shows BUSY when a preview packet is due, with no list of this link's
  running, is the board's doing: ``ControllerProtocolError`` and a fault
  (``_check_nothing_runs``), not the allow-list's ``InterlockError``.
  EZCAD2 streams packets into one running list instead; this link does not, because that
  rests on board behaviour nobody here has proved.

* **The streamed preview** (2026-11-20; added for continuous framing: the box drawn with
  no pauses, "two loads ahead"). With ``settings.preview_mode == "stream"``, for an
  outline whose preview job holds the two packets of a stream, ``pump()`` feeds **one
  running list**, as EZCAD2 does on this B4 (A12): the stream lead-in and one
  continuation are written and committed, ``ExecuteList`` goes once, and from then on a
  continuation is written into the running list whenever fewer than two packets wait
  behind the one being traced. How many wait is counted on this link's own clock from
  the verifier's time of each packet (``_Stream``); the board is never asked, and its
  READY is only leave to send (it said READY for about 638 packets in a row). Every
  packet of a stream ends on the outline's first point, so the record of where the beam
  rests is that point, as after a loop list.

  What it costs: such a list does not end by itself. If the host stops, the board traces
  on through what it holds, at most three packets, and then does whatever it does when a
  fed list runs dry, which nobody has seen. Jumps only: nothing in it can emit, and the
  mark path is not touched (a mark chunk is never fed).

  A continuation is admitted under one rule of its own (``_stream_packet_due``). Three
  checks that hold for every other list do not hold there: one packet for each
  ``ResetList`` (for no continuation, the first included); and, for the continuations
  into the running list alone, no packet of a preview while the board shows a list
  running, and a record of the beam that counts only with no list running. That the
  link sends jumps only says nothing of a board that ran on past them when the feed ran
  dry: there the closed oscillator is the guard, as for rule S9. If the board is ever seen
  not busy while a stream is fed, the stream is over: ``StopExecute``, the harmless
  list, and the rest of that preview as two lists from the lead-in (``_stream_fell``).
  No position is taken from a fed list that ran out.

Nothing is worked out from what the board says about its position.

Where this differs from the contract's words, each on the refusing side or for rule S9:

* The oscillator-on of the galvoplotter dialect is in the list; the contract's first table
  had the single command ``Fiber_SetMo(1)`` before the upload. Its ``WritePort(bit 0)`` is
  sent after the upload, as the last thing before ``ExecuteList``. The ezcad dialect's
  ``Fiber_SetMo(1)`` (since 2026-11-18) goes after the upload too, where EZCAD2 sends it
  before.
* The exit sequence begins with the oscillator-off and has the harmless list before the
  outputs-off; the contract's table has ``StopExecute`` first and the list later.
* A preview loop is a list uploaded after a ``ResetList``, not ``ExecuteList`` sent
  again: whether the board runs an ended list again from its start is not known. (Since
  2026-11-19 the list uploaded for every loop after the first is the preview's loop list.)
* ``start_preview``, ``start_engrave`` and ``run_jump_list`` send ``StopExecute`` first
  when the controller shows busy, so that a list is never reset while it runs. A
  ``ResetList`` whose own reply shows a list running is a fault: the board started one by
  itself.
* After every chunk but the last, ``GetMarkTime(3)`` is asked, so that the time reported
  with ``finished`` is the whole job's and not the last chunk's.
* A started mark job is forgotten: it cannot be started twice without a new ``prepare``.
* A permit must be at most 0.4 s old when ``start_engrave`` is called, and the first
  chunk's ``ExecuteList`` must go out early enough for the first mark to come within 0.5 s
  of the permit; otherwise nothing is started. The contract's sentence is "first light
  within half a second of the operator's hold completing, or not at all".
* ``open()`` that gives up for any reason, on a board that still answers, sends the exit
  sequence before it closes, so that nothing stays on and no old list stays in the board's
  memory. Before init has completed the harmless list is loaded but not run.
* ``prepare`` gives the plan to ``verify_preview``, which then holds the red-dot outline
  to the plan's own.

Added after the review of 2026-11-16 (the designer's rulings on it):

* ``prepare`` refuses a mark job any chunk of which has a jump, mark or wait before its
  oscillator-on (lmc D1). Since 2026-11-18 that bites only in the galvoplotter dialect: an
  ezcad chunk has no oscillator-on of its own, and the verifier refuses one.
* After every ``ExecuteList`` the board must show BUSY in its reply or in at most
  ``RUN_SEEN_READS`` status reads; otherwise ``ControllerProtocolError`` and FAULT (lmc D2).
  The contract only says the reply shows BUSY.
* The exit sequence waits, for at most ``STOP_IDLE_WAIT_S``, for the board to stop showing
  BUSY after ``StopExecute`` before it resets; it runs the harmless list only on a board
  seen not busy; a board that stays busy is a fault (lmc D3).
* Settings are refused when the link is made if the open-oscillator wait is under 4 ms,
  the speed tick outside 1.0 to 1.5 ms, or the harmless list would take longer than
  ``HARMLESS_LIST_MAX_S`` (lmc D4, D7, D5).
* The start's pedal reading is held to ``pedal_check_mask`` (a constructor argument, the
  pedal monitor's mask) and a moved input is refused with its own sentence naming the bit
  (interlock D4). Every status and port read is kept for ``drain_samples()`` (interlock D5).

Added after the confirmation of 2026-11-16 (interlock D1, a stall inside a turn of the laser
loop, after the gate's Tick):

* **The stall guard.** The link notes its clock at every transfer. While a preview or a
  mark job runs, two transfers more than ``stall_limit_s`` apart (0.25 s unless the
  constructor says otherwise; 0.05 to 0.5 s) mean the station stalled. From then on
  ``pump()`` begins nothing more of it: before each step that begins a list (each upload
  step of a later chunk, its ``ExecuteList`` last of all, each step of a loop of the red
  dot) it checks for such a gap, and for a last transfer that old now. A list still running
  is stopped at the next pump. The stop is the normal one, the oscillator off first, with
  the harmless list left in memory, and then ``pump()`` raises ``Stalled`` with the link
  IDLE. A job's first chunk keeps its own rule, first light within half a second of the
  permit, and what follows a job's last chunk is not held back: it begins nothing.

Changed for the owner's decision of 2026-11-16 (the laser fires on the release after a
completed two-second hold, not on the hold):

* **The start's own pedal reading must show the pedal released** (ruling 6), with the other
  inputs of the pedal check mask at rest. A pedal that reads pressed is refused with
  ``PEDAL_STILL_PRESSED``; an unset pedal with ``PEDAL_NOT_SET_UP``. The permit's age counts
  from the release, which is when the gate issues it.
* **A stall from the red dot to the first list refuses the start** (ruling 7). A stall seen
  while the red dot ran is no longer forgotten when the job begins, nor when a stop drops the
  work: it is kept until a new red dot begins or the link is opened again, and the start is
  refused (``STALLED_BEFORE_START``) at its beginning and again just before the first
  chunk's ``ExecuteList``. From IDLE the watch begins with the call. A start refused so
  after its first chunk was uploaded gives the prepared jobs back: nothing of the job ran,
  and a new tap, hold and release may start it. ``stalled`` says, with no I/O, whether the
  running red dot or job has met a stall, so that the laser loop can tell the gate at once.
* **The clock** is ``boot_clock`` unless given: ``CLOCK_BOOTTIME`` on Linux, which also
  counts a suspend, so a suspended machine is a stall (``time.monotonic`` before).
* **The clock is read once more right after every ``ExecuteList`` reply** of a chunk or of a
  loop of the red dot: a stall inside that transfer stops the list at once, not one turn
  later. Inside ``start_engrave`` that is ``Stalled`` with the link IDLE: the first list was
  started and has been stopped.
* **A wait for the board to stop being busy reads the status once more at its deadline**
  before it says the board stayed busy, and a wait for READY likewise: one pause of the host
  between a reply and the look at the clock is not the board's.
* ``set_stall_limit`` takes the station's configured stall limit before ``open()``, and the
  ``clock`` and ``stall_limit_s`` properties let the laser loop check what the link uses.

Changed for the owner's decision of 2026-11-18 (the oscillator, EZCAD2's way; the
contract's "oscillator rule"):

* **In the ezcad dialect the link opens the oscillator for each chunk** with
  ``Fiber_SetMo(1)``, after every check of a start (the pedal's second reading, the stall
  checks, the first-light check) or of a later chunk (the stall checks), as the very last
  write before the chunk's ``ExecuteList``, and closes it with ``Fiber_SetMo(0)`` once the
  chunk has ended (``dialect.chunk_after``, held to this file's own rule).
* **The stall guard's last look at the clock** (start attack D4) is taken as the start's
  first command that can emit is about to go: the oscillator-on in ezcad, the
  ``ExecuteList`` in galvoplotter. A stall up to there refuses the start with nothing sent
  that can emit, and gives the job back. A stall seen after the oscillator-on (inside its
  own transfer) sends no ``ExecuteList``: the stop path closes the oscillator as its next
  transfer and ``Stalled`` is raised, at a start as in ``pump()``. The first-light rule is
  checked again after the oscillator-on.

Status polls are ``ReadPort``, never ``GetVersion``: then nearly every reply on the wire
carries the input word where ``poll()`` looks for it.
"""

from __future__ import annotations

import hashlib
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, NoReturn

from laserstation.errors import (
    ConfigError,
    ControllerError,
    ControllerProtocolError,
    ControllerTimeout,
    InterlockError,
    PlanError,
    StationError,
)
from laserstation.lmc import dialect, verify
from laserstation.lmc import opcodes as op
from laserstation.lmc.corfile import CorTable
from laserstation.lmc.packets import (
    COMMAND_BYTES,
    LIST_BYTES,
    STATUS_BUSY,
    STATUS_READY,
    Params,
    decode_command,
    decode_reply,
    encode_command,
    iter_packet,
)
from laserstation.lmc.transport import Transport, UsbTransport
from laserstation.model import (
    Activity,
    CompiledPlan,
    ControllerInfo,
    ControllerSettings,
    FieldCalibration,
    MarkLimits,
    Permit,
    PortSample,
    PumpResult,
)

FIRST_LIGHT_S = 0.5
"""First light within this long of the permit, or not at all. Since the owner's decision of
2026-11-16 the permit is issued at the release after a completed hold, and its age counts
from that release."""

START_ALLOWANCE_S = 0.1
"""What a start may take, from the call to the first mark (contract test 8)."""

PERMIT_MAX_AGE_S = FIRST_LIGHT_S - START_ALLOWANCE_S
"""A permit older than this when ``start_engrave`` is called is refused: there would not be
time left to start within ``FIRST_LIGHT_S`` of it."""

READY_WATCHDOG_S = 2.0
"""READY clear for longer than this while a list packet waits is a fault."""

CHUNK_WATCHDOG_FACTOR = 1.5
CHUNK_WATCHDOG_EXTRA_S = 1.0
"""A list still BUSY after 1.5 times its estimate plus one second is stopped: a fault."""

OPEN_IDLE_WAIT_S = 1.0
"""How long ``open()`` waits for the harmless list to finish."""

STOP_IDLE_WAIT_S = 0.25
"""How long ``stop()`` waits for the controller to stop being busy."""

HARMLESS_LIST_MAX_S = STOP_IDLE_WAIT_S / 2
"""The longest the harmless list may take by the settings' own numbers (lmc D5). Its one
jump says the longest length there is, and a stop waits ``STOP_IDLE_WAIT_S`` for it to end;
half of that leaves room for a board slower than the settings say. Settings whose jump
speed would take longer are refused when the link is made."""

READY_WAIT_S = 0.25
"""The longest wait for READY before a list packet, where the link may wait at all:
inside ``open()``, the exit sequence, ``start_engrave()`` and ``run_jump_list()``."""

WAIT_STEP_S = 0.001
"""One step of such a wait, slept through the injected ``sleep``."""

SAMPLE_BUFFER = 256
"""How many input samples ``drain_samples()`` can hold (interlock D5). Every status or
port read of the link makes one; the laser loop drains them every turn, a few at a time.
When it does not, the oldest are dropped: the pedal monitor then sees a gap, and a gap
makes it read the pedal as lost, never as pressed."""

ALL_INPUTS = 0xFFFF
"""The default pedal check mask: every input bit but the pedal's must be at rest."""

RUN_SEEN_READS = 5
"""After ``ExecuteList`` the board must show BUSY in its reply or in at most this many
status reads, one ``WAIT_STEP_S`` apart (lmc D2). A list never seen running is a protocol
error: it is never counted as engraved, as a preview loop, or as having brought the beam
home."""

PACKETS_PER_PUMP = 4
"""At most this many list packets are written in one ``pump()`` call."""

STALL_LIMIT_S = 0.25
"""The default for ``stall_limit_s``: the longest the link accepts between two of its
transfers while a preview or a mark job runs (interlock D1, the confirmation of
2026-11-16). After a longer gap the station stalled, and the link starts no further chunk
and no further loop of the red dot (``Stalled``). A turn of the laser loop is 10 ms and a
transfer a few, so a quarter second is far from any honest gap."""

STALL_LIMIT_MIN_S = 0.05
STALL_LIMIT_MAX_S = 0.5
"""The band ``stall_limit_s`` must lie in. Under 0.05 s a slow USB round trip or a slow
turn would stop jobs. Over 0.5 s, the most the pedal gate may wait between two Ticks on the
real laser (``HARDWARE_MAX_TICK_GAP_S``), a chunk could start well after a stall in which a
stop press was lost."""

STALLED_WHILE_ENGRAVING = "The station stalled while engraving."
STALLED_WHILE_PREVIEWING = "The station stalled while showing the red outline."
"""The sentences of ``Stalled``. The first is the pedal gate's own for the same event."""

STALLED_BEFORE_START = "The station stalled before the laser started: tap, then hold again."
"""The sentence of a start refused for a stall seen since the red dot began (the owner's
ruling 7 of 2026-11-16)."""
PEDAL_STILL_PRESSED = (
    "The pedal still reads pressed: the laser starts only once the foot has lifted."
)
"""The sentence of a start refused because the link's own reading shows the pedal down. The
laser fires on the release after a completed hold (the owner's decision of 2026-11-16)."""
PEDAL_NOT_SET_UP = "The pedal has not been set up, so the laser cannot be started."
"""The sentence of a start refused because the settings name no pedal bit or level."""

Reply = tuple[int, int, int, int]
"""The four words of a reply. Word 3 is the status."""


class _Marker(Enum):
    """A step that stands for something done when its turn comes."""

    START_CHUNK = "what arms the chunk, then ExecuteList"


_START = _Marker.START_CHUNK

Step = tuple[int, ...] | bytes | _Marker
"""A single command (opcode, then its parameters), one 3,072-byte list packet, or a marker."""

_log = logging.getLogger(__name__)

_ZEROS: Params = (0, 0, 0, 0, 0)
_ALL_ONES: Reply = (0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF)
_COMMIT: tuple[int, ...] = (op.SetEndOfList, 0)
_EXECUTE: tuple[int, ...] = (op.ExecuteList,)
_RESET: tuple[int, ...] = (op.ResetList,)
_STOP: tuple[int, ...] = (op.StopExecute,)
_OFF: tuple[int, ...] = (op.Fiber_SetMo, 0)
_NO_REPLY = frozenset({op.WriteCorLine})
"""Single commands the controller does not answer."""


class LinkMode(str, Enum):  # noqa: UP042  (as the contract and model.py's enums have it)
    CLOSED = "closed"
    IDLE = "idle"
    PREVIEW = "preview"
    ENGRAVING = "engraving"
    FAULT = "fault"


class StartRefused(StationError):
    """The start was abandoned before anything that can emit was sent."""


class Stalled(StationError):
    """``pump()`` found that the station had stalled while a preview or a mark job ran: two
    of the link's transfers more than ``stall_limit_s`` apart. It started nothing more:
    before it raised this it stopped the board by its normal stop path (the oscillator off
    first, the harmless list in memory) and dropped the preview or the job. The link is
    IDLE, not in fault. A mark job cannot be resumed; a prepared job stays prepared."""


class _StallStop(Exception):
    """Inside ``pump()``: the stall guard found a stall. Never leaves the link."""

    def __init__(self, gap_s: float) -> None:
        super().__init__(f"{gap_s * 1000:.0f} ms between two transfers")
        self.gap_s = gap_s


# ----------------------------------------------------------------- the allow-list table


class _Row(Enum):
    """Which row of the contract's allow-list table is in force."""

    NOTHING = "closed or in fault"
    OPENING = "inside open()"
    IDLE = "idle"
    JUMP_LIST = "inside run_jump_list()"
    PREVIEW = "preview"
    ENGRAVING = "engraving"
    EXIT = "the exit sequence"
    HARMLESS = "loading the harmless list"


class _Packets(Enum):
    """Which list packet a row admits."""

    NONE = "none"
    HARMLESS = "the harmless packet"
    JUMP_LIST = "the packet of the jump list being run"
    PREVIEW = "the packet of the prepared preview"
    MARK = "the next packet of the mark job"


@dataclass(frozen=True)
class _Rule:
    """One row of the table: which single commands and which list packet it admits."""

    always: bool = False
    """``SINGLE_ALWAYS``, with ``Fiber_SetMo`` and ``WritePort`` only at zero."""
    init: bool = False
    """``SINGLE_INIT``."""
    list_control: bool = False
    """``SINGLE_LIST_CONTROL``. ``ExecuteList`` has a rule of its own on top."""
    light: bool = False
    """``WritePort`` with the red pointer's bit and no other."""
    arming: bool = False
    """The galvoplotter dialect's ``WritePort(bit 0)``, once for a chunk that is wholly
    uploaded and not yet started. It cannot emit."""
    opening: bool = False
    """The oscillator rule (2026-11-18): the dialect's oscillator-on (``_CHUNK_OPEN``: the
    ezcad dialect's ``Fiber_SetMo(1)``), once for a chunk that is wholly uploaded and not
    yet started, as the very last write before its ``ExecuteList``. After it only that
    ``ExecuteList``."""
    exit_only: bool = False
    """Nothing but the commands of the exit sequence, and ``ReadPort`` to wait for READY.
    The same holds whenever the harmless list is loaded: to bring the beam home before a
    start, and over a job's last chunk."""
    packets: _Packets = _Packets.NONE


_RULES: Mapping[_Row, _Rule] = MappingProxyType(
    {
        _Row.NOTHING: _Rule(),
        _Row.OPENING: _Rule(always=True, init=True, list_control=True, packets=_Packets.HARMLESS),
        _Row.IDLE: _Rule(always=True, light=True),
        _Row.JUMP_LIST: _Rule(
            always=True, list_control=True, light=True, packets=_Packets.JUMP_LIST
        ),
        _Row.PREVIEW: _Rule(always=True, list_control=True, light=True, packets=_Packets.PREVIEW),
        _Row.ENGRAVING: _Rule(
            always=True, list_control=True, arming=True, opening=True, packets=_Packets.MARK
        ),
        _Row.EXIT: _Rule(exit_only=True, packets=_Packets.HARMLESS),
        _Row.HARMLESS: _Rule(exit_only=True, packets=_Packets.HARMLESS),
    }
)

_EXIT_COMMANDS = frozenset(
    {
        (op.StopExecute, *_ZEROS),
        (op.Fiber_SetMo, *_ZEROS),
        (op.WritePort, *_ZEROS),
        (op.ResetList, *_ZEROS),
        (op.SetEndOfList, *_ZEROS),
        (op.ExecuteList, *_ZEROS),
        (op.ReadPort, *_ZEROS),
        (op.GetMarkTime, dialect.GET_MARK_TIME_ARGUMENT, 0, 0, 0, 0),
    }
)
"""Every single command of the exit sequence and of what follows a job's last chunk,
written out here and not taken from ``dialect.py``, so that a wrong sequence there is
refused here. ``ReadPort`` is the status poll while the harmless packet waits for READY;
``GetMarkTime(3)`` is asked once after the last chunk."""

_PORT_BIT_0 = (op.WritePort, 1, 0, 0, 0, 0)
"""Output bit 0, which galvoplotter raises while it marks. Nobody knows what it drives on a
B4; it is not the oscillator and not the gate."""

_CHUNK_ARM: Mapping[str, tuple[tuple[int, ...], ...]] = MappingProxyType(
    {"ezcad": (), "galvoplotter": (_PORT_BIT_0,)}
)
"""For each dialect: what is sent once a chunk is wholly uploaded, before the start's last
checks and its ``ExecuteList``. Written out here; ``dialect.chunk_arm`` must agree. Nothing
in it can emit."""

_OPEN: tuple[int, ...] = (op.Fiber_SetMo, 1, 0, 0, 0, 0)
"""The oscillator-on, as six words: the one single command that can emit which this link
ever sends, under the oscillator rule (``_may_open``)."""

_CHUNK_OPEN: Mapping[str, tuple[tuple[int, ...], ...]] = MappingProxyType(
    {"ezcad": (_OPEN,), "galvoplotter": ()}
)
"""For each dialect: the oscillator-on sent as the very last write before each chunk's
``ExecuteList`` (owner decision of 2026-11-18: in ezcad the host switches the
oscillator, as EZCAD2 does on this B4). Written out here, not taken from ``dialect.py``;
``dialect.chunk_open`` must agree. In galvoplotter the chunk's own list opens it."""

_HOME: tuple[int, int] = (dialect.CENTRE, dialect.CENTRE)
"""The centre of the field: where the harmless list leaves the beam, where every mark chunk
begins and ends, and where a preview's lead-in begins."""

_HARMLESS_OPCODES = frozenset(
    {op.listReadyMark, op.listEndOfList, op.listJumpSpeed, op.listJumpDelay, op.listJumpTo}
)
"""All that the harmless packet may hold, and its jumps only to the centre."""


class _Memory(Enum):
    """What the board's list memory holds, as far as this link knows."""

    UNKNOWN = "whatever was there before this link reset it"
    EMPTY = "nothing: reset, and nothing written since"
    JUMPS = "a packet that cannot emit"
    MARKS = "packets of the mark job"


# ------------------------------------------------------------------------ held jobs


@dataclass(frozen=True)
class _HeldChunk:
    packets: Any
    """As the job gave them. The verifier demands a tuple of ``bytes``."""


@dataclass(frozen=True)
class _HeldJob:
    """The link's own copy of what a job object showed when it was handed over. The
    verifier is run on this copy and this copy is what is sent, so a job object that shows
    something else later changes nothing."""

    kind: Any
    dialect: Any
    chunks: tuple[_HeldChunk, ...]
    digest: Any
    plan_digest: Any


@dataclass(frozen=True)
class _Prepared:
    mark: _HeldJob
    preview: _HeldJob
    preview_starts: tuple[tuple[int, int], tuple[int, int]]
    """Where the verifier checked the preview's two lists from: the lead-in from the centre,
    the loop list from where the lead-in's last jump goes."""
    preview_ends: tuple[tuple[int, int], tuple[int, int]]
    """Where, by the verifier, each of the two lists leaves the beam."""
    chunk_watchdog_s: float
    preview_watchdog_s: float
    """For one list of the preview: from the longer of the two."""
    lead_in_s: float
    """The verifier's time from the start of the first chunk to its first mark."""
    stream: _StreamPlan | None = None
    """The two packets of a stream, when the preview job holds them."""


def _hold(job: Any) -> _HeldJob:
    """Read every attribute of a job once and keep what was read."""
    try:
        chunks = job.chunks
        if type(chunks) is not tuple:
            raise PlanError("The job does not hold its chunks in a tuple.")
        return _HeldJob(
            kind=job.kind,
            dialect=job.dialect,
            chunks=tuple(_HeldChunk(chunk.packets) for chunk in chunks),
            digest=job.digest,
            plan_digest=job.plan_digest,
        )
    except AttributeError as error:
        raise PlanError("What was handed over is not a compiled job.") from error


def _digest(job: _HeldJob) -> str:
    """The digest of a held job's bytes: SHA-256 over the kind, the dialect and every
    packet of every chunk in order, as the verifier computes it."""
    sha = hashlib.sha256()
    sha.update(job.kind.encode())
    sha.update(job.dialect.encode())
    for chunk in job.chunks:
        for packet in chunk.packets:
            sha.update(packet)
    return sha.hexdigest()


# --------------------------------------------------------------------- running state


class _Step(Enum):
    UPLOADING = "the chunk is being uploaded"
    RUNNING = "the chunk was started and has not been seen to end"
    CLOSING = "every chunk has ended; the harmless list is being loaded"


@dataclass
class _Run:
    """The mark job being engraved, as ``pump()`` sees it."""

    chunks: tuple[tuple[bytes, ...], ...]
    watchdog_s: float
    finished: int = 0
    """How many chunks have run to their end."""
    step: _Step = _Step.UPLOADING
    started_at: float = 0.0
    """When the running chunk was started."""
    mark_seconds: float = 0.0
    """The controller's own times of the chunks that have ended, added up."""
    start_by: float | None = None
    """The first chunk's ``ExecuteList`` must go out by this time on the clock, so that
    first light comes within ``FIRST_LIGHT_S`` of the permit. None once it has."""
    unstarted: _Prepared | None = None
    """The prepared jobs this run was begun from, until the first chunk's ``ExecuteList``
    goes out. A start refused before it for a stall (the owner's ruling 7 of 2026-11-16)
    gives them back, prepared: nothing of the job ran, and the operator is told to tap and
    hold again."""


STREAM_QUEUE = 2
"""The most packets of a streamed preview that may wait behind the one being traced
(stream pacing: "two loads ahead"). With the one being traced, the board never holds
more than three by this link's count."""


@dataclass(frozen=True)
class _StreamPlan:
    """The two packets of a streamed preview as the verifier passed them."""

    packets: tuple[bytes, bytes]
    """The stream lead-in and the continuation."""
    end: tuple[int, int]
    """Where each of the two leaves the beam: the outline's first point."""
    lead_in_s: float
    packet_s: float
    """The verifier's times of the stream lead-in and of one continuation."""
    first_loop_s: float
    """The verifier's time from the lead-in's start to the end of its first loop."""


@dataclass
class _Stream:
    """A streamed preview as it is fed. Only ``_write`` and ``_command`` move its counts."""

    plan: _StreamPlan
    sent: int = 0
    """Packets written to the board."""
    committed: int = 0
    """Of those, how many a ``SetEndOfList`` has followed."""
    executed: bool = False
    """The one ``ExecuteList`` of this stream has been written."""
    live: bool = False
    """The board was seen running the list, and no ``StopExecute``, ``ResetList`` or
    ``ExecuteList`` has been written since."""
    started_at: float = 0.0
    """This link's clock when BUSY was first seen after the ``ExecuteList`` (its reply, on
    this B4). From then on the list certainly runs, so a packet counted as traced from
    here has really been traced."""
    starved: bool = False
    """``starve_trace()`` was called: no further continuation is ever due."""

    def traced(self, now: float) -> int:
        """How many packets have certainly been traced to their end, by the clock."""
        after_lead_in = now - self.started_at - self.plan.lead_in_s
        if not self.live or after_lead_in < 0:
            return 0
        return 1 + int(after_lead_in // self.plan.packet_s)

    def queued(self, now: float) -> int:
        """How many packets wait behind the one being traced, by the clock. Never under
        the truth for a board that runs at the speed the settings say."""
        return self.sent - self.traced(now) - 1

    def loops(self, now: float) -> int:
        """0 until the lead-in's first loop is over; then 1 and the packets traced."""
        if not self.live or now - self.started_at < self.plan.first_loop_s:
            return 0
        return 1 + self.traced(now)


@dataclass
class _Preview:
    """The preview being shown, as ``pump()`` sees it: its two lists, the lead-in and the
    loop list, with the positions the verifier checked each from and to; and, while it is
    streamed, its stream."""

    packets: tuple[bytes, bytes]
    starts: tuple[tuple[int, int], tuple[int, int]]
    ends: tuple[tuple[int, int], tuple[int, int]]
    watchdog_s: float
    stream: _Stream | None = None
    """The stream being fed. None in the two-list mode, and from the moment a stream is
    given up for the rest of the preview."""
    loops: int = 0
    """Lists that have run to their end, the lead-in counted; in a stream, see
    ``_Stream.loops``. It never goes down, also when a stream falls back to two lists."""
    running: bool = False
    started_at: float = 0.0
    written: int = 0
    """How many of its list packets have been written. Only ``_write`` moves it."""

    def index(self) -> int:
        """Which list is next: the lead-in once, then the loop list every time."""
        return min(self.written, 1)


@dataclass
class _Cursor:
    """Which packet of the mark job may be written next. Only ``_write`` moves it, so
    whatever ``pump()`` asks for, a packet goes out in its turn, once, or not at all."""

    chunks: tuple[tuple[bytes, ...], ...]
    chunk: int = 0
    packet: int = 0
    loaded: bool = False
    """Every packet of ``chunk`` is written and ``ExecuteList`` has not yet been sent."""
    armed: bool = False
    """The arming command was already sent for the chunk that was last wholly uploaded."""
    committed: bool = False
    """A ``SetEndOfList`` went out after the last packet of ``chunk``: the whole chunk is in
    the board's list memory, not only written to it."""
    opened: bool = False
    """The oscillator-on was sent for the chunk that is wholly uploaded and not yet run: its
    ``ExecuteList`` is the only write that may follow."""

    def due(self) -> bytes | None:
        if self.loaded or self.chunk >= len(self.chunks):
            return None
        return self.chunks[self.chunk][self.packet]

    def wrote(self) -> None:
        self.packet += 1
        if self.packet == len(self.chunks[self.chunk]):
            self.loaded = True
            self.armed = False
            self.committed = False
            self.opened = False

    def executed(self) -> None:
        self.loaded = False
        self.committed = False
        self.opened = False
        self.chunk += 1
        self.packet = 0

    def was_reset(self) -> None:
        """The board's memory was emptied. A chunk that was partly or wholly in it can be
        neither run nor sent again, so nothing more of the job is due."""
        if self.loaded or self.packet > 0:
            self.loaded = False
            self.committed = False
            self.opened = False
            self.chunk = len(self.chunks)
            self.packet = 0


# ----------------------------------------------------------------- checks at the start


def _is_word(value: object) -> bool:
    return type(value) is int and 0 <= value <= 0xFFFF


def _check_settings(settings: ControllerSettings) -> None:
    """Refuse settings this class cannot use. The dialect module checks the rest."""
    bit, level = settings.pedal_bit, settings.pedal_pressed_level
    if bit is not None and not (type(bit) is int and 0 <= bit <= 15):
        raise ConfigError(f"The pedal bit {bit!r} is not one of the input bits 0 to 15.")
    if level is not None and not (type(level) is int and level in (0, 1)):
        raise ConfigError(f"The pedal's pressed level {level!r} is neither 0 nor 1.")
    rest = settings.idle_input_word
    if rest is not None and not _is_word(rest):
        raise ConfigError(f"The idle input word {rest!r} is not a 16-bit word.")
    serial = settings.board_serial
    if serial is not None and not (
        type(serial) is tuple and len(serial) == 4 and all(_is_word(word) for word in serial)
    ):
        raise ConfigError(f"The board serial {serial!r} is not four 16-bit words.")
    # lmc D4 and D7: the open-oscillator wait's floor and the speed tick's band, as the
    # compiler and the verifier hold them too.
    try:
        dialect.open_mo_delay_count(settings.open_mo_delay_ms)
    except PlanError as error:
        raise ConfigError(str(error)) from error
    dialect.speed_tick_ms(settings)
    if settings.preview_mode not in ("two-list", "stream"):
        raise ConfigError(
            f"The preview mode {settings.preview_mode!r} is neither 'two-list' nor 'stream'."
        )
    if settings.preview_mode == "stream" and settings.dialect != "ezcad":
        raise ConfigError("The streamed preview is the ezcad dialect's only.")


_BOOTTIME = getattr(time, "CLOCK_BOOTTIME", None)


def boot_clock() -> float:
    """The station's clock: ``CLOCK_BOOTTIME`` where the system has it (Linux, the Pi),
    otherwise ``time.monotonic()``. Both never go back; the boot clock also counts the time
    the machine was suspended, so a suspend in the middle of a preview, a start or a job is a
    stall the guards see, where the monotonic clock would stand still across it (the stall
    confirmation of 2026-11-16). Added for the owner's ruling 7 of 2026-11-16: the default
    clock of ``SafeLink`` and of the laser loop, which must count on the same one."""
    if _BOOTTIME is not None:
        return time.clock_gettime(_BOOTTIME)
    return time.monotonic()


def check_stall_limit(seconds: object) -> float:
    """``seconds`` if it is a stall limit the link accepts: a number from
    ``STALL_LIMIT_MIN_S`` to ``STALL_LIMIT_MAX_S``. Otherwise ``ConfigError``. The station's
    configuration holds its ``controller.stall_limit_s`` to this same check."""
    number = type(seconds) in (int, float) and math.isfinite(seconds)  # type: ignore[arg-type]
    if not number or not STALL_LIMIT_MIN_S <= seconds <= STALL_LIMIT_MAX_S:  # type: ignore[operator]
        raise ConfigError(
            f"The stall limit of {seconds!r} is not a number of seconds from "
            f"{STALL_LIMIT_MIN_S:g} to {STALL_LIMIT_MAX_S:g}."
        )
    return float(seconds)  # type: ignore[arg-type]


def check_start_gap_limit(seconds: object) -> float:
    """``seconds`` as a start gap limit (``SafeLink``'s ``start_gap_limit_s``), or
    ``ConfigError``: a number of seconds above 0 and at most ``STALL_LIMIT_MAX_S``. Added for
    the verifiers' start attack D1 of 2026-11-17."""
    number = type(seconds) in (int, float) and math.isfinite(seconds)  # type: ignore[arg-type]
    if not number or not 0 < seconds <= STALL_LIMIT_MAX_S:  # type: ignore[operator]
        raise ConfigError(
            f"The start gap limit of {seconds!r} is not a number of seconds above 0 and at "
            f"most {STALL_LIMIT_MAX_S:g}."
        )
    return float(seconds)  # type: ignore[arg-type]


def check_stop_time(settings: ControllerSettings, field: FieldCalibration) -> None:
    """Refuse settings whose harmless list would take longer than ``HARMLESS_LIST_MAX_S``
    by their own numbers (lmc D5): every stop waits for it, and a stop that cannot see it
    end in time is a fault. The station's configuration holds ``controller.jump_speed_mm_s``
    to this same check when the file is loaded."""
    speed = dialect.speed_word(settings.jump_speed_mm_s, field, settings)
    seconds = (
        dialect.HOME_FROM_UNKNOWN * dialect.speed_tick_ms(settings) / speed / 1000
        + dialect.jump_delay_word(settings.jump_delay) * 10e-6
    )
    if seconds > HARMLESS_LIST_MAX_S:
        raise ConfigError(
            f"The jump speed of {settings.jump_speed_mm_s!r} mm/s is too slow: the harmless "
            f"list would take {seconds * 1000:.0f} ms to bring the beam home, and a stop "
            f"allows it at most {HARMLESS_LIST_MAX_S * 1000:.0f} ms."
        )


def _check_opens_first(report: verify.VerifyReport) -> None:
    """Refuse a mark job in which some chunk has anything that takes time (a jump, a mark, a
    wait) before its oscillator-on, by the verifier's own reading of the bytes (lmc D1).

    A stop relies on it: once the board has begun a chunk, its one oscillator-on is behind
    it, so the stop's oscillator-off closes it for good, however fast the board runs."""
    if report.oscillator_on_by_seconds != 0.0:
        raise PlanError(
            "A chunk of the job opens the oscillator only after it has begun to move; every "
            "chunk must open it first, before its first jump."
        )


def _stream_plan(held: _HeldJob, whole: verify.VerifyReport) -> _StreamPlan:
    """The two packets of a stream out of a preview job of four chunks that the verifier
    passed whole, with the verifier's own numbers for them."""
    if whole.stream_seconds is None or len(whole.list_ends) != verify.STREAM_CHUNKS:
        raise PlanError("The preview job holds no packets of a stream.")
    (lead_in,), (continuation,) = (chunk.packets for chunk in held.chunks[2:])
    lead_in_s, packet_s = whole.stream_seconds
    return _StreamPlan(
        packets=(lead_in, continuation),
        end=whole.list_ends[2],
        lead_in_s=lead_in_s,
        packet_s=packet_s,
        first_loop_s=whole.first_loop_seconds,
    )


def _check_harmless(packet: bytes) -> None:
    """Refuse a "harmless" packet that holds anything but a jump to the centre, with a jump
    speed and a jump delay."""
    for opcode, params in iter_packet(packet):
        to_centre = (params[0], params[1]) == (dialect.CENTRE, dialect.CENTRE)
        if opcode not in _HARMLESS_OPCODES or (opcode == op.listJumpTo and not to_centre):
            raise ConfigError(
                f"The harmless list holds {op.opcode_name(opcode)}, which it must not."
            )


def _check_exit(steps: Sequence[Step], harmless: bytes) -> None:
    """Refuse an exit sequence that holds anything the exit row would not admit, or that
    does not begin as it must: oscillator off, ``StopExecute``, oscillator off, and then
    at once the harmless list written over whatever the board holds."""
    packets = [step for step in steps if isinstance(step, bytes)]
    singles = [step for step in steps if not isinstance(step, bytes)]
    if packets != [harmless] or any(_six(step) not in _EXIT_COMMANDS for step in singles):
        raise ConfigError("The exit sequence holds a command that it must not.")
    if tuple(steps[:6]) != (_OFF, _STOP, _OFF, _RESET, harmless, _COMMIT):
        raise ConfigError(
            "The exit sequence does not begin with the oscillator-off, StopExecute, the "
            "oscillator-off and the harmless list."
        )


def _check_after_last(steps: Sequence[Step], harmless: bytes) -> None:
    """Refuse commands after a job's last chunk that hold anything the exit row would not
    admit, or that do not begin with the oscillator-off and then at once the harmless list
    written over the chunk."""
    packets = [step for step in steps if isinstance(step, bytes)]
    singles = [step for step in steps if not isinstance(step, bytes)]
    if packets != [harmless] or any(_six(step) not in _EXIT_COMMANDS for step in singles):
        raise ConfigError("The commands after the last chunk hold one that they must not.")
    if tuple(steps[:4]) != (_OFF, _RESET, harmless, _COMMIT) or _EXECUTE not in steps:
        raise ConfigError(
            "The commands after the last chunk do not begin with the oscillator-off and the "
            "harmless list, or do not run it."
        )


def _six(command: Sequence[int]) -> tuple[int, ...]:
    """A command as six words: the opcode and five parameters."""
    return (*command, *([0] * (6 - len(command))))


def _moved_inputs(moved: int) -> str:
    """The sentence for input bits that are not at their resting value."""
    bits = [str(bit) for bit in range(16) if moved >> bit & 1]
    if len(bits) == 1:
        return (
            f"Input bit {bits[0]} is not at its resting value: the laser may be reporting a fault."
        )
    named = f"{', '.join(bits[:-1])} and {bits[-1]}"
    return (
        f"Input bits {named} are not at their resting values: the laser may be reporting a fault."
    )


def _mark_seconds(reply: Reply) -> float:
    """The answer to ``GetMarkTime(3)`` in seconds: 10 us counts, low word then high."""
    return (reply[1] | (reply[2] << 16)) * 10e-6


class SafeLink:
    """The link to one controller. See the module docstring and the contract."""

    def __init__(
        self,
        transport: Transport,
        settings: ControllerSettings,
        field: FieldCalibration,
        *,
        cor: CorTable | None,
        redeem: Callable[[Permit, str, float], bool],
        clock: Callable[[], float] = boot_clock,
        sleep: Callable[[float], None] = time.sleep,
        pedal_check_mask: int = ALL_INPUTS,
        stall_limit_s: float = STALL_LIMIT_S,
        start_gap_limit_s: float | None = None,
    ) -> None:
        """``clock``: what the link counts permits' ages and stalls by. ``boot_clock`` unless
        given (it was ``time.monotonic`` until the owner's ruling 7 of 2026-11-16); the laser
        loop refuses a link that does not count on the loop's own clock.

        ``pedal_check_mask``: the input bits that must be at their resting value
        (``settings.idle_input_word``) for the start's own pedal reading to be believed,
        the pedal's own bit aside. Give it the pedal monitor's ``PedalConfig.check_mask``,
        so that the link and the monitor believe the same readings (interlock D4).

        ``stall_limit_s``: the longest gap between two of the link's transfers that is not
        a stall while a preview or a mark job runs (interlock D1). 0.05 to 0.5 s; anything
        else is refused with ``ConfigError``.

        ``start_gap_limit_s``: the longest gap, between two transfers or between two readings
        of the inputs, from the release (the permit's ``issued_at``) to the first chunk's
        ``ExecuteList``; a longer one refuses the start. None: the stall limit; never above
        it. The laser loop gives the pedal's ``max_sample_gap_s``: a longer silence is LOST to
        the pedal monitor, which ends any job (ruling 9), so a start across it would only be
        cut off after its first marks. Added for the verifiers' start attack D1 of
        2026-11-17."""
        self._transport = transport
        self._settings = settings
        self._field = field
        self._redeem = redeem
        self._clock = clock
        self._sleep = sleep
        self._claim = threading.Lock()
        self._owner: threading.Thread | None = None
        if not _is_word(pedal_check_mask):
            raise ConfigError(f"The pedal check mask {pedal_check_mask!r} is not a 16-bit word.")
        self._pedal_mask = pedal_check_mask
        self._stall_limit_s = check_stall_limit(stall_limit_s)
        self._start_gap_s = (
            None if start_gap_limit_s is None else check_start_gap_limit(start_gap_limit_s)
        )
        self._samples: deque[PortSample] = deque(maxlen=SAMPLE_BUFFER)

        # Every sequence this link will ever send, taken from the dialect once, here, so
        # that settings which cannot be sent are refused now and not at the pedal.
        _check_settings(settings)
        self._light_command = (op.WritePort, dialect.light_word(settings), 0, 0, 0, 0)
        self._safe_state = dialect.safe_state(settings)
        self._identify = dialect.identify(settings)
        self._init = dialect.init(settings, cor)
        self._preview_before = dialect.preview_before(settings)
        self._before_first_chunk = dialect.before_first_chunk(settings)
        if dialect.chunk_before(settings) != (_RESET,):
            raise ConfigError("A chunk's commands before its upload are not ResetList alone.")
        # What arms a chunk, from this file's own table; the dialect module must agree.
        self._chunk_arm = _CHUNK_ARM[settings.dialect]
        if tuple(_six(command) for command in dialect.chunk_arm(settings)) != self._chunk_arm:
            raise ConfigError("The dialect arms a chunk otherwise than the laser link allows.")
        # The oscillator rule (owner decision of 2026-11-18): which dialect's host opens
        # the oscillator for each chunk, from this file's own table, and the oscillator-off
        # once a chunk has ended, in every dialect. The dialect module must agree.
        self._chunk_open = _CHUNK_OPEN[settings.dialect]
        if tuple(_six(command) for command in dialect.chunk_open(settings)) != self._chunk_open:
            raise ConfigError(
                "The dialect opens the oscillator otherwise than the laser link allows."
            )
        self._chunk_after = dialect.chunk_after(settings)
        if tuple(self._chunk_after) != (_OFF,):
            raise ConfigError(
                "The dialect does not close the oscillator, and only that, once a chunk ends."
            )
        # The harmless list, the exit sequence and what follows the last chunk, each held
        # to this file's own shape.
        self._harmless_list = dialect.harmless_list(settings, field)
        check_stop_time(settings, field)
        packets = [step for step in self._harmless_list if isinstance(step, bytes)]
        if len(packets) != 1:
            raise ConfigError("The harmless list is not one list packet.")
        self._harmless = packets[0]
        _check_harmless(self._harmless)
        if self._harmless_list != (_RESET, self._harmless, _COMMIT, _EXECUTE):
            raise ConfigError("The harmless list is not: reset, one packet, commit, run.")
        self._exit_steps = dialect.exit_sequence(settings, field)
        _check_exit(self._exit_steps, self._harmless)
        self._after_last = tuple(dialect.after_last_chunk(settings, field))
        _check_after_last(self._after_last, self._harmless)

        self._mode = LinkMode.CLOSED
        self._row = _Row.NOTHING
        self._status = 0  # the status word of the last reply
        self._fresh = False  # whether that reply was read in the public call now running
        self._inited = False  # whether init has completed since the transport was opened
        # Where the beam rests once the board shows no list running: where the list that
        # was last seen running ends, by the verifier, if nothing stopped it and no other
        # list was started since. None: not known.
        self._rests_at: tuple[int, int] | None = None
        # Where the list now in the board's memory ends, by the verifier. None: not known.
        self._memory_ends_at: tuple[int, int] | None = None
        self._mo_open = False  # an oscillator-on went out (or was written), and no off since
        self._last_mark_s = 0.0  # the last answer to GetMarkTime, in seconds
        self._memory = _Memory.UNKNOWN
        # Of a memory that holds a packet that cannot emit: whether a SetEndOfList has
        # followed its last packet, and whether an ExecuteList has gone since the reset.
        self._committed = False
        self._executed = False
        self._pending: deque[Step] = deque()  # steps pump() has queued and not yet sent
        self._waiting_since: float | None = None  # since when a queued packet waits for READY
        self._prepared: _Prepared | None = None
        self._view: _Preview | None = None
        self._run: _Run | None = None
        self._cursor: _Cursor | None = None
        self._jump_packet: bytes | None = None
        self._jump_start: tuple[int, int] | None = None  # where that list was checked from
        self._jump_end: tuple[int, int] | None = None  # ... and where it leaves the beam
        self._last_transfer_at: float | None = None  # the clock at the last transfer
        self._stall_gap: float | None = None  # a stall seen since the red dot began
        self._starting = False  # inside start_engrave: its transfers are watched too
        # The start's own gap limit (start attack D1 of 2026-11-17): the clock at the end of
        # the latest gap above it, between two transfers or two readings, while watched; the
        # clock of the last reading; and, inside start_engrave, the release it counts from.
        self._long_gap_at: float | None = None
        self._long_gap_s = 0.0  # ... and how long it was, for the log
        self._last_reading_at: float | None = None
        self._start_from: float | None = None

    # ---------------------------------------------------------------------- public

    @property
    def mode(self) -> LinkMode:
        return self._mode

    @property
    def clock(self) -> Callable[[], float]:
        """The clock this link counts by. The laser loop checks that it is its own: a
        permit's age and every stall are measured on it."""
        return self._clock

    @property
    def stall_limit_s(self) -> float:
        return self._stall_limit_s

    @property
    def start_gap_limit_s(self) -> float:
        """The longest gap the start accepts from the release to the first chunk's
        ``ExecuteList``: the one given, or the stall limit, whichever is shorter."""
        given = self._start_gap_s
        return self._stall_limit_s if given is None else min(given, self._stall_limit_s)

    def set_start_gap_limit(self, seconds: float) -> None:
        """Take the start's own gap limit (``start_gap_limit_s``), before ``open()`` only.
        Added for the verifiers' start attack D1 of 2026-11-17: the laser loop gives the
        pedal's ``max_sample_gap_s``."""
        self._check_thread()
        limit = check_start_gap_limit(seconds)
        if self._mode is not LinkMode.CLOSED:
            raise ControllerError("The start gap limit can be set only before the link is opened.")
        self._start_gap_s = limit

    @property
    def stalled(self) -> bool:
        """Whether the running red dot or job has met a stall by this link's guard: two of
        its transfers more than ``stall_limit_s`` apart, or none for that long now. Its next
        ``pump()`` would stop it and raise ``Stalled``. Always False while no red dot or job
        runs. No I/O. Added for the owner's ruling 7 of 2026-11-16: the laser loop asks after
        its poll and before the gate's Tick, so that the gate hears of the stall before any
        pedal reading of the same turn."""
        return self._mode in (LinkMode.PREVIEW, LinkMode.ENGRAVING) and self._stalled()

    @property
    def oscillator_may_be_open(self) -> bool:
        """Whether this link's own oscillator-on (``Fiber_SetMo(1)``, the ``ezcad`` dialect)
        may still be in force: True from the moment its write is begun (a write that fails
        may still have reached the board) until an oscillator-off has gone out, whoever sent
        it: the next chunk's, a stop's, the exit sequence's, or the safe state's when the
        link is opened again. Nothing else clears it, not ``close()``: after a transfer that
        failed and closed the transport, which lets no exit sequence out, it still says so.
        Never True in the ``galvoplotter`` dialect, whose host sends no oscillator-on. No
        I/O.

        Added after review (2026-11-18): the laser loop asks after closing a failed link,
        and with the controller still on USB makes one attempt to switch the oscillator off
        through ``safeoff``'s routine (lmc.md, the oscillator rule, "A failed transfer")."""
        return self._mo_open

    def set_stall_limit(self, seconds: float) -> None:
        """Take the station's configured stall limit, before ``open()`` only. Held to the
        same check as the constructor's argument (``check_stall_limit``). Added so that the
        laser loop can give the link the configured value whoever made the link."""
        self._check_thread()
        if self._mode is not LinkMode.CLOSED:
            raise ControllerError("The stall limit can be set only before the link is opened.")
        self._stall_limit_s = check_stall_limit(seconds)

    def open(self) -> ControllerInfo:
        """Connect: the safe state first, then identify, init and the harmless list.

        Any error leaves the link CLOSED with the transport closed. If the board still
        answers then, the exit sequence is sent to it first.
        """
        with self._claim:
            if self._owner is None:
                self._owner = threading.current_thread()
        self._check_thread()
        if self._mode is LinkMode.FAULT:
            raise ControllerError("The laser link is in fault; close it before opening it again.")
        if self._mode is not LinkMode.CLOSED:
            raise ControllerError("The laser link is already open.")
        self._row = _Row.OPENING
        # Before the transport is opened: an open() that gives up with the transport still
        # open (a board that keeps answering, lmc D6) sends the exit sequence to a board
        # this session has not set up, so it must not run a list.
        self._memory = _Memory.UNKNOWN
        self._inited = False
        self._rests_at = None
        self._memory_ends_at = None
        # ``_mo_open`` is left as it is: only a delivered oscillator-off clears it, the safe
        # state's below too. A link opened again after a failed transfer so cannot say its
        # oscillator is closed before that off has gone out (after review, 2026-11-18).
        self._status = 0
        self._samples.clear()  # readings of an earlier connection are of no use now
        self._stall_gap = None  # nor its stalls: a new connection has no red dot yet
        self._long_gap_at = self._last_reading_at = None
        try:
            self._transport.open()
            self._commands(self._safe_state)
            info = self._ask_who()
            self._commands(self._init)
            self._sleep(dialect.INIT_SETTLE_S)
            self._inited = True
            self._send_now(self._harmless_list)
            self._wait_idle(OPEN_IDLE_WAIT_S)
        except BaseException as error:
            # A board that still answers is not left as it was found, whatever went wrong:
            # the oscillator and the outputs go off and the harmless list goes over whatever
            # its memory holds, once, and then the transport is closed.
            if isinstance(error, Exception) and self._transport.is_open:
                self._exit()
            self._transport.close()
            self._row = _Row.NOTHING
            raise
        self._enter(LinkMode.IDLE, _Row.IDLE)
        return info

    def close(self) -> None:
        """From any mode: the exit sequence as far as it will go, then disconnect."""
        self._check_thread()
        if self._mode is not LinkMode.CLOSED and self._transport.is_open:
            self._exit()
        self._transport.close()
        self._drop_everything()
        self._enter(LinkMode.CLOSED, _Row.NOTHING)

    def poll(self) -> PortSample:
        """One ``ReadPort``: the input word and the status. Its sample is also kept for
        ``drain_samples()``, like every other reading the link makes."""
        self._check_thread()
        self._require(LinkMode.IDLE, LinkMode.PREVIEW, LinkMode.ENGRAVING)
        with self._guard():
            return self._poll()

    def drain_samples(self) -> tuple[PortSample, ...]:
        """Every input sample the link's own status and port reads produced since the last
        call (``poll()``'s included), oldest first, and forget them (interlock D5).

        The laser loop feeds all of them to the pedal monitor, in order, in place of
        ``poll()``'s return value alone, so that the monitor sees no gap longer than a few
        USB transfers, whatever the link was doing. At most ``SAMPLE_BUFFER`` are kept;
        older ones are dropped. Any mode; nothing is sent."""
        self._check_thread()
        samples = tuple(self._samples)
        self._samples.clear()
        return samples

    def prepare(
        self,
        mark: Any,
        preview: Any,
        plan: CompiledPlan,
        limits: MarkLimits,
        *,
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        """Verify the two jobs and remember them. The slow step, done long before the pedal.

        On any failure ``PlanError`` is raised and nothing is remembered, including what
        was prepared before.
        """
        self._check_thread()
        self._require(LinkMode.IDLE)
        self._prepared = None
        held_mark, held_preview = _hold(mark), _hold(preview)
        # With the plan, the preview is held to the plan's own outline: the red dot the
        # operator watches is the outline of what will be marked. Each of its two lists is
        # checked from the position this link will believe the beam is at when it sends
        # it: the lead-in from the centre, where ``_go_home`` leaves the beam, and the loop
        # list from where the verifier says the lead-in's last jump goes. ``_packet_due``
        # later admits each list only with the beam on record at that very position.
        field, settings = self._field, self._settings
        lead_in = verify.verify_preview_list(held_preview, 0, _HOME, field, settings, plan=plan)
        (on_outline,) = lead_in.list_ends
        loop = verify.verify_preview_list(held_preview, 1, on_outline, field, settings, plan=plan)
        if on_progress is not None:
            on_progress()
        # The two packets of a stream, if the job holds them: the whole job once more, which
        # checks them from the centre and from where the stream lead-in ends, and that this
        # is where the loop list begins.
        stream = None
        if len(held_preview.chunks) == verify.STREAM_CHUNKS:
            stream = _stream_plan(
                held_preview, verify.verify_preview(held_preview, field, settings, plan)
            )
        mark_report = verify.verify_mark(
            held_mark, plan, self._field, self._settings, limits, on_chunk=on_progress
        )
        _check_opens_first(mark_report)
        self._prepared = _Prepared(
            stream=stream,
            mark=held_mark,
            preview=held_preview,
            preview_starts=(lead_in.list_starts[0], loop.list_starts[0]),
            preview_ends=(lead_in.list_ends[0], loop.list_ends[0]),
            chunk_watchdog_s=CHUNK_WATCHDOG_FACTOR * mark_report.longest_chunk_seconds
            + CHUNK_WATCHDOG_EXTRA_S,
            # One list of the preview at a time: the longer of the two.
            preview_watchdog_s=CHUNK_WATCHDOG_FACTOR
            * max(lead_in.longest_chunk_seconds, loop.longest_chunk_seconds)
            + CHUNK_WATCHDOG_EXTRA_S,
            lead_in_s=mark_report.lead_in_seconds,
        )

    def forget(self) -> None:
        """Drop the prepared jobs."""
        self._check_thread()
        self._require(LinkMode.IDLE)
        self._prepared = None

    def start_preview(self) -> None:
        """Begin the red-dot preview of the prepared job. The upload happens in ``pump()``.

        The beam is brought home first unless this link's record says it rests at the
        centre; the preview's lead-in begins there. ``pump()`` runs the lead-in once and
        then the loop list again and again."""
        self._check_thread()
        self._require(LinkMode.IDLE)
        prepared = self._prepared
        if prepared is None:
            raise ControllerError("No job has been prepared, so there is nothing to preview.")
        if _digest(prepared.preview) != prepared.preview.digest:
            self._prepared = None
            raise ControllerError("The prepared preview no longer matches its digest.")
        (lead_in,), (loop,) = (chunk.packets for chunk in prepared.preview.chunks[:2])
        streamed = self._settings.preview_mode == "stream" and prepared.stream is not None
        self._begin_preview(
            _Preview(
                packets=(lead_in, loop),
                starts=prepared.preview_starts,
                ends=prepared.preview_ends,
                watchdog_s=prepared.preview_watchdog_s,
                stream=_Stream(prepared.stream) if streamed and prepared.stream else None,
            )
        )

    def _begin_preview(self, view: _Preview) -> None:
        """Bring the beam home, enter PREVIEW and queue the first list: the lead-in, or for
        a stream its first two packets and the one ``ExecuteList``."""
        with self._guard():
            self._stop_if_busy()
            self._go_home()
            self._view = view
            self._stall_gap = None  # the stall guard watches this preview from here on
            self._long_gap_at = None
            self._enter(LinkMode.PREVIEW, _Row.PREVIEW)
            self._commands(self._preview_before)
            if view.stream is not None:
                first, fed = view.stream.plan.packets
                self._queue([first, _COMMIT, fed, _COMMIT, _EXECUTE])
            else:
                self._queue([view.packets[0], _COMMIT, _EXECUTE])

    def start_engrave(self, permit: Permit) -> None:
        """Start engraving the prepared mark job, if every check passes.

        A check that fails raises ``StartRefused`` after the controller was put in its safe
        state, with the mode IDLE and nothing sent that could emit. That includes a stall
        seen at any moment since the red dot began, up to the first command of the start
        that can emit: the first list's ``ExecuteList``, and in the ezcad dialect, since
        owner decision of 2026-11-18, the oscillator-on just before it (the owner's
        ruling 7 of 2026-11-16). A stall that comes inside that command's own transfer,
        after the board took it, is seen as soon as its reply is in: the list is stopped,
        or in ezcad not run, the stop path closes the oscillator first, and ``Stalled`` is
        raised, with the link IDLE.
        """
        self._check_thread()
        if self._mode is LinkMode.ENGRAVING:
            raise StartRefused("An engraving is already running.")
        self._require(LinkMode.IDLE, LinkMode.PREVIEW)
        with self._guard():
            self._starting = True
            try:
                self._start_engrave(permit)
            except _StallStop as stall:
                self._stop_for_stall(stall)
            finally:
                self._starting = False
                self._start_from = None

    def pump(self) -> PumpResult:
        """Move the running preview or mark job on by what can be done without waiting.

        The stall guard (interlock D1): if two of the link's transfers since the preview or
        the job began lay more than ``stall_limit_s`` apart, or the last one is that old
        now, nothing more of it starts. A list still running is stopped at once; the next
        chunk, or the next loop of the red dot, is never begun. The board is stopped by the
        normal stop path, the oscillator off first, and ``Stalled`` is raised with the link
        IDLE. If that stop fails, the link is in FAULT and the stop's error is raised."""
        self._check_thread()
        self._require(LinkMode.IDLE, LinkMode.PREVIEW, LinkMode.ENGRAVING)
        if self._mode is LinkMode.IDLE:
            return PumpResult(activity=Activity.IDLE)
        with self._guard():
            try:
                if self._mode is LinkMode.PREVIEW:
                    return self._pump_preview()
                return self._pump_engraving()
            except _StallStop as stall:
                self._stop_for_stall(stall)

    def stop(self, reason: str) -> None:
        """Stop whatever runs. From PREVIEW or ENGRAVING the exit sequence, starting with
        the oscillator-off as the very next transfer; from IDLE the safe state."""
        self._check_thread()
        self._require(LinkMode.IDLE, LinkMode.PREVIEW, LinkMode.ENGRAVING)
        _log.info("The laser link was asked to stop: %s", reason)
        self._halt()

    # Commissioning helpers. IDLE only. None of them can emit.

    def red_light(self, on: bool) -> None:
        """Switch the red pointer."""
        self._check_thread()
        self._require(LinkMode.IDLE)
        with self._guard():
            if on:
                self._command(*self._light_command)
            else:
                self._command(op.WritePort, 0)

    def run_jump_list(self, job: Any) -> None:
        """Run one list of a preview job, once. The job is verified here. The list runs by
        itself after this returns; ``poll()`` shows when it has ended and
        ``last_mark_time_s()`` how long it took.

        A job of one list (centre to centre) is run from the centre: the beam is brought
        home first unless this link's record says it rests there.

        A job of two lists (a trace: the lead-in and the loop list, since 2026-11-19): the
        link itself picks the list, and no caller can claim a position. It runs the loop
        list only when its own record says the beam rests where the verifier checked the
        loop list from, after a list that this link saw running, did not stop, and now sees
        ended. Otherwise it brings the beam home and runs the lead-in. So calling this again
        each time the list has ended traces without going back to the centre, and calling it
        after anything else starts again from the centre."""
        self._check_thread()
        self._require(LinkMode.IDLE)
        held = _hold(job)
        whole = verify.verify_preview(held, self._field, self._settings)
        with self._guard():
            index = 0
            loops_on = len(whole.list_starts) > 1 and self._rests_at == whole.list_starts[1]
            if loops_on and not self._poll().busy:
                index = 1
            else:
                self._stop_if_busy()
                self._go_home()
            if self._rests_at is None:
                raise ControllerProtocolError("The laser link lost track of the beam.")
            # The list that goes is checked from where this link believes the beam is.
            report = verify.verify_preview_list(
                held, index, self._rests_at, self._field, self._settings
            )
            (packet,) = held.chunks[index].packets
            self._jump_packet = packet
            (self._jump_start,) = report.list_starts
            (self._jump_end,) = report.list_ends
            self._row = _Row.JUMP_LIST
            try:
                self._send_now([_RESET, packet, _COMMIT, _EXECUTE])
            finally:
                self._jump_packet = self._jump_start = self._jump_end = None
                self._row = _Row.IDLE

    def start_trace(self, job: Any, *, stream: bool) -> None:
        """Commissioning: trace a preview job with no plan as the station's preview is
        traced, in PREVIEW, so that the doctor drives it with ``pump()`` and ends it with
        ``stop()`` exactly as the laser loop does. ``stream`` chooses the streamed way
        whatever ``settings.preview_mode`` says; the job must then hold the two packets of
        a stream.

        From IDLE only, and **only with no job prepared**: otherwise a prepared job could
        be engraved straight from the trace of another outline, which the red box must
        never allow (ruling 8). From a trace ``start_engrave`` finds nothing prepared and
        refuses. The job is verified here, without a plan. Nothing in it can emit."""
        self._check_thread()
        self._require(LinkMode.IDLE)
        if self._prepared is not None:
            raise ControllerError(
                "A job is prepared, so nothing else may be traced: forget the job first."
            )
        held = _hold(job)
        whole = verify.verify_preview(held, self._field, self._settings)
        if len(whole.list_starts) < 2:
            raise PlanError("A trace is a preview job of two lists; this job is one list.")
        plan = None
        if stream:
            if whole.stream_seconds is None:
                raise PlanError(
                    "This outline cannot be traced as a stream: its job holds no stream packets."
                )
            if self._settings.dialect != "ezcad":
                raise PlanError("The streamed preview is the ezcad dialect's only.")
            plan = _stream_plan(held, whole)
        (lead_in,), (loop,) = (chunk.packets for chunk in held.chunks[:2])
        watchdog_s = CHUNK_WATCHDOG_FACTOR * whole.longest_chunk_seconds + CHUNK_WATCHDOG_EXTRA_S
        self._begin_preview(
            _Preview(
                packets=(lead_in, loop),
                starts=(whole.list_starts[0], whole.list_starts[1]),
                ends=(whole.list_ends[0], whole.list_ends[1]),
                watchdog_s=watchdog_s,
                stream=_Stream(plan) if plan is not None else None,
            )
        )

    def starve_trace(self) -> None:
        """Commissioning (``doctor run-dry``): feed the running stream no more. From then on
        no continuation is due, whoever asks, and ``pump()`` only reads the status; the
        board runs through what it holds and then does what nobody has seen yet. Only for
        a stream that the board was seen running."""
        self._check_thread()
        self._require(LinkMode.PREVIEW)
        stream = None if self._view is None else self._view.stream
        if stream is None or not stream.live:
            raise ControllerError("No stream is running, so there is none to stop feeding.")
        stream.starved = True

    @property
    def stream_fed(self) -> tuple[int, float, float, float] | None:
        """Of the stream being fed, for the doctor's report: the packets committed, this
        link's clock when the list was started, and the verifier's times of the stream
        lead-in and of one continuation. None when no stream runs. No I/O."""
        stream = None if self._view is None else self._view.stream
        if stream is None or not stream.live:
            return None
        return (stream.committed, stream.started_at, stream.plan.lead_in_s, stream.plan.packet_s)

    def last_mark_time_s(self) -> float:
        """How long the controller says its last list ran, in seconds."""
        self._check_thread()
        self._require(LinkMode.IDLE)
        with self._guard():
            return self._mark_time()

    # ------------------------------------------------------------------ the one write

    def _write(self, data: bytes) -> None:
        """The only place bytes leave for the controller.

        A 12-byte command is decoded and held to the allow-list of the row in force. A
        3,072-byte list packet must be the one packet that row admits now. Anything else,
        and anything refused, raises ``InterlockError`` before a byte is written.
        """
        command: tuple[int, ...] | None = None
        ends_at: tuple[int, int] | None = None  # where the list a packet belongs to ends
        if type(data) is bytes and len(data) == COMMAND_BYTES:
            opcode, params = decode_command(data)
            command = (opcode, *params)
            self._admit_single(opcode, params)
        elif type(data) is bytes and len(data) == LIST_BYTES:
            opcode = None
            ends_at = self._admit_packet(data)
        else:
            self._refuse("something that is neither a command nor a list packet")
        self._note_transfer()
        self._last_look(command)
        if command == _OPEN:
            # From here on the oscillator may be open, whether this write gets through or
            # not: a write that fails may still have reached the board (after review).
            self._mo_open = True
        if opcode in (op.ExecuteList, op.StopExecute):
            # The record of where the beam rests is wiped before these bytes go, whether
            # the write gets through or not (as ``_mo_open`` is set before its write): a
            # write that fails may still have reached the board. Until the board is seen
            # running the new list (``_see_it_running``), nobody knows where the beam will
            # be; after a StopExecute, nobody knows where it is.
            self._rests_at = None
        stream = None if self._view is None else self._view.stream
        if stream is not None and opcode in (op.ExecuteList, op.StopExecute, op.ResetList):
            # The stream is no longer one that may be fed, whether these bytes arrive or
            # not; only the board seen running its one ExecuteList makes it so again.
            stream.live = False
        self._transport.write(data)
        if ends_at is not None:
            self._memory_ends_at = ends_at
            self._committed = False  # a packet is in memory only once SetEndOfList follows
        if opcode == op.Fiber_SetMo and command != _OPEN:
            self._mo_open = False  # only the oscillator-off is admitted in any other form
        elif opcode == op.SetEndOfList and self._cursor is not None and self._cursor.loaded:
            self._cursor.committed = True  # the chunk's last packet is in the list memory
        elif opcode == op.SetEndOfList and self._memory is _Memory.JUMPS:
            self._committed = True
            if stream is not None:
                stream.committed = stream.sent
        if opcode == op.ResetList:
            self._memory = _Memory.EMPTY
            self._memory_ends_at = None
            self._committed = False
            self._executed = False
            if self._cursor is not None:
                self._cursor.was_reset()

    def _admit_single(self, opcode: int, params: Params) -> None:
        """Raise ``InterlockError`` unless the row in force admits this single command.
        Admitting ``ExecuteList`` or an arming command also spends its allowance."""
        rule = _RULES[self._row]
        kind = op.classify(opcode, params)
        command = (opcode, *params)
        cursor = self._cursor
        if rule.opening and cursor is not None and cursor.opened and opcode != op.ExecuteList:
            # The oscillator rule: right after a chunk's oscillator-on, nothing but that
            # chunk's ExecuteList. (A failure in between goes to the exit row, whose first
            # transfer closes the oscillator.)
            admitted = False
        elif command == _OPEN:
            # The one single command that can emit which this link sends: the ezcad dialect's
            # oscillator-on, under the oscillator rule (owner decision of 2026-11-18).
            admitted = rule.opening and self._may_open()
        elif kind.never or kind.is_list or kind.emission_capable:
            # Every other single command that can emit is refused in every mode: Fiber_SetMo
            # with any other non-zero word too, whatever the row.
            admitted = False
        elif rule.exit_only:
            admitted = command in _EXIT_COMMANDS
        elif command == _PORT_BIT_0:
            admitted = rule.arming and self._may_arm()
        elif command == self._light_command:
            admitted = rule.light
        else:
            admitted = (
                (rule.always and kind.single_always)
                or (rule.init and kind.single_init)
                or (rule.list_control and kind.single_list_control)
            )
        if admitted and opcode == op.ResetList and rule.opening and self._mo_open:
            # The oscillator rule: once a chunk has ended, its oscillator-off comes before
            # anything of the next chunk. No chunk is begun with the oscillator open.
            admitted = False
        if admitted and opcode == op.ExecuteList:
            admitted = params == _ZEROS and self._may_execute()
        if not admitted:
            self._refuse(f"{kind.name} with {params}")

    def _may_open(self) -> bool:
        """The oscillator rule (owner decision of 2026-11-18): the dialect's oscillator-on
        (``_CHUNK_OPEN``; the ezcad dialect's ``Fiber_SetMo(1)``) is admitted once for each
        chunk, and only when the whole chunk is in the board, has not been run, and this
        link's own record says the oscillator is closed. ``_start_chunk`` sends it after every
        check, as the last write before the chunk's ``ExecuteList``; from then on only that
        ``ExecuteList`` is admitted (``_admit_single``).

        And (after review, 2026-11-18) only when the last status read, the poll just before
        it, showed no list running: a board that is busy then runs a list nobody started."""
        cursor = self._cursor
        if not self._chunk_open or cursor is None or not cursor.loaded or cursor.opened:
            return False
        if not cursor.committed or self._mo_open:
            # The chunk's last packet must be committed too: written but not committed, it
            # is not yet in the board's list memory (the confirmation of 2026-11-18).
            return False
        if not self._fresh or self._busy():
            return False
        cursor.opened = True
        return True

    def _may_arm(self) -> bool:
        """The galvoplotter dialect's ``WritePort(bit 0)`` is admitted once for each chunk,
        and only when the whole chunk is in the board and has not been started."""
        cursor = self._cursor
        if cursor is None or not cursor.loaded or cursor.armed or not self._chunk_arm:
            return False
        cursor.armed = True
        return True

    def _may_execute(self) -> bool:
        """``ExecuteList`` runs only what this link loaded: in ENGRAVING a whole chunk,
        once, and in a dialect whose host opens the oscillator only right after that chunk's
        oscillator-on; anywhere else a memory this link reset and then gave a packet that
        cannot emit."""
        if self._row is _Row.ENGRAVING:
            cursor = self._cursor
            if cursor is None or not cursor.loaded or not cursor.committed:
                return False
            if self._chunk_open and not cursor.opened:
                return False
            cursor.executed()
            return True
        # Anywhere else: a memory this link reset and gave a packet that cannot emit, with
        # that packet committed, and once only for each reset (2026-11-20, for every list:
        # a second ExecuteList into a running list is something EZCAD2 never sent).
        if self._memory is not _Memory.JUMPS or not self._committed or self._executed:
            return False
        stream = None if self._view is None else self._view.stream
        if self._row is _Row.PREVIEW and stream is not None:
            # A stream is started with exactly its first two packets written and committed.
            if stream.executed or stream.sent != 2 or stream.committed != 2:
                return False
            stream.executed = True
        self._executed = True
        return True

    def _admit_packet(self, packet: bytes) -> tuple[int, int] | None:
        """Raise ``InterlockError`` unless this is the one list packet that may go now.
        Returns where, by the verifier, its list leaves the beam (None: not known)."""
        due = self._packet_due()
        source = _RULES[self._row].packets
        same = packet == due if source is _Packets.HARMLESS else packet is due
        if due is None or not same:
            self._refuse("a list packet that is not the one due")
        if source is _Packets.MARK and self._cursor is not None:
            self._memory = _Memory.MARKS
            self._cursor.wrote()
            return _HOME  # every mark chunk ends with a jump to the centre
        self._memory = _Memory.JUMPS
        if source is _Packets.HARMLESS:
            return _HOME
        if source is _Packets.PREVIEW and self._view is not None and self._view.stream:
            stream = self._view.stream
            stream.sent += 1
            return stream.plan.end  # every packet of a stream ends on that point
        if source is _Packets.PREVIEW and self._view is not None:
            view = self._view
            end = view.ends[view.index()]
            view.written += 1
            return end
        if source is _Packets.JUMP_LIST:
            return self._jump_end
        return None

    def _packet_due(self) -> bytes | None:
        """The one list packet the row in force admits now, or None."""
        source = _RULES[self._row].packets
        if source is _Packets.MARK:
            cursor = self._cursor
            if cursor is None:
                return None
            if cursor.packet == 0 and (self._memory is not _Memory.EMPTY or self._busy()):
                # A chunk starts in an empty memory, never behind another list, and only
                # once the controller no longer shows the chunk before it running.
                return None
            if cursor.chunk == 0 and cursor.packet == 0 and not self._beam_rests_at(_HOME):
                # An engraving's first chunk begins at the centre, and goes only when this
                # link's own record says the beam rests there (added 2026-11-19, after
                # review). ``start_engrave`` brings it there with ``_go_home``; this holds
                # the mark path to it whatever was or was not called before. Refused here,
                # the chunk gets no oscillator-on and no ExecuteList: nothing can emit.
                return None
            return cursor.due()
        if source is _Packets.PREVIEW and self._view is not None and self._view.stream:
            # A streamed preview has a rule of its own, and only its continuation is let
            # off "one packet for each ResetList" just below.
            return self._stream_packet_due(self._view.stream)
        if self._memory is not _Memory.EMPTY:
            return None  # one packet for each ResetList
        if source is _Packets.HARMLESS:
            return self._harmless  # its jump home relies on no position
        if source is _Packets.PREVIEW:
            view = self._view
            if view is None:
                return None
            index = view.index()
            # The lead-in only with the beam at the centre; the loop list only with the
            # beam where the verifier checked it from, after a list that ran to its own
            # end (``_rests_at`` says nothing else).
            return view.packets[index] if self._beam_rests_at(view.starts[index]) else None
        if source is _Packets.JUMP_LIST:
            start = self._jump_start
            if start is None or not self._beam_rests_at(start):
                return None
            return self._jump_packet
        return None

    def _stream_packet_due(self, stream: _Stream) -> bytes | None:
        """The one packet of a streamed preview that may go now, or None (2026-11-20).

        * The stream lead-in: into a memory this link reset and has written nothing to
          since, with the beam on record at the centre and no list running, as the
          lead-in of two lists.
        * The first continuation: only after the stream lead-in and its ``SetEndOfList``,
          before the stream's ``ExecuteList``, with no list running.
        * **Each later continuation, into the running list.** Only into the list this link
          started with that one ``ExecuteList`` and saw running, with no ``StopExecute``,
          ``ResetList`` or ``ExecuteList`` written since (``live``); only once the packet
          before it has been committed; only when the last reply, read in this very call,
          shows BUSY and READY; only with the record of the beam still saying the point
          every packet of the stream ends on; only while fewer than ``STREAM_QUEUE``
          packets wait behind the one being traced, by this link's clock; and never after
          ``starve_trace()``.

        "One packet for each ``ResetList``" (``_packet_due``) does not hold for a
        stream: the first continuation is already the second packet after the reset, and
        every later one follows it. The last case alone, and no other packet of any list,
        is exempt from two more checks: "no packet of a preview while the board shows a
        list running" (``_check_nothing_runs``; the stream lead-in and the first
        continuation are still held to it) and "the record of the beam counts only with
        no list running" (``_beam_rests_at``). The row is PREVIEW, so no continuation can
        go in ENGRAVING or anywhere else."""
        lead_in, continuation = stream.plan.packets
        if stream.starved:
            return None
        if not stream.executed:
            if stream.sent == 0:
                clean = self._memory is _Memory.EMPTY
                return lead_in if clean and self._beam_rests_at(_HOME) else None
            waiting = self._memory is _Memory.JUMPS and stream.committed == 1
            if stream.sent == 1 and waiting and not self._busy():
                return continuation
            return None
        fed = (
            stream.live
            and stream.committed == stream.sent
            and self._fresh
            and self._busy()
            and self._ready()
            and self._rests_at == stream.plan.end
            and stream.queued(self._clock()) < STREAM_QUEUE
        )
        return continuation if fed else None

    def _beam_rests_at(self, position: tuple[int, int]) -> bool:
        """Whether this link's record says the beam rests at ``position``: the list last
        seen running ends there by the verifier, nothing stopped it and no list was started
        since, and the last reply shows no list running. Nothing is asked of the board's
        own idea of its position."""
        return self._rests_at is not None and self._rests_at == position and not self._busy()

    def _refuse(self, what: str) -> NoReturn:
        _log.critical("SafeLink refused to send %s while in the row %r.", what, self._row.value)
        raise InterlockError(
            f"The laser link refused to send {what}: not allowed while {self._row.value}."
        )

    # ------------------------------------------------------------- commands and replies

    def _command(self, opcode: int, *params: int) -> Reply:
        """Send one single command and read its reply. The reply's status is kept."""
        self._write(encode_command(opcode, *params))
        words = decode_reply(self._transport.read())
        if words == _ALL_ONES:
            raise ControllerProtocolError("The laser controller answered with all ones.")
        self._status = words[3]
        self._fresh = True
        if opcode == op.GetMarkTime:
            self._last_mark_s = _mark_seconds(words)
        if opcode == op.ResetList and self._busy() and self._row is not _Row.EXIT:
            # Outside the exit sequence every reset follows a list seen to have ended. A
            # list running now was started by the board itself (its ReMark input, the
            # head's Mark button). That is not a bug in this station (InterlockError); the
            # controller did what nobody asked. (The exit sequence resets right after its
            # StopExecute, and whoever ran it waits for the board to stop being busy.)
            raise ControllerProtocolError(
                "The laser controller is running a list that this station did not start."
            )
        if opcode == op.ExecuteList:
            self._see_it_running()
            stream = None if self._view is None else self._view.stream
            if stream is not None and stream.executed and self._row is _Row.PREVIEW:
                # The board runs the stream. Its packets count as traced from the moment
                # BUSY was first seen (changed after review, 2026-11-20; it was the moment
                # the reply was in): from then on the list certainly runs, so nothing is
                # counted as traced, and the gate is told "once round", before it can be.
                # On this B4 BUSY is in the ExecuteList reply itself, and then the two
                # moments are one.
                stream.live = True
                stream.started_at = self._clock()
        return words

    def _see_it_running(self) -> None:
        """After ``ExecuteList``: the board must show BUSY in its reply, or in one of
        ``RUN_SEEN_READS`` status reads a millisecond apart (lmc D2). Otherwise the list
        was not seen running (the board did not start it, or it ended before the link
        looked), which is a protocol error: whoever sent it faults, and the list is never
        counted as run. A list seen running that is not stopped leaves the beam where
        the verifier says its last jump goes (``_rests_at``): the centre for the harmless
        list, every mark chunk and every jump list of one chunk; the outline's first point
        for the two lists of a preview."""
        for _ in range(RUN_SEEN_READS):
            if self._busy():
                break
            self._sleep(WAIT_STEP_S)
            self._poll()
        if not self._busy():
            raise ControllerProtocolError(
                "The laser controller was not seen running the list it was given."
            )
        self._rests_at = self._memory_ends_at

    def _commands(self, commands: Sequence[Sequence[int]]) -> None:
        for command in commands:
            if command[0] in _NO_REPLY:
                self._write(encode_command(*command))
            else:
                self._command(*command)

    def _poll(self) -> PortSample:
        """One ``ReadPort``. Every sample is kept for ``drain_samples()``."""
        reply = self._command(op.ReadPort)
        sample = PortSample(
            inputs=reply[1], ready=self._ready(), busy=self._busy(), at=self._clock()
        )
        self._samples.append(sample)
        last, self._last_reading_at = self._last_reading_at, sample.at
        if last is not None and self._watched() and sample.at - last > self.start_gap_limit_s:
            self._long_gap_at = sample.at  # the pedal monitor would call this silence LOST
            self._long_gap_s = sample.at - last
        return sample

    def _ready(self) -> bool:
        return bool(self._status & STATUS_READY)

    def _busy(self) -> bool:
        return bool(self._status & STATUS_BUSY)

    def _mark_time(self) -> float:
        self._command(op.GetMarkTime, dialect.GET_MARK_TIME_ARGUMENT)
        return self._last_mark_s

    def _stop_if_busy(self) -> None:
        """Before memory is reset from IDLE: stop a list that still runs there (the harmless
        list, or a commissioning jump list), so that no list is reset while it runs."""
        if self._poll().busy:
            self._stop_list()

    def _stop_list(self) -> None:
        """``StopExecute``, and the controller must then stop showing busy. On the recorded
        board its own reply already does; a board that needs a moment gets a short one."""
        self._command(op.StopExecute)
        if self._busy():
            self._wait_idle(STOP_IDLE_WAIT_S)

    def _send_now(self, steps: Sequence[Step]) -> None:
        """Send steps in order, waiting briefly for READY before each list packet."""
        for step in steps:
            if step is _START:
                self._start_chunk()
            elif isinstance(step, bytes):
                self._wait_ready()
                if self._row is _Row.JUMP_LIST or self._first_mark_packet_is_next():
                    self._check_nothing_runs()
                self._write(step)
            else:
                self._commands((step,))

    def _first_mark_packet_is_next(self) -> bool:
        """Whether the next list packet is the first of an engraving's first chunk: the one
        packet of a mark job that the allow-list holds to the beam's record."""
        cursor = self._cursor
        return (
            self._row is _Row.ENGRAVING
            and cursor is not None
            and cursor.chunk == 0
            and cursor.packet == 0
            and not cursor.loaded
        )

    def _check_nothing_runs(self) -> None:
        """Before a packet of a preview or of a jump list goes, or the first packet of an
        engraving's first chunk (2026-11-19), with no list of this link's running: a board
        that shows BUSY now runs a list nobody started (its ReMark input, the head's Mark
        button), or answers nonsense. That is the board's doing, a
        ``ControllerProtocolError`` and a fault, as for a ``ResetList`` answered BUSY. The
        allow-list would refuse the packet too (``_beam_rests_at``: nobody knows where the
        beam of a running list is), but with ``InterlockError``, which is kept for a bug or
        an attack."""
        if self._busy():
            raise ControllerProtocolError(
                "The laser controller is running a list that this station did not start."
            )

    def _go_home(self) -> None:
        """Bring the beam to the centre of the field, where every list of ours says it
        begins: run the harmless list, whose jump home relies on no position, and wait for
        it to end. Left out only when the list that was started last ends at the centre, was
        seen running, has not been stopped, and has ended (lmc D2, D3). A preview's lists
        end on the outline, so after a preview, whether it was stopped or its list ended,
        the harmless list always runs."""
        if self._rests_at == _HOME and not self._poll().busy:
            return
        row = self._row
        self._row = _Row.HARMLESS
        try:
            self._send_now(self._harmless_list)
            self._wait_idle(STOP_IDLE_WAIT_S)
        finally:
            self._row = row

    def _wait_ready(self) -> None:
        deadline = self._clock() + READY_WAIT_S
        while not self._ready():
            # At the deadline the status is read once more before the board is blamed: a
            # pause of this host after the last reply must not count against the board.
            if self._clock() >= deadline and not self._poll().ready:
                raise ControllerTimeout("The laser controller did not become ready for a list.")
            if self._ready():
                return
            self._sleep(WAIT_STEP_S)
            self._poll()

    def _wait_idle(self, wait_s: float) -> None:
        """Wait, for at most ``wait_s``, until the board no longer shows BUSY. At the deadline
        the status is read once more before the board is said to have stayed busy: a single
        pause of this host (a garbage collection, a slow card) between a reply and the look
        at the clock is not the board's, and used to end in a needless fault."""
        deadline = self._clock() + wait_s
        while self._poll().busy:
            if self._clock() >= deadline:
                if not self._poll().busy:
                    return
                raise ControllerTimeout("The laser controller stayed busy after it was stopped.")
            self._sleep(WAIT_STEP_S)

    # ------------------------------------------------------------------------ open

    def _ask_who(self) -> ControllerInfo:
        """Identify the controller, and refuse one that is not ours."""
        serial: Reply | None = None
        version: Reply | None = None
        for command in self._identify:
            reply = self._command(*command)
            if command[0] == op.GetSerialNo:
                serial = reply
                wanted = self._settings.board_serial
                # Word 3 is the status word, which changes from moment to moment.
                if wanted is not None and tuple(wanted[:3]) != reply[:3]:
                    raise ControllerError(
                        "The controller on USB has another serial number than this station's."
                    )
            elif command[0] == op.GetVersion:
                version = reply
        if serial is None or version is None:
            raise ControllerProtocolError("The controller was not asked who it is.")
        return ControllerInfo(
            serial_words=serial,
            version_words=version,
            simulated=not isinstance(self._transport, UsbTransport),
        )

    # ---------------------------------------------------------------------- engrave

    def _start_engrave(self, permit: Permit) -> None:
        prepared = self._prepared
        if prepared is None:
            self._refuse_start("No job has been prepared, so there is nothing to engrave.")
        job = prepared.mark
        if _digest(job) != job.digest:
            self._prepared = None
            self._refuse_start("The prepared job no longer matches its digest.")

        # 0. No stall since the red dot began (the owner's ruling 7 of 2026-11-16). A stall
        # seen while it ran is remembered (``_stall_gap``), also by a link that stopped it for
        # that stall and is IDLE now; from here on every transfer of the start is watched as
        # well, and a last transfer that old now is one too. An IDLE link was watching nothing,
        # so for it the watch begins with this call.
        if self._mode is not LinkMode.PREVIEW:
            self._last_transfer_at = self._last_reading_at = None
        if self._stalled():
            self._refuse_start(STALLED_BEFORE_START)

        # 1. The permit is fresh. Its age counts from the release that issued it.
        if not isinstance(permit, Permit):
            self._refuse_start("What was handed over is not a permit.")
        try:
            age = self._clock() - permit.issued_at
        except TypeError:
            self._refuse_start("The permit carries no time.")
        if not 0 <= age <= PERMIT_MAX_AGE_S:  # also refuses NaN and a time in the future
            self._refuse_start(
                "The permit is not fresh: too little of its half second is left to start in."
            )

        # 1b. No gap above the start's own limit since the release, in the transfers or the
        # readings (the verifiers' start attack D1 of 2026-11-17): the pedal monitor would
        # call it LOST and end the job once started. Watched again before the first list.
        self._start_from = permit.issued_at
        if self._gap_since_the_release():
            self._refuse_start(STALLED_BEFORE_START)

        # 2. The foot has lifted, by this link's own reading of the controller (the owner's
        # decision of 2026-11-16: the laser fires on the release after a completed hold).
        self._check_pedal()

        # 3. The gate redeems the permit for this job's bytes.
        if permit.job_digest != job.digest:
            self._refuse_start("The permit is for another job.")
        try:
            redeemed = self._redeem(permit, job.digest, self._clock())
        except Exception as error:
            self._refuse_start("The pedal gate could not be asked about the permit.", error)
        if redeemed is not True:
            self._refuse_start("The pedal gate refused the permit.")

        # 4. Go: the beam home, the red dot out and the first chunk started, a few
        # transfers apart. The first chunk begins at the centre. A preview's lists end on
        # the outline, and the StopExecute below wipes the record of where the beam rests
        # in any case, so from a preview the harmless list always runs here.
        if self._mode is LinkMode.PREVIEW or self._busy():
            self._stop_list()
        self._go_home()
        self._commands(self._before_first_chunk)
        run = self._begin_job(prepared)
        run.start_by = permit.issued_at + FIRST_LIGHT_S - prepared.lead_in_s
        self._send_now(self._chunk_steps(run.chunks[0]))
        run.step = _Step.RUNNING
        run.started_at = self._clock()

    def _check_pedal(self) -> None:
        """One ``ReadPort``: refuse the start unless the pedal bit reads released and, where
        the rest pattern of the inputs is known, no other input of the pedal check mask
        has moved from it. An unset pedal means no (``_pedal_refusal``).

        Flipped for the owner's decision of 2026-11-16: the laser fires on the release after
        a completed hold, so the pedal must read released; a lasting short, or a foot still
        down, is refused here whatever the gate said.

        A moved input is refused with a sentence of its own that names it (interlock D4):
        the pedal monitor reads with the same mask, so the place to look is the laser, not
        the pedal."""
        sentence = self._pedal_refusal()
        if sentence is not None:
            self._refuse_start(sentence)

    def _pedal_refusal(self) -> str | None:
        """One ``ReadPort`` (none for an unset pedal): why the start may not go on, or None.
        The pedal reads pressed, or another input of the pedal check mask has left its rest
        value."""
        bit, level = self._settings.pedal_bit, self._settings.pedal_pressed_level
        if bit is None or level is None:
            return PEDAL_NOT_SET_UP
        inputs = self._poll().inputs
        rest = self._settings.idle_input_word
        if rest is not None:
            moved = (inputs ^ rest) & self._pedal_mask & ~(1 << bit) & ALL_INPUTS
            if moved:
                return _moved_inputs(moved)
        if (inputs >> bit) & 1 == level:
            return PEDAL_STILL_PRESSED
        return None

    def _refuse_start(self, sentence: str, cause: BaseException | None = None) -> NoReturn:
        """Put the controller in its safe state, as ``stop()`` does, and refuse the start."""
        _log.warning("Engraving was not started: %s", sentence)
        self._halt()
        raise StartRefused(sentence) from cause

    def _begin_job(self, prepared: _Prepared) -> _Run:
        """The only way into ENGRAVING. The prepared jobs are given up here, so that a
        started job cannot be started again."""
        chunks = tuple(chunk.packets for chunk in prepared.mark.chunks)
        self._prepared = None
        self._view = None
        self._queue(())
        self._cursor = _Cursor(chunks)
        self._run = _Run(chunks=chunks, watchdog_s=prepared.chunk_watchdog_s, unstarted=prepared)
        # The stall guard keeps what it saw since the red dot began: a stall then refuses
        # this start (ruling 7). It was cleared here, which let a stall inside the start go.
        self._enter(LinkMode.ENGRAVING, _Row.ENGRAVING)
        return self._run

    def _chunk_steps(self, packets: tuple[bytes, ...]) -> list[Step]:
        """One chunk: reset, each packet and its commit, then its start."""
        steps: list[Step] = [_RESET]
        for packet in packets:
            steps += [packet, _COMMIT]
        return [*steps, _START]

    def _start_chunk(self) -> None:
        """Start the chunk that is wholly in the board: what arms it (nothing that can
        emit), the checks, the oscillator-on in the ezcad dialect, then ``ExecuteList``.

        A job's first chunk is not started at all once it is too late for its first mark
        to come within ``FIRST_LIGHT_S`` of the permit. A later chunk is not started at all
        once the station has stalled since the job began (``_check_stall``), checked before
        what arms it, again before the oscillator-on, and again as the very last thing
        before its ``ExecuteList``.

        The oscillator rule (owner decision of 2026-11-18): in the ezcad dialect
        ``Fiber_SetMo(1)`` goes out after every check, as the very last write before
        ``ExecuteList``. ``_write`` takes the stall guard's last look as its bytes go: up to
        there a stall refuses a start with nothing sent that can emit. A stall after the
        board took it (inside its own transfer) runs no list: ``_StallStop``, whose stop
        closes the oscillator as its first transfer.
        """
        run = self._run
        if run is None:
            raise ControllerProtocolError("The laser link lost track of its job.")
        later = run.finished > 0
        self._check_stall_before_a_chunk(later)
        self._commands(self._chunk_arm)
        if not later:
            # The pedal once more, as the last reading before the first list (the verifiers'
            # start attack D3 of 2026-11-17): the start's first reading came 50 to 70 ms
            # earlier, and a press or a moved input in between started the job, which was then
            # stopped and the blank scrapped. Read before the stall check below, so that a
            # stall inside this reading is caught too.
            sentence = self._pedal_refusal()
            if sentence is not None:
                self._refuse_start_giving_back(sentence)
        else:
            # One reading of the inputs before a later chunk's ExecuteList, for the pedal
            # monitor (the verifiers' defect D1 of 2026-11-17): a chunk's start reads nothing
            # else, and at 3 ms a transfer it left 43 ms without a reading, three times in half
            # a second with short chunks, which the monitor rightly calls SLOW. Read before the
            # stall check below, so that a stall inside this reading is caught too. It refuses
            # nothing: a press in it reaches the pedal gate, which stops the job.
            self._poll()
        # A stall first: it is the gentler answer (a refused start, not a fault), and the
        # first-light rule below reads the same clock just before ExecuteList.
        self._check_stall_before_a_chunk(later)
        self._check_first_light(run)
        if self._chunk_open:
            if self._busy():
                # The reading just above shows a list running, and this link started none:
                # the board started the chunk by itself (its ReMark input, the head's Mark
                # button). No oscillator-on for it (after review, 2026-11-18): a fault, whose
                # exit sequence closes the oscillator and stops the list.
                raise ControllerProtocolError(
                    "The laser controller is running a list that this station did not start."
                )
            # The oscillator rule: the oscillator-on, the last write before ExecuteList.
            # ``run.unstarted`` is let go in ``_write`` as these bytes go, once the stall
            # guard's last look has passed (start attack D4 of 2026-11-17): from here on
            # something that can emit has gone out.
            self._commands(self._chunk_open)
            # A stall inside that transfer runs no list; then first light once more.
            self._stop_if_stalled(first=not later)
            self._check_first_light(run)
        run.start_by = None
        # In galvoplotter ``run.unstarted`` is let go in ``_write``, once its last look at
        # the clock as the ExecuteList's bytes are about to leave has passed.
        self._command(*_EXECUTE)
        # Look at the clock once more as soon as the reply is in: a stall that began inside
        # this transfer, after the board took it, cannot be prevented from the host, but the
        # list is then stopped at once rather than one turn later. For the first list, a gap
        # over the start's own limit is such a stall too (start attack D1 of 2026-11-17): the
        # pedal monitor would call it LOST and end the job a turn later, after more marks.
        self._check_stall()
        if not later and self._gap_since_the_release():
            raise _StallStop(self._long_gap_s)

    def _check_first_light(self, run: _Run) -> None:
        """A job's first chunk is not run once it is too late for its first mark to come
        within ``FIRST_LIGHT_S`` of the permit: ``ControllerTimeout``, a fault, whose exit
        sequence closes the oscillator first."""
        if run.start_by is not None and self._clock() > run.start_by:
            raise ControllerTimeout(
                "The first list could not be started within half a second of the pedal "
                "release, so the engraving was not started."
            )

    def _stop_if_stalled(self, *, first: bool) -> None:
        """The oscillator rule's stall checks, around a chunk's oscillator-on: a stall since
        the job (or, for the first chunk, the red dot) began, or for the first chunk of a
        start a gap over the start's limit since the release, sends nothing more of the
        chunk. ``_StallStop``: the stop path closes the oscillator as its first transfer, and
        ``Stalled`` follows, from ``start_engrave`` as from ``pump()``.

        Taken after a chunk's oscillator-on (in ``_start_chunk``, so that a stall comes
        before the first-light rule), as its ``ExecuteList``'s bytes are about to go, and,
        for a later chunk, as the oscillator-on's own bytes are about to go (``_last_look``;
        after review, 2026-11-18). A first chunk's oscillator-on has its own look, which
        refuses the start: nothing that can emit has gone out by then."""
        if self._stalled():
            raise _StallStop(self._stall_gap or 0.0)
        if first and self._gap_since_the_release():
            raise _StallStop(self._long_gap_s)

    def _check_stall_before_a_chunk(self, later: bool) -> None:
        """Before a chunk's arming and again before its ``ExecuteList``: a later chunk is not
        begun after a stall (``_StallStop``; ``pump()`` stops); the first is not begun after
        a stall seen since the red dot began, and the start is refused, with nothing run
        that could emit (the owner's ruling 7 of 2026-11-16). The prepared jobs are then
        given back: nothing of the job ran, so a new tap, hold and release may start it."""
        if later:
            self._check_stall()
        elif self._stalled() or self._gap_since_the_release():
            self._refuse_start_giving_back(STALLED_BEFORE_START)

    def _refuse_start_giving_back(self, sentence: str) -> NoReturn:
        """Refuse a start whose first list has not been run, and give the prepared jobs back:
        nothing of the job ran, so a new tap, hold and release may start it."""
        run = self._run
        if run is not None and run.unstarted is not None:
            self._prepared = run.unstarted
        self._refuse_start(sentence)

    def _last_look(self, command: tuple[int, ...] | None) -> None:
        """The stall guard's last look at the clock in ``_write``, as the bytes of a command
        that begins a chunk's run are about to go (the verifiers' start attack D4 of
        2026-11-17, extended for the oscillator rule of 2026-11-18).

        * The start's first command that can emit (the oscillator-on in the ezcad dialect,
          the first ``ExecuteList`` in galvoplotter), inside ``start_engrave``, with the job
          not yet let go: a stall since the red dot began, or a gap over the start's limit
          since the release, refuses the start with nothing sent that can emit, and gives
          the job back. Only from here on may anything of the job have gone out, so only
          now is it let go.
        * A later chunk's oscillator-on (ezcad; added after review, 2026-11-18): a stall
          since the job began sends no oscillator-on. ``_StallStop`` takes the stop path.
        * An ``ExecuteList`` right after the oscillator-on (ezcad, every chunk): a stall since
          then, inside the oscillator-on's own transfer, runs no list. ``_StallStop`` takes
          the stop path, whose first transfer closes the oscillator."""
        run = self._run
        if command is None or run is None or self._row is not _Row.ENGRAVING:
            return
        first = run.finished == 0
        if self._starting and first and run.unstarted is not None:
            opens = command == _OPEN
            if opens or (command[0] == op.ExecuteList and not self._chunk_open):
                if self._stalled() or self._gap_since_the_release():
                    self._refuse_start_giving_back(STALLED_BEFORE_START)
                run.unstarted = None
            return
        if command == _OPEN or (command[0] == op.ExecuteList and self._chunk_open):
            self._stop_if_stalled(first=self._starting and first)

    # ------------------------------------------------------------------------ pump

    def _queue(self, steps: Sequence[Step]) -> None:
        self._pending = deque(steps)
        self._waiting_since = None

    def _send_pending(self) -> bool:
        """Send the queued steps in order, as far as that goes without waiting: a list
        packet only while the controller shows READY, and at most four of them. Returns
        True when nothing is left.

        Each step that begins a list (a later chunk of the job, or a loop of the red dot) is
        sent only if the station has not stalled since the job or the preview began,
        checked as the last thing before it goes out (``_check_stall``; a chunk's start does
        its own). What follows the job's last chunk is not held back: it begins nothing, and
        it writes the harmless list over the chunk."""
        run = self._run
        guarded = self._mode is LinkMode.PREVIEW or (
            run is not None and run.step is _Step.UPLOADING
        )
        packets = 0
        while self._pending:
            step = self._pending[0]
            if step is _START:
                self._start_chunk()
            elif isinstance(step, bytes):
                if packets == PACKETS_PER_PUMP:
                    return False
                # READY must have been read in this very call: any time may have passed
                # since the call before.
                if not self._fresh or not self._ready():
                    self._poll()
                if not self._ready():
                    self._watch_ready()
                    return False
                self._waiting_since = None
                if guarded:
                    self._check_stall()
                if self._mode is LinkMode.PREVIEW:
                    self._check_nothing_runs()  # the list before was seen to end
                self._write(step)
                packets += 1
            else:
                if guarded:
                    self._check_stall()
                self._commands((step,))
                if guarded and step == _EXECUTE:
                    self._check_stall()  # once more as soon as a loop's reply is in
            self._pending.popleft()
        return True

    def _watch_ready(self) -> None:
        now = self._clock()
        if self._waiting_since is None:
            self._waiting_since = now
        elif now - self._waiting_since > READY_WATCHDOG_S:
            raise ControllerTimeout(
                "The laser controller was not ready for the next list for over 2 seconds."
            )

    def _watch_busy(self, started_at: float, limit_s: float) -> None:
        if self._clock() - started_at > limit_s:
            raise ControllerTimeout(
                "The laser controller stayed busy long after its list should have ended."
            )

    def _pump_preview(self) -> PumpResult:
        view = self._view
        if view is None:
            raise ControllerProtocolError("The laser link lost track of its preview.")
        if view.stream is not None:
            return self._pump_stream(view, view.stream)
        if view.running:
            if self._poll().busy:
                self._check_stall()  # after a stall the red dot goes out at once
                self._watch_busy(view.started_at, view.watchdog_s)
                return PumpResult(activity=Activity.PREVIEWING, loops=view.loops)
            # The list has run to its own end, so the beam rests where it ends: on the
            # outline's first point. One loop more: the loop list, which begins there, from
            # a clean memory. (``_packet_due`` holds it to that position.)
            view.loops += 1
            view.running = False
            self._queue([_RESET, view.packets[view.index()], _COMMIT, _EXECUTE])
        if self._send_pending():
            view.running = True
            view.started_at = self._clock()
        return PumpResult(activity=Activity.PREVIEWING, loops=view.loops)

    def _pump_stream(self, view: _Preview, stream: _Stream) -> PumpResult:
        """One turn of a streamed preview (2026-11-20; the contract's "The streamed
        preview").

        Until the list runs: the stream lead-in, its commit, one continuation, its commit
        and the one ``ExecuteList``, each packet only on READY, as any list is uploaded.

        Then, each turn: one status read; the stall guard, before anything is fed (a host
        that wakes after a stall stops the preview and feeds nothing); and if the board
        shows BUSY and READY and fewer than two packets wait behind the one being traced
        by this link's clock, one continuation and, straight after it, its
        ``SetEndOfList``. At most one packet a turn.

        The per-list watchdog does not apply: this list does not end by itself. What
        watches a stream is the stall guard, the READY watchdog while a packet is due,
        and ``_stream_fell`` for a board that is seen not busy. Nothing checks that the
        board is using what it is fed: a board stuck at BUSY and READY is fed one packet
        for each packet's time until the preview ends, which is bounded and red only."""
        if not stream.executed:
            self._send_pending()
            return PumpResult(activity=Activity.PREVIEWING, loops=view.loops)
        sample = self._poll()
        self._check_stall()
        if not sample.busy:
            self._stream_fell(view)
            return PumpResult(activity=Activity.PREVIEWING, loops=view.loops)
        now = self._clock()
        view.loops = max(view.loops, stream.loops(now))
        due = not stream.starved and stream.queued(now) < STREAM_QUEUE
        if due and sample.ready:
            self._waiting_since = None
            self._write(stream.plan.packets[1])
            self._commands((_COMMIT,))  # straight after its packet, with nothing between
        elif due:
            self._watch_ready()
        else:
            self._waiting_since = None
        return PumpResult(activity=Activity.PREVIEWING, loops=view.loops)

    def _stream_fell(self, view: _Preview) -> None:
        """The board was seen not busy while a stream was being fed: the fed list ended,
        which nobody has seen a board do and no test on the machine has shown where it
        leaves the beam. So nothing is taken from it. The ordinary stop, exactly as A12
        shows EZCAD2 end a trace: ``StopExecute`` (routine on a board that is not busy),
        the wait for not-busy, ``ResetList`` and the harmless list, after which the record
        of the beam is the harmless list's, the centre. Then the rest of this preview as
        two lists, from the lead-in; no second stream in the same preview. One warning in
        the log. ``loops`` goes on from where it was."""
        _log.warning(
            "The red box's fed list was seen to have ended. The beam is brought home and the "
            "outline goes on as two lists for the rest of this preview."
        )
        self._stop_list()
        view.stream = None
        view.written = 0
        view.running = False
        self._queue(())
        self._go_home()
        self._commands(self._preview_before)
        self._queue([view.packets[0], _COMMIT, _EXECUTE])

    def _pump_engraving(self) -> PumpResult:
        run = self._run
        if run is None:
            raise ControllerProtocolError("The laser link lost track of its job.")
        if run.step is _Step.RUNNING:
            busy = self._poll().busy
            if busy and self._stalled():
                # A chunk still running after a stall is stopped at once. The reply above may
                # have waited through the stall, so the board is asked again first: a chunk
                # that ended meanwhile ended whole, and the job goes on as below.
                busy = self._poll().busy
                if busy:
                    self._check_stall()
            if busy:
                self._watch_busy(run.started_at, run.watchdog_s)
                return self._marking(run)
            self._chunk_ended(run)
        if not self._send_pending():
            return self._marking(run)
        if run.step is _Step.CLOSING:
            self._run = None
            self._cursor = None
            self._enter(LinkMode.IDLE, _Row.IDLE)
            return PumpResult(
                activity=Activity.MARKING,
                finished=True,
                progress=1.0,
                mark_seconds=run.mark_seconds + self._last_mark_s,
            )
        run.step = _Step.RUNNING
        run.started_at = self._clock()
        return self._marking(run)

    def _chunk_ended(self, run: _Run) -> None:
        """A chunk has run to its end and the controller is not busy. Only now is the next
        chunk begun, or, after the last, the harmless list written over it: the first thing
        after the oscillator-off, before anything else that can fail."""
        run.finished += 1
        if run.finished < len(run.chunks):
            self._commands(self._chunk_after)
            run.mark_seconds += self._mark_time()
            self._queue(self._chunk_steps(run.chunks[run.finished]))
            run.step = _Step.UPLOADING
            return
        self._last_mark_s = 0.0  # the last chunk's time is asked among the steps queued here
        self._row = _Row.HARMLESS
        self._queue(self._after_last)
        run.step = _Step.CLOSING

    def _marking(self, run: _Run) -> PumpResult:
        return PumpResult(activity=Activity.MARKING, progress=run.finished / len(run.chunks))

    # ------------------------------------------------------------- the stall guard

    def _note_transfer(self) -> None:
        """Note the clock as a transfer begins (``_write``). While a preview or a mark job
        runs, a gap of more than the stall limit since the transfer before is kept: the
        station stalled (a frozen process, a USB call that hung, a laser loop that did not
        turn), and nothing more of that preview or job may start."""
        now = self._clock()
        last, self._last_transfer_at = self._last_transfer_at, now
        if last is not None and self._watched():
            self._see_gap(now - last)
            if now - last > self.start_gap_limit_s:
                self._long_gap_at, self._long_gap_s = now, now - last

    def _watched(self) -> bool:
        """The stall guard watches: a red dot or a job runs, or a start is under way."""
        return self._starting or self._mode in (LinkMode.PREVIEW, LinkMode.ENGRAVING)

    def _gap_since_the_release(self) -> bool:
        """Inside a start (the verifiers' start attack D1 of 2026-11-17): a gap above
        ``start_gap_limit_s`` between two transfers or two readings since the release, or
        none for that long now. The pedal monitor calls such a silence LOST, which would end
        the job once started (ruling 9); a start across it is refused instead."""
        since = self._start_from
        if since is None:
            return False
        limit, now = self.start_gap_limit_s, self._clock()
        if self._long_gap_at is not None and self._long_gap_at >= since:
            return True
        quiet = [now - t for t in (self._last_transfer_at, self._last_reading_at) if t is not None]
        if any(gap > limit for gap in quiet):
            self._long_gap_s = max(quiet)
            return True
        return False

    def _see_gap(self, gap_s: float) -> None:
        if gap_s > self._stall_limit_s:
            self._stall_gap = max(gap_s, self._stall_gap or 0.0)

    def _stalled(self) -> bool:
        """Whether the station stalled since the red dot began (through the start and the
        job): two transfers more than the stall limit apart, or none for that long now."""
        last = self._last_transfer_at
        if last is not None:
            self._see_gap(self._clock() - last)
        return self._stall_gap is not None

    def _check_stall(self) -> None:
        """Raise ``_StallStop`` if the station stalled (``_stalled``). Called before every
        step that begins a list (each upload step of a later chunk, its ``ExecuteList`` last
        of all, each step of a loop of the red dot) and while a list still runs. ``pump()``
        then stops; nothing more is sent of the preview or the job."""
        if self._stalled():
            raise _StallStop(self._stall_gap or 0.0)

    def _stop_for_stall(self, stall: _StallStop) -> NoReturn:
        """The stall guard's way out of ``pump()``: the normal stop path, then ``Stalled``.
        If the stop cannot be done, ``_halt`` leaves the link in FAULT and raises."""
        sentence = (
            STALLED_WHILE_ENGRAVING
            if self._mode is LinkMode.ENGRAVING
            else STALLED_WHILE_PREVIEWING
        )
        _log.warning("The laser link stops: %s (%s.)", sentence, stall)
        self._halt()
        raise Stalled(sentence)

    # ------------------------------------------------------------- stop, exit, fault

    def _halt(self) -> None:
        """What ``stop()`` does. If it cannot be done, the link is in FAULT."""
        if self._mode is LinkMode.IDLE:
            with self._guard():
                self._commands(self._safe_state)
            return
        error = self._exit()
        self._drop_work()
        if error is None:
            self._enter(LinkMode.IDLE, _Row.IDLE)
            try:
                self._wait_idle(STOP_IDLE_WAIT_S)
            except Exception as caught:
                error = caught
        if error is not None:
            self._latch_fault(error)
            raise error

    def _exit(self) -> Exception | None:
        """Send the exit sequence, once, as far as it will go. Returns the first error met,
        or None if every step went out.

        An error at one step, of whatever kind, does not stop the next step as long as the
        transport is open: a reply that makes no sense must not keep the oscillator from
        being closed, nor the harmless list from being loaded. Once the transport is closed
        nothing more can be sent, and nothing is reopened. If the harmless packet could not
        be written, the two commands that would commit and run it are left out: the memory
        was reset and holds nothing. Before init has completed (an ``open()`` that gave up)
        the harmless list is loaded but not run: no list is run on a board that was not
        set up.

        Before its ``ResetList`` the sequence waits, for at most ``STOP_IDLE_WAIT_S``, until
        the board no longer shows BUSY after ``StopExecute`` (lmc D3). A board still busy
        then is an error the caller hears of (the link faults), and the harmless list is
        still written over its memory, but it is run only if the board was seen not busy at
        the end of that wait and in the last reply before ``ExecuteList``: a list is never
        started on a board that may still be running the one it was told to stop, which
        could be the chunk itself again. The beam counts as home only once the harmless
        list has been seen running (``_see_it_running``) and then not busy.
        """
        self._row = _Row.EXIT
        self._queue(())
        first: Exception | None = None
        overwritten = True
        ready = False  # the reply to this sequence's own ResetList showed READY
        still_busy = True  # the board still showed BUSY when the wait for it to stop ended
        for step in self._exit_steps:
            if not self._transport.is_open:
                return first or ControllerError(
                    "The laser controller is not connected, so it could not be made safe."
                )
            if not overwritten and step in (_COMMIT, _EXECUTE):
                continue
            if step == _EXECUTE and (not self._inited or still_busy or self._busy()):
                continue  # never run a list on a board that may still run another
            try:
                if isinstance(step, bytes):
                    if not ready:
                        waited = self._wait_ready_whatever_it_answers()
                        first = first or waited
                    self._write(step)
                else:
                    if step == _RESET:
                        stopped = self._wait_stopped_whatever_it_answers()
                        first = first or stopped
                        still_busy = self._busy()
                    self._commands((step,))
                    # Straight after a ResetList that answered READY the packet goes out
                    # with no poll in between: nothing that can fail stands before it.
                    ready = step == _RESET and self._ready()
            except Exception as error:
                _log.error("A step of the exit sequence failed: %s", error)
                first = first or error
                ready = False
                if isinstance(step, bytes):
                    overwritten = False
        return first

    def _wait_stopped_whatever_it_answers(self) -> Exception | None:
        """The exit sequence's wait, before its ``ResetList``, for the board to stop showing
        BUSY after ``StopExecute`` (lmc D3): a status poll every ``WAIT_STEP_S``, for at most
        ``STOP_IDLE_WAIT_S``. Nothing is polled if the last reply already showed it not
        busy. A poll whose reply makes no sense counts as "still busy". Returns the first
        error met, or a ``ControllerTimeout`` if the board stayed busy, or None. Raises only
        when the transport is gone."""
        first: Exception | None = None
        deadline = self._clock() + STOP_IDLE_WAIT_S
        while self._busy():
            if self._clock() >= deadline:
                return first or ControllerTimeout(
                    "The laser controller stayed busy after it was stopped."
                )
            self._sleep(WAIT_STEP_S)
            try:
                self._poll()
            except Exception as error:
                if not self._transport.is_open:
                    raise
                _log.error("A status poll of the exit sequence failed: %s", error)
                first = first or error
        return first

    def _wait_ready_whatever_it_answers(self) -> Exception | None:
        """The exit sequence's wait for READY before its harmless packet. A poll whose
        reply makes no sense counts as "not ready yet": the packet is given up only when
        ``READY_WAIT_S`` has passed or the transport is gone. Returns the first such error,
        or None; whoever sent the exit sequence still hears of it."""
        first: Exception | None = None
        deadline = self._clock() + READY_WAIT_S
        while True:
            try:
                if self._poll().ready:
                    return first
            except Exception as error:
                if not self._transport.is_open:
                    raise
                _log.error("A status poll of the exit sequence failed: %s", error)
                first = first or error
            if self._clock() >= deadline:
                raise first or ControllerTimeout(
                    "The laser controller did not become ready for a list."
                )
            self._sleep(WAIT_STEP_S)

    @contextmanager
    def _guard(self) -> Iterator[None]:
        """Around the USB traffic of a public call. Any error puts the link in FAULT: the
        exit sequence once, then nothing but ``close()``. The error is raised on.

        That is a ``ControllerError`` (the transport, a watchdog, a reply that makes no
        sense), an ``InterlockError`` (this class tried to send what its own allow-list
        refuses, which is a bug), and any other exception, which is a bug too. Only a
        refused start passes through: by then the controller is in its safe state already.
        """
        self._fresh = False  # no status has been read in this call yet
        try:
            yield
        except (StartRefused, Stalled):
            raise
        except Exception as error:
            if self._mode is not LinkMode.FAULT:
                try:
                    if self._transport.is_open:
                        self._exit()
                finally:
                    self._latch_fault(error)
            raise

    def _latch_fault(self, error: BaseException) -> None:
        _log.error("The laser link is in fault: %s", error)
        self._drop_everything()
        self._enter(LinkMode.FAULT, _Row.NOTHING)

    def _drop_work(self) -> None:
        """Forget the running preview or job. Neither can be picked up again. A stall seen
        is kept: it refuses any start until a new red dot begins (``start_preview``) or the
        link is opened again (the owner's ruling 7 of 2026-11-16)."""
        self._view = None
        self._run = None
        self._cursor = None
        self._jump_packet = self._jump_start = self._jump_end = None
        self._queue(())

    def _drop_everything(self) -> None:
        self._prepared = None
        self._drop_work()

    # ---------------------------------------------------------------------- checks

    def _enter(self, mode: LinkMode, row: _Row) -> None:
        self._mode = mode
        self._row = row

    def _require(self, *modes: LinkMode) -> None:
        if self._mode in modes:
            return
        if self._mode is LinkMode.CLOSED:
            raise ControllerError("The laser link is not open.")
        if self._mode is LinkMode.FAULT:
            raise ControllerError("The laser link is in fault; close it and open it again.")
        raise ControllerError(f"The laser link is in {self._mode.value}; that is not possible now.")

    def _check_thread(self) -> None:
        """Only the thread that first called ``open()`` may call the link."""
        if self._owner is not None and threading.current_thread() is not self._owner:
            raise ControllerError("The laser link was called from a thread that does not own it.")
