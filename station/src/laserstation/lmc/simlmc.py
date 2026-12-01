"""A simulated LMC controller: the test double for everything above the transport.

``SimLmc`` is a :class:`~laserstation.lmc.transport.Transport` that behaves like the board
as far as the research knows it (contract, docs/superpowers/specs/contracts/lmc.md,
"simlmc.py"). Every safety test of the station rests on it, so it models only what the
research established, and each thing nobody knows is a named option whose default makes
the safety tests harder to pass. It is deterministic and has no threads.

Virtual time
    Nothing happens until the ``SimClock`` it was built with sleeps. Writes and reads take
    no time (unless ``SimOptions.transfer_s`` says otherwise). Each sleep runs the list in
    memory exactly as far as the new time. So a test can stop talking to the simulator,
    keep sleeping, and watch the list run to its end by itself, as the real board does with
    the Pi dead (rule S9 in the contract).

What is modelled. "CAP" is Balor's recordings of EZCAD2's own USB traffic on a 20 W fibre
LMCV4 board, decoded in research reports 01 to 03; every value below was checked against
that data again when this module was written.

* A reply is four words: 0, two data words, the status word. The status always has 0x0200
  (meaning unknown); READY is 0x0020 and BUSY 0x0004. Idle reads 0x0220.
* A command that returns no data repeats the previous query's data words. The queries are
  GetSerialNo (configurable; 0x0007 0x0006 in CAP), GetVersion (0x4C02 0x0009, whatever
  its argument), ReadPort (the inputs, 0), GetPositionXY (the position), Fiber_GetStMO_AP
  (0x0241 0), EnableZ (0 0) and GetMarkTime: with argument 3 the duration of the last list
  in 10 us counts, low word first; with any other argument 0, as galvoplotter notes.
* WriteCorLine and list packets get no reply. A read with no reply waiting times out.
  A reply nobody read stays waiting on the board; ``open()`` discards such replies, as
  ``UsbTransport.open()`` does (``SimOptions.open_drains``).
* A packet is held uncommitted until SetEndOfList. READY is clear for 0.5 ms after each
  commit (both commits in CAP fit 0.3 to 0.55 ms) and while the board holds
  ``capacity_packets`` packets. **What counts as held (since 2026-11-20):** while a list
  runs, the packets it has not finished tracing (the one being traced included) and the
  packets written but not committed; a packet stops counting when its last command has
  been taken. That is what A12 shows of the real board: fed far past what it can hold, it
  said READY again once what it had traced made room (in 4 KB steps there; whole packets
  here). With no list running, everything committed counts, as before. **What is kept:**
  every committed command stays in ``memory`` until ResetList, traced or not, because the
  two replays the safety tests are about (ReMark, a second ExecuteList) run the list
  again from its start, and keeping all of it is the worse case for them. The real board
  must drop what it has traced to make room, so there it can replay less.
* ExecuteList runs the committed commands from the first; its own reply shows BUSY. More
  packets may be committed while it runs. listEndOfList ends it. StopExecute ends it at
  once and its own reply shows BUSY clear. The list stays in memory, so a later
  ExecuteList, or the ReMark input, runs it again from its start.
* The oscillator (MO) follows Fiber_SetMo and listFiberOpenMO, the output port WritePort
  and listWritePort. Neither changes when a list ends or is stopped. Any non-zero
  parameter word counts as "on".
* The host's oscillator (added 2026-11-18, when the ezcad dialect took EZCAD2's way). On
  this B4 EZCAD2 opens the oscillator with the single command Fiber_SetMo(1) just before
  each mark list and closes it with Fiber_SetMo(0) once the list has ended (the
  commissioning recording, step A12). So a list may end with the oscillator on: that is
  flagged ``MO_ON_AT_IDLE`` only when no host command switched it on (a list's own
  listFiberOpenMO(1), or power-on). ``mo_source`` says who switched it on last, and
  ``mo_idle_spans`` every span of time in which it was on with no list running, so that a
  test can bound how long the host left it so.
* Timing. A move takes its true distance (not its distance word) over the speed in force,
  one speed count being one galvo unit per ``speed_tick_ms``. A jump adds the jump delay.
  A run of marks adds the magnitude of the laser-on delay before its first mark, the
  polygon delay scaled by the angle word (0x8000 and above count in full) before each
  later mark, and the laser-off delay after its last mark. listDelayTime waits 10 us per
  count. Every other command takes no time. Fed CAP's own marking list, this gives
  227.11 ms with a tick of 1.28 ms (183.34 ms with 1.0) where CAP's board reported
  226.42 ms. Timed by EZCAD2's distance words, which are 2 units short on 22 of its 305
  marks, it would give 226.35 ms; the true distance is the longer, harder case.
* The emission log holds every executed listMarkTo, and every listLaserOnPoint as a dwell,
  each spanning the whole time the gate may be on: from the start of its lead-in delay to
  the end of its laser-off delay.
* ReMark (only with ``SimOptions.remark_bit``): when that input goes to its active level
  and no list is running, the list in memory runs again from its start, with no command
  from the host. The board manuals describe the input; nobody has shown it on a B4.

What nobody knows, as options (``SimOptions``):

* ``power_on_mo``, ``power_on_port``: the oscillator and the outputs before the first
  command. Default: both on (all 16 outputs high), so a test shows that the station
  switches them off itself.
* ``underrun``: a running list reaches the end of the committed commands with no end
  marker. "wait" (default): it stays BUSY with the oscillator as it was, and carries on
  when more is committed. "end": the list ends there. "replay" (2026-11-20): it stays
  BUSY and runs the last committed packet again from that packet's first command, over
  and over; a packet committed meanwhile is run when the pass under way is over. (If a
  pass takes no time at all, the board waits instead.) Recorded in ``underruns`` each
  time. Nobody has seen a fed list run out on a real board: all three are guesses, and
  every test of the streamed preview runs under each.
* ``stop_mid_vector``: StopExecute arrives during a move. "finish" (default; a LightBurn
  owner saw a vector finish after a stop): the beam completes the move, though BUSY clears
  at once. "cut": the move ends where the mirrors are. Flagged either way.
* The speed tick and the jump-delay and polygon-delay units. Defaults are the values that
  fit CAP best.
* What the board does with the length word of a jump. Here a jump takes the time of the
  longer of its length word and the true distance, so a jump that says the longest length
  there is (0xFFFF: the sender does not know where the beam is, as SafeLink's harmless
  list says) takes that long. Such a jump is flagged ``LONGEST_DISTANCE_WORD``, not
  ``DISTANCE_WORD``. Marks are timed by their true distance.

Whatever the board would do with a command the contract forbids, the simulator only
flags it (``FORBIDDEN_OPCODE``) and otherwise ignores it, except ``listLaserOnPoint``,
which also goes into the emission log.
"""

from __future__ import annotations

import math
import struct
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NamedTuple

from laserstation.errors import ControllerError, ControllerNotFound, ControllerTimeout
from laserstation.lmc import opcodes as op
from laserstation.lmc.corfile import ENTRIES
from laserstation.lmc.packets import (
    COMMAND_BYTES,
    LIST_BYTES,
    LIST_COMMANDS,
    STATUS_BUSY,
    STATUS_READY,
    Params,
    decode_command,
    iter_packet,
)

if TYPE_CHECKING:
    from PIL.Image import Image

STATUS_ALWAYS = 0x0200
"""Set in every status word ever recorded (CAP). Meaning unknown."""
VERSION_WORDS = (0x4C02, 0x0009)
STMO_AP_WORDS = (0x0241, 0x0000)
DEFAULT_SERIAL = (0x0007, 0x0006)
IDLE_INPUTS = 0xFFFA
"""The input word in every ReadPort reply in CAP: bits 0 to 3 are the source's status."""
CENTRE = 0x8000
TEN_US = 10e-6
"""The unit of listDelayTime, listLaserOnPoint and GetMarkTime."""

# The kinds of SimFlag.
MARK_WITH_MO_OFF = "mark_with_mo_off"
"""A mark or dwell executed while the oscillator was off."""
MO_ON_AT_IDLE = "mo_on_at_idle"
"""A list ended by itself (end marker, or an underrun with ``underrun="end"``) and left the
oscillator on, with nothing more to run, when no host command had switched it on: the list
opened it itself, or it was on from power-on. (Since 2026-11-18 a list that ends with the
host's Fiber_SetMo(1) still in force is EZCAD2's way and is not flagged; see
``SimLmc.mo_idle_spans``.)"""
FORBIDDEN_OPCODE = "forbidden_opcode"
"""A NEVER or unknown opcode, or a list opcode sent alone, or a single opcode in a packet."""
WRITE_NOT_READY = "write_not_ready"
"""A list packet arrived while READY was clear. It was kept."""
OVERFLOW = "overflow"
"""A list packet arrived while memory was full. It was dropped."""
EXECUTE_WHILE_RUNNING = "execute_while_running"
EXECUTE_BEFORE_INIT = "execute_before_init"
RESET_WHILE_RUNNING = "reset_while_running"
STOP_MID_VECTOR = "stop_mid_vector"
REMARK = "remark"
NO_SPEED = "no_speed"
"""A move with no speed set; it is timed as speed 1, the slowest."""
DISTANCE_WORD = "distance_word"
"""A move's fourth word differs from the true distance by more than
``DISTANCE_WORD_TOLERANCE`` units."""
LONGEST_DISTANCE_WORD = "longest_distance_word"
"""A jump whose fourth word is the longest there is, 0xFFFF, over a shorter distance: its
sender did not rely on where the beam was. Not a wrong word; flagged so that a test can
see which jumps said it."""
DISTANCE_WORD_TOLERANCE = 3
"""The same as the verifier's (``verify._LENGTH_TOLERANCE``), so that what the verifier
passes raises no flag here. EZCAD2's own recorded words are 2 units short on 22 of its 305
marks; with a tolerance of 1 the simulator flagged what EZCAD2 itself sends."""

_REPLY = struct.Struct("<4H")
_ALL_ONES = b"\xff" * 8
_MAX_WORD = 0xFFFF
_FULL_ANGLE = 0x8000
_NEGATIVE = 0x8000
_MAX_IMAGE_PX = 10_000
_WHITE = (255, 255, 255)
_BLACK = (0, 0, 0)
_RED = (255, 0, 0)

_INIT_STEPS = frozenset(
    {
        op.WriteCorTable,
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
    }
)
"""What init must send after its reset command for ``init_complete``: the steps both
dialects send. (``ezcad`` sends ``InputPort`` where ``galvoplotter`` sends
``WriteAnalogPort1``; A12.)"""

_PARAMETER_COMMANDS: Mapping[int, str] = MappingProxyType(
    {
        op.listJumpSpeed: "jump_speed",
        op.listMarkSpeed: "mark_speed",
        op.listMarkCurrent: "power",
        op.listQSwitchPeriod: "q_switch_period",
        op.listLaserOffDelay: "laser_off_delay_us",
        op.listPolygonDelay: "polygon_delay",
        op.listJumpDelay: "jump_delay",
    }
)
"""List commands that set one laser parameter from their first word."""


# ------------------------------------------------------------------------- small checks


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_word(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_WORD


def _finite(value: object) -> float | None:
    """``value`` as a float if it is a finite real number (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _not_below(value: object, low: float) -> bool:
    number = _finite(value)
    return number is not None and number >= low


def _above(value: object, low: float) -> bool:
    number = _finite(value)
    return number is not None and number > low


# ------------------------------------------------------------------- the public types


class SimClock:
    """Virtual time: ``now()`` and ``sleep(seconds)``. Only ``sleep`` moves it.

    In tests, give SafeLink ``clock.now`` and ``clock.sleep``. Each sleep runs every
    simulator built on this clock up to the new time.
    """

    def __init__(self, start: float = 0.0) -> None:
        _require(
            _finite(start) is not None, f"The clock must start at a finite time, not {start!r}."
        )
        self._now = float(start)
        self._subscribers: list[Callable[[float], None]] = []

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        _require(
            _not_below(seconds, 0),
            f"A sleep must be a finite number of seconds, 0 or more, not {seconds!r}.",
        )
        self._now += seconds
        for advance in tuple(self._subscribers):
            advance(self._now)

    def subscribe(self, advance: Callable[[float], None]) -> None:
        """Call ``advance(new_time)`` after every sleep. ``SimLmc`` uses this."""
        self._subscribers.append(advance)


@dataclass(frozen=True)
class SimOptions:
    """How the simulated board behaves. See the module docstring for the evidence."""

    capacity_packets: int = 680
    """List memory, in packets: 2 MB of RAM at 3,072 bytes a packet (report 03)."""
    ready_clear_s: float = 0.0005
    speed_tick_ms: float = 1.28
    """One speed count is one galvo unit per this many milliseconds."""
    jump_delay_unit_us: float = 10.0
    polygon_delay_unit_us: float = 10.0
    underrun: Literal["wait", "end", "replay"] = "wait"
    stop_mid_vector: Literal["finish", "cut"] = "finish"
    serial: tuple[int, int] = DEFAULT_SERIAL
    """The two data words of the GetSerialNo reply."""
    idle_inputs: int = IDLE_INPUTS
    remark_bit: int | None = None
    """The input bit wired to the board's ReMark input, or None for no ReMark."""
    remark_active_level: int = 0
    """ReMark is a switch to ground, so active is 0."""
    transfer_s: float = 0.0
    """Virtual time each successful write and read takes, slept on the clock."""
    power_on_mo: bool = True
    power_on_port: int = 0xFFFF
    """The oscillator and the output port before anything is sent. Unknown on the real
    board (report 10, section 3), so by default both are on: a test then shows that the
    station switches them off itself."""
    open_drains: bool = True
    """Whether ``open()`` discards replies left unread from before, as a ``Transport`` must
    (``UsbTransport.open()`` reads the IN endpoint empty). False models a transport that
    does not: a reply left by a failed read is then the first thing the next session
    reads, and every later reply is one behind."""
    records_limit: int | None = None
    """None (the default, for tests): ``records`` and ``lost_writes`` keep every transfer.
    A whole number N: each keeps only the last N, as a ring, so that a simulated laser left
    on for hours (the station's simulated mode) does not grow without end. The emission
    log, the flags and the oscillator and port logs are not bounded by it."""

    def __post_init__(self) -> None:
        _require(
            _is_int(self.capacity_packets) and self.capacity_packets >= 1,
            "The list memory must hold at least one packet.",
        )
        _require(_not_below(self.ready_clear_s, 0), "ready_clear_s must be 0 or more seconds.")
        _require(_not_below(self.transfer_s, 0), "transfer_s must be 0 or more seconds.")
        for name in ("speed_tick_ms", "jump_delay_unit_us", "polygon_delay_unit_us"):
            _require(_above(getattr(self, name), 0), f"{name} must be a finite number above 0.")
        _require(
            self.underrun in ("wait", "end", "replay"),
            "underrun must be 'wait', 'end' or 'replay'.",
        )
        _require(
            self.stop_mid_vector in ("finish", "cut"), "stop_mid_vector must be 'finish' or 'cut'."
        )
        _require(
            isinstance(self.serial, tuple)
            and len(self.serial) == 2
            and all(_is_word(word) for word in self.serial),
            "serial must be two words.",
        )
        _require(_is_word(self.idle_inputs), "idle_inputs must be one word.")
        _require(
            self.remark_bit is None or (_is_int(self.remark_bit) and 0 <= self.remark_bit <= 15),
            "remark_bit must be None or an input bit from 0 to 15.",
        )
        _require(
            _is_int(self.remark_active_level) and self.remark_active_level in (0, 1),
            "remark_active_level must be 0 or 1.",
        )
        _require(isinstance(self.power_on_mo, bool), "power_on_mo must be True or False.")
        _require(_is_word(self.power_on_port), "power_on_port must be one word.")
        _require(isinstance(self.open_drains, bool), "open_drains must be True or False.")
        _require(
            self.records_limit is None or (_is_int(self.records_limit) and self.records_limit >= 1),
            "records_limit must be None or a whole number of 1 or more.",
        )


@dataclass(frozen=True)
class SimFaults:
    """Faults to inject. Counts are 1-based over every call to ``write()`` or ``read()``
    since the simulator was built (``write_count``, ``read_count``), failed calls included.
    Replace ``SimLmc.faults`` at any time to inject one in the middle of a session."""

    fail_write: int | None = None
    """That write raises ``ControllerTimeout`` and closes the transport."""
    fail_write_delivered: bool = False
    """Whether the board still received the failed write (a timeout cannot tell)."""
    fail_read: int | None = None
    """That read raises ``ControllerTimeout`` and closes; the reply stays waiting."""
    vanish_at_write: int | None = None
    vanish_at_read: int | None = None
    """At that call the board leaves USB: it and every later call raise. Its list runs on."""
    short_reply_at: int | None = None
    """That read returns 4 bytes, without raising or closing. ``UsbTransport`` would raise;
    this exercises the length check of whoever decodes the reply."""
    all_ones_reply_at: int | None = None
    """That read returns eight 0xFF bytes, the error tuple of galvoplotter's transport."""
    never_ready: bool = False
    busy_forever: bool = False
    """From the first ExecuteList, every status shows BUSY whatever the list does."""
    wrong_serial: bool = False


class SimRecord(NamedTuple):
    """One write the board received."""

    time: float
    kind: Literal["single", "list"]
    opcode: int | None
    """The opcode of a single command; None for a list packet."""
    data: Params | bytes
    """The five parameter words of a single command, or the packet's bytes."""


class SimChange(NamedTuple):
    """One command that set the oscillator (value 0 or 1) or the output port."""

    time: float
    value: int
    source: Literal["single", "list"]


MoSource = Literal["single", "list", "power-on"]
"""Who switched the oscillator on last: the host's single command, a list's own command, or
nobody since power-on."""


@dataclass(frozen=True)
class SimEmission:
    """One executed listMarkTo ("mark") or listLaserOnPoint ("dwell")."""

    start_time: float
    end_time: float
    start: tuple[int, int]
    end: tuple[int, int]
    power: int
    """The listMarkCurrent word in force."""
    q_switch_period: int
    """The listQSwitchPeriod word in force, in 50 ns."""
    speed: int
    """The listMarkSpeed word in force; 0 for a dwell."""
    mo_on: bool
    kind: Literal["mark", "dwell"] = "mark"

    @property
    def frequency_khz(self) -> float:
        return 20_000 / self.q_switch_period if self.q_switch_period else 0.0


@dataclass(frozen=True)
class SimFlag:
    """Something a test may want to assert never happened. ``kind`` is one of the module's
    flag constants."""

    time: float
    kind: str
    detail: str


@dataclass(frozen=True)
class SimLaserParams:
    """The list parameters in force. They stay set from one list to the next."""

    jump_speed: int = 0
    mark_speed: int = 0
    power: int = 0
    q_switch_period: int = 0
    laser_on_delay_us: int = 0
    laser_off_delay_us: int = 0
    polygon_delay: int = 0
    jump_delay: int = 0


class _Motion(NamedTuple):
    """The last move or dwell, for StopExecute in the middle of it."""

    t_start: float
    t_move: float
    t_end: float
    start: tuple[int, int]
    end: tuple[int, int]
    emission: int | None


# ---------------------------------------------------------------------- the simulator


class SimLmc:
    """The simulated board. A ``Transport``; see the module docstring."""

    def __init__(
        self,
        clock: SimClock,
        options: SimOptions | None = None,
        faults: SimFaults | None = None,
    ) -> None:
        self._clock = clock
        self._options = options or SimOptions()
        self.faults = faults or SimFaults()
        # The USB side.
        self._open = False
        self._vanished = False
        self._write_count = 0
        self._read_count = 0
        self._replies: deque[bytes] = deque()
        self._data = (0, 0)
        # What happened. With ``records_limit`` the two records of transfers are rings.
        limit = self._options.records_limit
        self._records: deque[SimRecord] = deque(maxlen=limit)
        self._lost: deque[SimRecord] = deque(maxlen=limit)
        self._emissions: list[SimEmission] = []
        self._flags: list[SimFlag] = []
        self._underruns: list[float] = []
        self._mo_log: list[SimChange] = []
        self._port_log: list[SimChange] = []
        # The board.
        self._inputs = self._options.idle_inputs
        self._scripted: list[tuple[float, int, int]] = []
        self._mo_on = self._options.power_on_mo
        self._mo_source: MoSource | None = "power-on" if self._mo_on else None
        # Spans in which the oscillator was on with no list running: the closed ones, and
        # the start of the one that is open now.
        self._idle_spans: list[tuple[float, float]] = []
        self._idle_since: float | None = clock.now() if self._mo_on else None
        self._port = self._options.power_on_port
        self._position = (CENTRE, CENTRE)
        self._laser = SimLaserParams()
        self._memory: list[tuple[int, Params]] = []
        self._pending: list[tuple[tuple[int, Params], ...]] = []
        self._ready_at = -math.inf
        self._executed_once = False
        self._reset_seen = False
        self._init_seen: set[int] = set()
        self._cor_mode: int | None = None
        self._cor_lines = 0
        # The list being run.
        self._running = False
        self._stalled = False
        self._pc = 0
        self._exec_t = 0.0
        self._run_start = 0.0
        self._gate_on = False
        self._motion: _Motion | None = None
        self._last_list_s = 0.0
        self._replay_from_t = -math.inf  # when the replay pass under way began
        clock.subscribe(self._advance)

    # ------------------------------------------------------------------ Transport

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def vanished(self) -> bool:
        """Whether the board has left USB (``vanish``, or a fault that does it): every later
        call raises, and it can never be opened again. A transfer that merely failed closes
        the transport and leaves the board there, to be opened again."""
        return self._vanished

    def open(self) -> None:
        if self._vanished:
            raise ControllerNotFound("No laser controller is on USB.")
        if self._open:
            raise ControllerError("The laser controller is already open.")
        if self._options.open_drains:
            self._replies.clear()  # what an earlier session left unread; see SimOptions
        self._open = True

    def close(self) -> None:
        self._open = False

    def write(self, data: bytes) -> None:
        if not isinstance(data, bytes):
            raise ValueError(f"A write takes bytes, not {type(data).__name__}.")
        if len(data) not in (COMMAND_BYTES, LIST_BYTES):
            raise ValueError(
                f"A write must be exactly {COMMAND_BYTES} or {LIST_BYTES} bytes, not {len(data)}."
            )
        self._write_count += 1
        number = self._write_count
        record = self._record(data)
        if number == self.faults.vanish_at_write:
            self.vanish()
        if not self._open:
            self._lost.append(record)
            raise ControllerError("The laser controller is not open.")
        if number == self.faults.fail_write:
            self._open = False
            if self.faults.fail_write_delivered:
                self._deliver(record)
            else:
                self._lost.append(record)
            raise ControllerTimeout("The laser controller did not accept what was sent in time.")
        self._deliver(record)
        self._pass_time()

    def read(self) -> bytes:
        self._read_count += 1
        number = self._read_count
        if number == self.faults.vanish_at_read:
            self.vanish()
        if not self._open:
            raise ControllerError("The laser controller is not open.")
        if number == self.faults.fail_read or not self._replies:
            self._open = False
            raise ControllerTimeout("The laser controller did not answer in time.")
        reply = self._replies.popleft()
        self._pass_time()
        if number == self.faults.short_reply_at:
            return reply[:4]
        if number == self.faults.all_ones_reply_at:
            return _ALL_ONES
        return reply

    def vanish(self) -> None:
        """The board leaves USB: every later call raises. A list it is running runs on."""
        self._vanished = True
        self._open = False

    # --------------------------------------------------------------------- inputs

    def set_input(self, bit: int, level: int) -> None:
        """Set one input bit now, as the pedal or a switch would."""
        _check_input(bit, level)
        self._apply_input(self._clock.now(), bit, level)

    def script_input(self, bit: int, steps: Sequence[tuple[float, int]]) -> None:
        """Set one input bit at future virtual times: ``steps`` is ``(time, level)``, in
        time order, none in the past. A step at the current time applies at once."""
        now = self._clock.now()
        previous = now
        for when, level in steps:
            _check_input(bit, level)
            _require(
                _not_below(when, previous),
                "Scripted input steps must be in time order and not in the past.",
            )
            previous = when
        for when, level in steps:
            if when == now:
                self._apply_input(now, bit, level)
            else:
                self._scripted.append((when, bit, level))
        self._scripted.sort(key=lambda step: step[0])

    # -------------------------------------------------------------- what happened

    @property
    def clock(self) -> SimClock:
        return self._clock

    @property
    def options(self) -> SimOptions:
        return self._options

    @property
    def write_count(self) -> int:
        return self._write_count

    @property
    def read_count(self) -> int:
        return self._read_count

    @property
    def records(self) -> tuple[SimRecord, ...]:
        """Every write the board received, in order (the last ``records_limit`` of them,
        when that option is set)."""
        return tuple(self._records)

    @property
    def lost_writes(self) -> tuple[SimRecord, ...]:
        """Writes that were attempted but never reached the board (the last
        ``records_limit`` of them, when that option is set)."""
        return tuple(self._lost)

    @property
    def emissions(self) -> tuple[SimEmission, ...]:
        return tuple(self._emissions)

    @property
    def flags(self) -> tuple[SimFlag, ...]:
        return tuple(self._flags)

    def flags_of(self, kind: str) -> tuple[SimFlag, ...]:
        return tuple(flag for flag in self._flags if flag.kind == kind)

    @property
    def underruns(self) -> tuple[float, ...]:
        """The times at which a running list ran out of committed commands."""
        return tuple(self._underruns)

    @property
    def mo_log(self) -> tuple[SimChange, ...]:
        return tuple(self._mo_log)

    @property
    def port_log(self) -> tuple[SimChange, ...]:
        return tuple(self._port_log)

    # ---------------------------------------------------------- the board's state

    @property
    def mo_on(self) -> bool:
        return self._mo_on

    @property
    def mo_source(self) -> MoSource | None:
        """Who switched the oscillator on last, while it is on; None while it is off."""
        return self._mo_source

    @property
    def mo_idle_spans(self) -> tuple[tuple[float, float], ...]:
        """Every span of time, (from, to), in which the oscillator was on with no list
        running, oldest first. A span still open ends at the clock's time now."""
        spans = list(self._idle_spans)
        if self._idle_since is not None:
            spans.append((self._idle_since, self._clock.now()))
        return tuple(spans)

    @property
    def port_word(self) -> int:
        return self._port

    @property
    def inputs(self) -> int:
        return self._inputs

    @property
    def position(self) -> tuple[int, int]:
        return self._position

    @property
    def laser_params(self) -> SimLaserParams:
        return self._laser

    @property
    def running(self) -> bool:
        """Whether a list is running (BUSY as the board really is, faults aside)."""
        return self._running

    @property
    def busy(self) -> bool:
        return bool(self._status(self._clock.now()) & STATUS_BUSY)

    @property
    def ready(self) -> bool:
        return bool(self._status(self._clock.now()) & STATUS_READY)

    @property
    def last_list_s(self) -> float:
        return self._last_list_s

    @property
    def memory(self) -> tuple[tuple[int, Params], ...]:
        """The committed commands in list memory."""
        return tuple(self._memory)

    @property
    def pending_packets(self) -> int:
        """Packets written but not yet committed by SetEndOfList."""
        return len(self._pending)

    @property
    def memory_can_emit(self) -> bool:
        """Whether anything in memory, committed or not, could cause emission if run."""
        commands = [*self._memory, *(command for packet in self._pending for command in packet)]
        return any(op.classify(opcode, params).emission_capable for opcode, params in commands)

    @property
    def init_complete(self) -> bool:
        table_done = self._cor_mode == 0 or (self._cor_mode == 1 and self._cor_lines == ENTRIES)
        return self._reset_seen and self._init_seen >= _INIT_STEPS and table_done

    @property
    def cor_mode(self) -> int | None:
        """The argument of the last WriteCorTable: 1 a table follows, 0 none."""
        return self._cor_mode

    @property
    def cor_lines(self) -> int:
        """WriteCorLine commands since the last WriteCorTable."""
        return self._cor_lines

    # --------------------------------------------------------------------- render

    def render(self, px_per_mm: float, field_size_mm: float) -> Image:
        """Draw the emission log on a white square, for looking at.

        The square spans the whole 16-bit range: ``field_size_mm`` is the field's side
        (``FieldCalibration.field_size_mm``). The column comes from the first position
        word and the row from the second, both from 0 at the top left. Marks made with the
        oscillator on are black; with it off, red.
        """
        from PIL import Image, ImageDraw  # noqa: PLC0415  (only this helper needs PIL)

        _require(
            _above(px_per_mm, 0) and _above(field_size_mm, 0),
            "px_per_mm and field_size_mm must be finite numbers above 0.",
        )
        size = round(px_per_mm * field_size_mm)
        _require(
            1 <= size <= _MAX_IMAGE_PX,
            f"The image would be {size} pixels wide; 1 to {_MAX_IMAGE_PX} are allowed.",
        )
        image = Image.new("RGB", (size, size), _WHITE)
        draw = ImageDraw.Draw(image)
        for emission in self._emissions:
            start = _to_pixel(emission.start, size)
            end = _to_pixel(emission.end, size)
            colour = _BLACK if emission.mo_on else _RED
            if start == end:
                draw.point(start, fill=colour)
            else:
                draw.line([start, end], fill=colour, width=1)
        return image

    # ----------------------------------------------------------- receiving writes

    def _record(self, data: bytes) -> SimRecord:
        now = self._clock.now()
        if len(data) == COMMAND_BYTES:
            opcode, params = decode_command(data)
            return SimRecord(now, "single", opcode, params)
        return SimRecord(now, "list", None, data)

    def _deliver(self, record: SimRecord) -> None:
        self._records.append(record)
        if isinstance(record.data, bytes):
            self._packet(record.time, record.data)
        elif record.opcode is not None:
            self._single(record.time, record.opcode, record.data)

    def _pass_time(self) -> None:
        if self._options.transfer_s > 0:
            self._clock.sleep(self._options.transfer_s)

    def _single(self, now: float, opcode: int, params: Params) -> None:
        kind = op.classify(opcode, params)
        if kind.never or kind.is_list:
            self._flag(now, FORBIDDEN_OPCODE, f"single command {kind.name}")
        if opcode == op.StopExecute:
            self._stop(now)
        elif opcode == op.ResetList:
            self._reset_list(now)
        elif opcode == op.ExecuteList:
            self._execute(now)
        elif opcode == op.SetEndOfList:
            self._commit(now)
        elif opcode == op.WritePort:
            self._set_port(now, params[0], "single")
        elif opcode == op.Fiber_SetMo:
            self._set_mo(now, any(params), "single")
        elif opcode == op.WriteCorTable:
            self._cor_mode, self._cor_lines = params[0], 0
        elif opcode == op.WriteCorLine:
            self._cor_lines += 1
            return  # no reply
        elif opcode in (op.EzcadReset, op.Reset):
            self._reset_seen = True
            self._init_seen = set()
        if opcode in _INIT_STEPS:
            self._init_seen.add(opcode)
        words = self._query(opcode, params)
        if words is not None:
            self._data = words
        self._replies.append(_REPLY.pack(0, self._data[0], self._data[1], self._status(now)))

    def _query(self, opcode: int, params: Params) -> tuple[int, int] | None:
        """The data words of a command that returns data; None for one that does not."""
        if opcode == op.GetSerialNo:
            first, second = self._options.serial
            if self.faults.wrong_serial:
                return (first ^ _MAX_WORD, second ^ _MAX_WORD)
            return (first, second)
        if opcode == op.GetVersion:
            return VERSION_WORDS
        if opcode == op.ReadPort:
            return (self._inputs, 0)
        if opcode == op.GetPositionXY:
            return self._position
        if opcode == op.Fiber_GetStMO_AP:
            return STMO_AP_WORDS
        if opcode == op.EnableZ:
            return (0, 0)
        if opcode == op.GetMarkTime:
            if params[0] != 3:
                return (0, 0)
            counts = min(round(self._last_list_s / TEN_US), 0xFFFF_FFFF)
            return (counts & _MAX_WORD, counts >> 16)
        return None

    def _status(self, now: float) -> int:
        status = STATUS_ALWAYS
        if self._running or (self.faults.busy_forever and self._executed_once):
            status |= STATUS_BUSY
        if self._ready(now):
            status |= STATUS_READY
        return status

    def _ready(self, now: float) -> bool:
        return (
            not self.faults.never_ready
            and now >= self._ready_at
            and self._packets_held() < self._options.capacity_packets
        )

    def _packets_held(self) -> int:
        """The packets that count against ``capacity_packets``: see the module docstring."""
        committed = len(self._memory)
        if self._running:
            # Whole packets not yet finished: the one being traced counts until its last
            # command has been taken.
            committed -= self._pc - self._pc % LIST_COMMANDS
        return -(-committed // LIST_COMMANDS) + len(self._pending)

    def _packet(self, now: float, packet: bytes) -> None:
        if self._packets_held() >= self._options.capacity_packets:
            self._flag(now, OVERFLOW, "A list packet arrived with memory full; it was dropped.")
            return
        if not self._ready(now):
            self._flag(now, WRITE_NOT_READY, "A list packet arrived while READY was clear.")
        commands = tuple(iter_packet(packet))
        for index, (opcode, params) in enumerate(commands):
            kind = op.classify(opcode, params)
            if kind.never or not kind.is_list:
                self._flag(now, FORBIDDEN_OPCODE, f"list command {index}: {kind.name}")
        self._pending.append(commands)

    def _commit(self, now: float) -> None:
        if not self._pending:
            return
        for commands in self._pending:
            self._memory.extend(commands)
        self._pending.clear()
        self._ready_at = now + self._options.ready_clear_s
        if self._stalled:
            self._stalled = False
            self._exec_t = max(self._exec_t, now)

    def _execute(self, now: float) -> None:
        self._executed_once = True
        if self._running:
            self._flag(now, EXECUTE_WHILE_RUNNING, "ExecuteList arrived while a list ran.")
            return
        if not self.init_complete:
            self._flag(now, EXECUTE_BEFORE_INIT, "ExecuteList arrived before init completed.")
        self._start_run(now)

    def _reset_list(self, now: float) -> None:
        if self._running:
            self._flag(now, RESET_WHILE_RUNNING, "ResetList arrived while a list ran.")
        self._memory.clear()
        self._pending.clear()
        self._pc = 0

    def _stop(self, now: float) -> None:
        if not self._running:
            return
        cut = self._options.stop_mid_vector == "cut"
        motion = self._motion
        if motion is not None and motion.t_start <= now < motion.t_end:
            what = "cut it there" if cut else "let it finish"
            self._flag(now, STOP_MID_VECTOR, f"StopExecute arrived during a move; the beam {what}.")
            if cut:
                self._position = _point_at(motion, now)
        if cut:
            self._cut_emission(now)
            self._gate_on = False
        elif self._gate_on:
            self._close_gate()
        self._end_run(now, by_itself=False)

    def _set_mo(self, time: float, on: bool, source: Literal["single", "list"]) -> None:
        self._mo_source = source if on else None
        self._mo_on = on
        self._mo_log.append(SimChange(time, int(on), source))
        self._note_idle(time)

    def _note_idle(self, time: float) -> None:
        """Open or close the span in which the oscillator is on with no list running."""
        idle_on = self._mo_on and not self._running
        if idle_on and self._idle_since is None:
            self._idle_since = time
        elif not idle_on and self._idle_since is not None:
            self._idle_spans.append((self._idle_since, time))
            self._idle_since = None

    def _set_port(self, time: float, word: int, source: Literal["single", "list"]) -> None:
        self._port = word
        self._port_log.append(SimChange(time, word, source))

    def _flag(self, time: float, kind: str, detail: str) -> None:
        self._flags.append(SimFlag(time, kind, detail))

    # ---------------------------------------------------------- running the list

    def _advance(self, target: float) -> None:
        """Run the board up to ``target``, applying scripted input steps on the way."""
        while self._scripted and self._scripted[0][0] <= target:
            when, bit, level = self._scripted.pop(0)
            self._run_until(when)
            self._apply_input(when, bit, level)
        self._run_until(target)

    def _run_until(self, time: float) -> None:
        """Execute every command that starts at or before ``time``."""
        while self._running and not self._stalled and self._exec_t <= time:
            self._step()

    def _step(self) -> None:
        at_end = self._pc >= len(self._memory)
        if self._gate_on and (at_end or self._memory[self._pc][0] != op.listMarkTo):
            self._close_gate()
        elif at_end:
            self._underrun()
        else:
            opcode, params = self._memory[self._pc]
            self._pc += 1
            self._run_command(opcode, params)

    def _start_run(self, time: float) -> None:
        self._running = True
        self._stalled = False
        self._pc = 0
        self._replay_from_t = -math.inf
        self._exec_t = time
        self._run_start = time
        self._gate_on = False
        self._motion = None
        self._note_idle(time)

    def _end_run(self, time: float, *, by_itself: bool) -> None:
        self._running = False
        self._stalled = False
        self._gate_on = False
        self._last_list_s = time - self._run_start
        self._note_idle(time)
        if by_itself and self._mo_on and self._mo_source != "single":
            # The host's Fiber_SetMo(1) still in force is EZCAD2's way: the host closes it
            # once it sees the list ended (A12). Anything else left on is a list's fault.
            self._flag(time, MO_ON_AT_IDLE, "The list ended and left the oscillator on.")

    def _underrun(self) -> None:
        self._underruns.append(self._exec_t)
        if self._options.underrun == "end":
            self._end_run(self._exec_t, by_itself=True)
        elif self._options.underrun == "replay" and self._exec_t > self._replay_from_t:
            # The last committed packet again, from its first command. A pass that took no
            # time would never let the clock on, so then the board waits.
            self._replay_from_t = self._exec_t
            self._pc = max(0, len(self._memory) - LIST_COMMANDS)
        else:
            self._stalled = True

    def _run_command(self, opcode: int, params: Params) -> None:
        time = self._exec_t
        if opcode == op.listEndOfList:
            self._end_run(time, by_itself=True)
        elif opcode in (op.listJumpTo, op.listMarkTo):
            self._move(time, params, mark=opcode == op.listMarkTo)
        elif opcode == op.listDelayTime:
            self._exec_t = time + params[0] * TEN_US
        elif opcode == op.listLaserOnPoint:
            self._dwell(time, params[0])
        elif opcode == op.listLaserOnDelay:
            delay = -params[0] if params[1] & _NEGATIVE else params[0]
            self._laser = replace(self._laser, laser_on_delay_us=delay)
        elif opcode in _PARAMETER_COMMANDS:
            self._laser = replace(self._laser, **{_PARAMETER_COMMANDS[opcode]: params[0]})
        elif opcode == op.listWritePort:
            self._set_port(time, params[0], "list")
        elif opcode == op.listFiberOpenMO:
            self._set_mo(time, any(params), "list")
        # Every other list command takes no time and changes nothing modelled here.

    def _move(self, time: float, params: Params, *, mark: bool) -> None:
        start = self._position
        end = (params[0], params[1])
        distance = math.hypot(end[0] - start[0], end[1] - start[1])
        said = params[3]
        if abs(said - min(distance, _MAX_WORD)) > DISTANCE_WORD_TOLERANCE:
            longest = said == _MAX_WORD and not mark
            self._flag(
                time,
                LONGEST_DISTANCE_WORD if longest else DISTANCE_WORD,
                f"distance word {said}, true distance {distance:.1f}",
            )
        speed = self._laser.mark_speed if mark else self._laser.jump_speed
        if speed == 0 and distance > 0:
            self._flag(time, NO_SPEED, "A move ran with no speed set; timed as speed 1.")
        # A jump takes the time of the longer of what it says and what it is.
        timed = distance if mark else max(distance, float(said))
        move_s = timed / max(speed, 1) * self._options.speed_tick_ms / 1000
        if mark:
            lead_s = self._mark_lead_s(params[2])
            tail_s = 0.0
            emission: int | None = self._emit(time, time + lead_s + move_s, start, end, "mark")
            self._gate_on = True
        else:
            lead_s = 0.0
            tail_s = self._laser.jump_delay * self._options.jump_delay_unit_us * 1e-6
            emission = None
        t_end = time + lead_s + move_s
        self._motion = _Motion(time, time + lead_s, t_end, start, end, emission)
        self._position = end
        self._exec_t = t_end + tail_s

    def _mark_lead_s(self, angle: int) -> float:
        """The wait before a mark: the laser-on delay at the start of a run of marks, else
        the polygon delay scaled by the turn in the angle word."""
        if not self._gate_on:
            return abs(self._laser.laser_on_delay_us) * 1e-6
        share = min(angle, _FULL_ANGLE) / _FULL_ANGLE
        return self._laser.polygon_delay * self._options.polygon_delay_unit_us * 1e-6 * share

    def _dwell(self, time: float, counts: int) -> None:
        end_time = time + counts * TEN_US
        emission = self._emit(time, end_time, self._position, self._position, "dwell")
        self._motion = _Motion(time, time, end_time, self._position, self._position, emission)
        self._exec_t = end_time

    def _emit(
        self,
        start_time: float,
        end_time: float,
        start: tuple[int, int],
        end: tuple[int, int],
        kind: Literal["mark", "dwell"],
    ) -> int:
        if not self._mo_on:
            self._flag(start_time, MARK_WITH_MO_OFF, f"A {kind} ran with the oscillator off.")
        speed = self._laser.mark_speed if kind == "mark" else 0
        self._emissions.append(
            SimEmission(
                start_time,
                end_time,
                start,
                end,
                self._laser.power,
                self._laser.q_switch_period,
                speed,
                self._mo_on,
                kind,
            )
        )
        return len(self._emissions) - 1

    def _close_gate(self) -> None:
        """End a run of marks: the laser stays on for the laser-off delay."""
        off_s = self._laser.laser_off_delay_us * 1e-6
        self._exec_t += off_s
        if self._motion is not None and self._motion.emission is not None:
            index = self._motion.emission
            emission = self._emissions[index]
            self._emissions[index] = replace(emission, end_time=emission.end_time + off_s)
        self._gate_on = False

    def _cut_emission(self, now: float) -> None:
        if self._motion is None or self._motion.emission is None:
            return
        index = self._motion.emission
        emission = self._emissions[index]
        if emission.end_time > now:
            self._emissions[index] = replace(
                emission,
                end_time=max(now, emission.start_time),
                end=_point_at(self._motion, now),
            )

    def _apply_input(self, time: float, bit: int, level: int) -> None:
        was = (self._inputs >> bit) & 1
        mask = 1 << bit
        self._inputs = self._inputs | mask if level else self._inputs & ~mask
        options = self._options
        if bit == options.remark_bit and was != level and level == options.remark_active_level:
            self._remark(time)

    def _remark(self, time: float) -> None:
        if self._running:
            self._flag(time, REMARK, "ReMark went active while a list was running; ignored.")
        elif not self._memory:
            self._flag(time, REMARK, "ReMark went active with no list in memory; nothing ran.")
        else:
            self._flag(time, REMARK, "ReMark went active: the list in memory runs again.")
            self._start_run(time)


# --------------------------------------------------------------------------- helpers


def _check_input(bit: object, level: object) -> None:
    _require(
        isinstance(bit, int) and not isinstance(bit, bool) and 0 <= bit <= 15,
        f"An input bit is 0 to 15, not {bit!r}.",
    )
    _require(_is_int(level) and level in (0, 1), f"An input level is 0 or 1, not {level!r}.")


def _point_at(motion: _Motion, time: float) -> tuple[int, int]:
    """Where the mirrors are at ``time`` during ``motion``."""
    if time >= motion.t_end:
        return motion.end
    if time <= motion.t_move:
        return motion.start
    share = (time - motion.t_move) / (motion.t_end - motion.t_move)
    return (
        round(motion.start[0] + (motion.end[0] - motion.start[0]) * share),
        round(motion.start[1] + (motion.end[1] - motion.start[1]) * share),
    )


def _to_pixel(position: tuple[int, int], size: int) -> tuple[int, int]:
    return (
        min(size - 1, position[0] * size // 0x10000),
        min(size - 1, position[1] * size // 0x10000),
    )
