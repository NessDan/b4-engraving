"""The controller's command sequences, as data, and the unit conversions.

Nothing here sends anything. Each function returns the commands one step of a session is
made of; SafeLink sends them and the compiler builds list packets from them. The contract is
``docs/superpowers/specs/contracts/lmc.md``, sections "dialect.py" and "Coordinates".

Two dialects, chosen by ``ControllerSettings.dialect``:

* ``ezcad`` mirrors what EZCAD2 itself sent to a 20 W fibre board of this family, as
  recorded in Balor's captures of its USB traffic (``balor/BJJCZ_LMCV4_FIBER_M_blobs.py``
  and ``Documentation/ThreeOvals.pcap``, decoded as data in research reports 01 and 03 and
  again for this module).
* ``galvoplotter`` mirrors galvoplotter 0.2.0 (``galvo/controller.py``, MIT).

**The oscillator, by dialect** (the contract's rule S9, amended 2026-11-18).

* ``ezcad``: **the host switches it, as EZCAD2 does on this B4** (the commissioning
  recording of 2026-11-17, read in step A12; owner decision of 2026-11-18).
  :func:`chunk_open` is ``Fiber_SetMo(1)``, which SafeLink sends as the very last write
  before each chunk's ``ExecuteList``, and :func:`chunk_after` is ``Fiber_SetMo(0)``, sent
  once the chunk has ended. The lists hold no ``listFiberOpenMO``: EZCAD2 never sent it to
  this board, and nothing short of firing could show the board obeys it. The
  open-oscillator wait is the list's first command after ``listReadyMark``, where EZCAD2
  has it; then the parameter block, the jumps and marks, the end delay and the jump home.
  EZCAD2 sends ``Fiber_SetMo(1)`` before it uploads the list; SafeLink sends it after the
  upload, so that a host lost during an upload leaves the oscillator off. Accepted
  trade-off: a host lost while a chunk's oscillator is open leaves it on, with no list
  running, until the laser is switched off. (On Balor's board EZCAD2 opened the
  oscillator inside the list, round each shape; until 2026-11-18 this dialect did too.)
* ``galvoplotter``: **the oscillator is opened and closed inside the list, once for each
  chunk.** A list that the host abandons at any instant closes the oscillator itself, and
  no single command opens it. That is our change: galvoplotter itself opens the oscillator
  with the single command ``Fiber_SetMo(1)`` before its list and never closes it in the
  list. Here the list begins with ``listFiberOpenMO(1)`` in front of galvoplotter's own
  opening wait, and ends with the end delay and ``listFiberOpenMO(0)``. Nothing in a chunk
  takes time before its one oscillator-on (lmc D1): once the board has begun a chunk, the
  oscillator-on is behind it, whatever the board's real speeds. This in-list oscillator
  has never been tried on this board.

In both, a chunk keeps the oscillator on across all its jumps, its first jump included, on
purpose: a chunk is a run of shapes, as one EZCAD2 list is.

**Every list but a preview's ends with a jump to the centre of the field** (the harmless
list, every mark chunk, every commissioning jump list of one chunk), so the next list
starts from a known point and its first jump can say its true length. Since 2026-11-19 the
red-dot preview is two lists that end on the outline's first point: the lead-in, which
begins at the centre, and the loop list, which begins where the list before it ended
(``compiler.compile_preview``; SafeLink keeps the record of where the beam rests). The
harmless list is the one list that is also sent when nobody knows
where the beam is (after connecting, after a list was stopped): its one jump carries the
longest length word there is, :data:`HOME_FROM_UNKNOWN`, so that a board that times a jump
by this word can only take longer than needed. Nothing is ever worked out from what the
board says about its position.

Shapes:

* A **command** is a tuple ``(opcode, parameter, ...)`` with at most five parameters;
  missing parameters are 0 on the wire.
* A **step** of a sequence is either a single command or one 3,072-byte list packet.
  Single commands get a reply, except ``WriteCorLine``; list packets never do.

Errors: a setting that cannot be sent raises ``ConfigError``; a value that comes from a plan
(power, speed, frequency, a point) raises ``PlanError``. The delays in a mark list come from
the settings but are checked by the same conversions as the plan, so they raise
``PlanError`` when a job is compiled. Nothing is ever clamped, masked or skipped, except the
speed count, which the contract bounds to 1..0xFFFF.

Where this module differs from the contract's dialect table, the recordings and the
galvoplotter source won, or the designer ruled on 2026-11-16 after the package was
attacked by five verifiers; the difference is named at the function.
"""

from __future__ import annotations

import math

from laserstation.errors import ConfigError, PlanError
from laserstation.lmc import opcodes as op
from laserstation.lmc.corfile import CorTable
from laserstation.lmc.packets import build_packets, signed_delay
from laserstation.model import ControllerSettings, FieldCalibration, LaserParams, Point

Command = tuple[int, ...]
"""An opcode and up to five parameter words; missing parameters are 0."""

Step = Command | bytes
"""One step of a sequence: a single command, or one 3,072-byte list packet."""

CENTRE = 0x8000
"""The middle of the field on each axis, in galvo units."""

INIT_SETTLE_S = 0.05
"""How long to wait after the init sequence, as galvoplotter and MeerK40t do."""

EZCAD_STANDBY_WORD_3 = 1
"""The third word of ``SetStandby`` that EZCAD2 sends on this B4 (A12); galvoplotter sends
two words. Its meaning is unknown."""

GET_MARK_TIME_ARGUMENT = 3
"""``GetMarkTime`` is always sent with 3; the reply is the last list's time in 10 us."""

_MAX_WORD = 0xFFFF
_LASER_BIT_WORD = 0x0001
"""Output bit 0, which galvoplotter raises while marking. EZCAD2 never sets it."""

HOME_FROM_UNKNOWN = 0xFFFF
"""The length word of the harmless list's jump home: the longest there is, because that
list is also sent when nobody knows where the beam is."""

_DIALECTS = ("ezcad", "galvoplotter")

SPEED_TICK_BAND_MS = (1.0, 1.5)
"""The speed ticks this station accepts, both ends included, until the tick has been
measured on the controller (lmc D7). 1.0 is what galvoplotter assumes, 1.28 what EZCAD2's
own numbers imply. Every timing promise (rule S9's chunk length, the chunk watchdog, first
light within half a second, the mark-speed floor) scales with how far the real tick is from
the setting. ``verify.py`` keeps its own copy."""

MIN_OPEN_MO_DELAY_MS = 4.0
"""The shortest open-oscillator wait this station accepts (lmc D4): no mark begins sooner
than this after a chunk's oscillator-on. Research report 03 warns that a short wait risks
the source. ``verify.py`` keeps its own copy."""


# ------------------------------------------------------------------------------ checks


def _dialect(settings: ControllerSettings) -> str:
    if settings.dialect not in _DIALECTS:
        raise ConfigError(
            f"The controller dialect {settings.dialect!r} is unknown; it must be ezcad or "
            f"galvoplotter."
        )
    return settings.dialect


def _is_whole(value: object) -> bool:
    """True for a plain int (not a bool, not a float)."""
    return type(value) is int


def _is_number(value: object) -> bool:
    """True for a finite int or float (not a bool)."""
    return type(value) in (int, float) and math.isfinite(value)  # type: ignore[arg-type]


def _word(value: object, what: str) -> int:
    """``value`` if it is a whole number from 0 to 0xFFFF; otherwise ``PlanError``."""
    if not _is_whole(value) or not 0 <= value <= _MAX_WORD:  # type: ignore[operator]
        raise PlanError(
            f"The {what} of {value!r} cannot be sent to the controller, which takes whole "
            f"numbers from 0 to 65535."
        )
    return value  # type: ignore[return-value]


def _checked_settings(commands: tuple[Command, ...]) -> tuple[Command, ...]:
    """The commands unchanged, if every one can be sent; otherwise ``ConfigError``."""
    for command in commands:
        if len(command) > 1 + op.MAX_PARAMS or not all(
            _is_whole(word) and 0 <= word <= _MAX_WORD for word in command
        ):
            raise ConfigError(
                f"The settings ask for {op.opcode_name(command[0])} with {command[1:]!r}, "
                f"which cannot be sent: at most five whole numbers from 0 to 65535."
            )
    return commands


# ------------------------------------------------------------------------ conversions


def units_per_mm(field: FieldCalibration) -> float:
    """Galvo units per FIELD millimetre before the trims: 65,536 over the field size.

    This is also the scale the speed conversion uses (the trims are not applied to speeds).
    """
    size = field.field_size_mm
    if not _is_number(size) or size <= 0:
        raise ConfigError(f"The field size of {size!r} mm is not a positive number.")
    return 65536 / size


def speed_tick_ms(settings: ControllerSettings) -> float:
    """Milliseconds per speed count: the tick measured on the controller,
    ``settings.speed_tick_ms``, in both dialects.

    1.28 is what EZCAD2's own numbers imply. galvoplotter itself assumes 1.0; with the
    setting at 1.0 the ``galvoplotter`` dialect sends galvoplotter's own speed words. With
    any other measured tick it sends the words that give the plan's speed on this board, so
    that a material profile runs at the speed it was tried at, whatever the dialect.
    """
    _dialect(settings)
    tick = settings.speed_tick_ms
    if not _is_number(tick) or tick <= 0:
        raise ConfigError(f"The speed tick of {tick!r} ms is not a positive number.")
    low, high = SPEED_TICK_BAND_MS
    if not low <= tick <= high:
        raise ConfigError(
            f"The speed tick of {tick!r} ms is outside {low} to {high} ms, the band this "
            f"station accepts until the tick has been measured on the controller."
        )
    return tick


def speed_count(mm_s: float, units_per_mm: float, tick_ms: float) -> int:
    """A speed as the controller's count: ``mm_s * units_per_mm * tick_ms / 1000``, cut to a
    whole number, at least 1 and at most 0xFFFF.

    Cut, not rounded, in both dialects, because both references cut: galvoplotter's
    ``_convert_speed`` is ``int(...)``, and cutting gives all six of EZCAD2's recorded
    counts exactly (4000, 3000, 2000, 1000, 800 and 500 mm/s at 397.5 units per mm go out
    as 2035, 1526, 1017, 508, 407 and 254; rounding gives 1018 and 509 for two of them).
    The contract's table says ``round``. A speed that is not a positive, finite number
    raises ``PlanError``.
    """
    value = mm_s * units_per_mm * tick_ms / 1000 if _is_number(mm_s) else math.nan
    if not math.isfinite(value) or value <= 0:
        raise PlanError(f"The speed of {mm_s!r} mm/s is not a positive number.")
    return min(max(math.floor(value), 1), _MAX_WORD)


def speed_word(mm_s: float, field: FieldCalibration, settings: ControllerSettings) -> int:
    """A speed in mm/s as the settings' dialect sends it: :func:`speed_count` at the
    field's units per mm and the settings' speed tick."""
    return speed_count(mm_s, units_per_mm(field), speed_tick_ms(settings))


def power_word(pct: float) -> int:
    """Power in percent as ``listMarkCurrent``: ``round(pct * 4095 / 100)``.

    Only more than 0 and at most 100 is accepted. (A B4 still marks at 0 %, so 0 is not a
    safe "off" and is refused like anything else outside the range.)
    """
    if not _is_number(pct) or not 0 < pct <= 100:
        raise PlanError(f"The power of {pct!r} % is not more than 0 and at most 100.")
    return round(pct * 4095 / 100)


def qswitch_period(khz: float) -> int:
    """Pulse frequency in kHz as ``listQSwitchPeriod``: ``round(20000 / khz)``, in 50 ns."""
    if not _is_number(khz) or khz <= 0:
        raise PlanError(f"The frequency of {khz!r} kHz is not a positive number.")
    period = round(20000 / khz)
    if not 1 <= period <= _MAX_WORD:
        raise PlanError(f"The frequency of {khz!r} kHz cannot be sent to the controller.")
    return period


def laser_on_delay_words(us: int) -> tuple[int, int]:
    """The laser-on delay in microseconds: the magnitude, then 0x8000 if negative."""
    if not _is_whole(us) or abs(us) > _MAX_WORD:
        raise PlanError(
            f"The laser-on delay of {us!r} us is not a whole number from -65535 to 65535."
        )
    return signed_delay(us)


def laser_off_delay_word(us: int) -> int:
    """The laser-off delay in microseconds, as it is. Never negative."""
    return _word(us, "laser-off delay in microseconds")


def polygon_delay_words(us: int, dialect: str) -> tuple[int, ...]:
    """The polygon delay: tens of microseconds in ``ezcad``; microseconds and a sign word
    in ``galvoplotter``.

    EZCAD2 sent 10 for its 100 us default (ThreeOvals.pcap; report 01, C18). galvoplotter
    sends the microseconds unchanged. Negative delays are refused in both, so the sign
    word is always 0.
    """
    _word(us, "polygon delay in microseconds")
    if dialect == "ezcad":
        return (_word(round(us / 10), "polygon delay in tens of microseconds"),)
    if dialect == "galvoplotter":
        return (us, 0)
    raise ConfigError(f"The controller dialect {dialect!r} is unknown.")


def open_mo_delay_count(ms: float) -> int:
    """The wait after opening the oscillator, in ``listDelayTime`` counts of 10 us: ms x 100.

    Less than :data:`MIN_OPEN_MO_DELAY_MS` is refused (lmc D4)."""
    if not _is_number(ms) or ms < 0:
        raise PlanError(f"The open-oscillator delay of {ms!r} ms is not a number of 0 or more.")
    if ms < MIN_OPEN_MO_DELAY_MS:
        raise PlanError(
            f"The open-oscillator delay of {ms!r} ms is under the {MIN_OPEN_MO_DELAY_MS:g} ms "
            f"this station accepts: the laser source needs that long before it marks."
        )
    return _word(round(ms * 100), "open-oscillator delay in tens of microseconds")


def end_delay_count(us: float) -> int:
    """The wait after the last mark, in ``listDelayTime`` counts of 10 us: us / 10."""
    if not _is_number(us) or us < 0:
        raise PlanError(f"The end delay of {us!r} us is not a number of 0 or more.")
    return _word(round(us / 10), "end delay in tens of microseconds")


def jump_delay_word(count: int) -> int:
    """The jump delay, as the raw count from the settings (its unit is not settled)."""
    return _word(count, "jump delay")


def light_word(settings: ControllerSettings) -> int:
    """The output word with only the red pointer's bit set.

    Bit 0 is refused: galvoplotter raises it while marking, and nobody knows what it drives
    on a B4.
    """
    bit = settings.red_light_bit
    if not _is_whole(bit) or not 1 <= bit <= 15:
        raise ConfigError(f"The red pointer bit {bit!r} is not one of the output bits 1 to 15.")
    return 1 << bit


def distance_word(start: tuple[int, int], end: tuple[int, int]) -> int:
    """The fourth word of a jump or mark: whole galvo units from start to end, at most 0xFFFF.

    The square root is cut to a whole number, as galvoplotter's ``int(abs(complex))`` does.
    """
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    return min(math.isqrt(dx * dx + dy * dy), _MAX_WORD)


def jump(to: tuple[int, int], start: tuple[int, int]) -> Command:
    """``listJumpTo`` from ``start`` to ``to``, angle word 0."""
    return (op.listJumpTo, to[0], to[1], 0, distance_word(start, to))


def mark(to: tuple[int, int], start: tuple[int, int]) -> Command:
    """``listMarkTo`` from ``start`` to ``to``, angle word 0."""
    return (op.listMarkTo, to[0], to[1], 0, distance_word(start, to))


# ------------------------------------------------------------------------ coordinates


def to_galvo(p: Point, field: FieldCalibration) -> tuple[int, int]:
    """A FIELD point in mm as the two position words, or ``PlanError``.

    ``u = 65536 / field_size_mm``; ``gx = x * u * scale_x``, ``gy = y * u * scale_y``;
    negate ``gx`` if ``flip_x`` and ``gy`` if ``flip_y``; the first word is
    ``round(0x8000 + (gy if swap_xy else gx))`` and the second the other one. A point
    outside ``field.window_mm`` (edges included in the window) or a word outside 0..65535
    is refused. Nothing is clamped or skipped.
    """
    u = units_per_mm(field)
    scale_x, scale_y = field.scale_x, field.scale_y
    if not (_is_number(scale_x) and _is_number(scale_y) and scale_x > 0 and scale_y > 0):
        raise ConfigError(f"The field scale trims {scale_x!r}, {scale_y!r} are not positive.")
    x, y = p
    min_x, min_y, max_x, max_y = field.window_mm
    if not (min_x <= x <= max_x and min_y <= y <= max_y):
        raise PlanError(f"The point ({x}, {y}) mm is outside the field window.")
    gx = x * u * scale_x
    gy = y * u * scale_y
    if field.flip_x:
        gx = -gx
    if field.flip_y:
        gy = -gy
    first, second = (gy, gx) if field.swap_xy else (gx, gy)
    if not (math.isfinite(first) and math.isfinite(second)):
        raise PlanError(f"The point ({x}, {y}) mm cannot be turned into galvo units.")
    word1 = round(CENTRE + first)
    word2 = round(CENTRE + second)
    if not (0 <= word1 <= _MAX_WORD and 0 <= word2 <= _MAX_WORD):
        raise PlanError(f"The point ({x}, {y}) mm lies beyond the controller's 16-bit range.")
    return word1, word2


def red_trim(p: Point, field: FieldCalibration) -> Point:
    """A preview point moved to where the red pointer must aim for the dot to land where the
    beam will: ``(x * red_scale_x + red_offset_x, y * red_scale_y + red_offset_y)`` in mm."""
    scale_x, scale_y = field.red_scale
    offset_x, offset_y = field.red_offset_mm
    if not (_is_number(scale_x) and _is_number(scale_y) and scale_x > 0 and scale_y > 0):
        raise ConfigError(f"The red pointer scale {field.red_scale!r} is not positive.")
    if not (_is_number(offset_x) and _is_number(offset_y)):
        raise ConfigError(f"The red pointer offset {field.red_offset_mm!r} is not a number.")
    return (p[0] * scale_x + offset_x, p[1] * scale_y + offset_y)


def to_galvo_red(p: Point, field: FieldCalibration) -> tuple[int, int]:
    """A preview point for the red pointer: :func:`red_trim`, then mapped (and checked
    against the window) by :func:`to_galvo`."""
    return to_galvo(red_trim(p, field), field)


# --------------------------------------------------------- connect, identify, init, exit


def safe_state(settings: ControllerSettings) -> tuple[Command, ...]:
    """The first thing sent on every connect, and what ``stop()`` sends from idle:
    oscillator off, stop any list, oscillator off again, outputs off.

    The oscillator-off comes first for rule S9. A stopped list no longer closes the
    oscillator itself, so with ``StopExecute`` first (the contract's table, and the order
    of every program known to drive these boards) a host that died right after it would
    leave the oscillator on. With the oscillator-off first, a host that dies after one
    transfer has closed it: in ``galvoplotter`` the list runs on and closes it once more
    itself; in ``ezcad``, whose lists hold no oscillator command since 2026-11-18, the list
    runs on dark, and nothing can open the oscillator again.
    """
    _dialect(settings)
    return ((op.Fiber_SetMo, 0), (op.StopExecute,), (op.Fiber_SetMo, 0), (op.WritePort, 0))


def identify(settings: ControllerSettings) -> tuple[Command, ...]:
    """Serial number, then version. EZCAD2 asks the version with 1; galvoplotter with 0."""
    if _dialect(settings) == "ezcad":
        return ((op.GetSerialNo,), (op.GetVersion, 1))
    return ((op.GetSerialNo,), (op.GetVersion, 0))


def correction_table(cor: CorTable | None) -> tuple[Command, ...]:
    """``WriteCorTable(1)`` and one ``WriteCorLine`` per entry (flag 0 for the first, 1
    after; no reply is read for them), or ``WriteCorTable(0)`` when there is no table."""
    if cor is None:
        return ((op.WriteCorTable, 0),)
    lines = tuple(
        (op.WriteCorLine, dx, dy, 0 if index == 0 else 1)
        for index, (dx, dy) in enumerate(cor.entries)
    )
    return ((op.WriteCorTable, 1), *lines)


def init(settings: ControllerSettings, cor: CorTable | None) -> tuple[Command, ...]:
    """The start-up sequence after identify, correction table included.

    ``ezcad`` is EZCAD2's start-up on this B4, as recorded at commissioning (A12, the
    recording of 2026-11-17): ``Fiber_GetStMO_AP``, the reset 0x0003, ``Reset(1)``, the
    table, the modes and constants with ``SetStandby``'s third word 1, ``WritePort(0)``,
    ``EnableZ``, ``InputPort(4)``, ``InputPort(1)``, ``EnableZ``. Balor's recording of
    another board (blobs ``init``) had no ``Reset(1)`` and no third word, and
    ``WriteAnalogPort1(0x7FF)`` where the B4 has the two ``InputPort``. EZCAD2 asks
    ``Fiber_GetStMO_AP`` before the reset; the contract's table placed it after
    ``SetFlyRes``. A status poll EZCAD2 sends after ``Fiber_SetMo(0)`` is left out, and so
    are the board reads it makes at program start only. ``galvoplotter`` is its
    ``init_laser()``: reset 0x0040, without ``Fiber_GetStMO_AP`` and ``WritePort(0)``.

    Wait :data:`INIT_SETTLE_S` after sending it. A setting that is not a word raises
    ``ConfigError``.
    """
    s = settings
    ezcad = _dialect(settings) == "ezcad"
    standby: Command = (op.SetStandby, *s.standby, *((EZCAD_STANDBY_WORD_3,) if ezcad else ()))
    middle: tuple[Command, ...] = (
        (op.EnableLaser,),
        (op.SetControlMode, s.control_mode),
        (op.SetLaserMode, s.laser_mode),
        (op.SetDelayMode, s.delay_mode),
        (op.SetTiming, s.timing_mode),
        standby,
        (op.SetFirstPulseKiller, s.first_pulse_killer),
        (op.SetPwmHalfPeriod, s.pwm_half_period),
        (op.SetPwmPulseWidth, s.pwm_pulse_width),
        (op.Fiber_SetMo, 0),
        (op.SetFpkParam2, *s.fpk_param2),
        (op.SetFlyRes, *s.fly_res),
    )
    table = correction_table(cor)
    if ezcad:
        start: tuple[Command, ...] = ((op.Fiber_GetStMO_AP,), (op.EzcadReset,), (op.Reset, 1))
        enable_z: tuple[Command, ...] = (
            (op.EnableZ,),
            (op.InputPort, 4),
            (op.InputPort, 1),
            (op.EnableZ,),
        )
        return _checked_settings((*start, *table, *middle, (op.WritePort, 0), *enable_z))
    enable_z = ((op.EnableZ,), (op.WriteAnalogPort1, 0x7FF), (op.EnableZ,))
    return _checked_settings(((op.Reset,), *table, *middle, *enable_z))


def harmless_packet(settings: ControllerSettings, field: FieldCalibration) -> bytes:
    """The one list packet that overwrites the board's memory with something that cannot
    emit, and brings the beam home: ``listReadyMark``, ``listJumpSpeed``, ``listJumpDelay``
    and a jump to the centre, then padding. The same packet every time, in both dialects.

    It is what EZCAD2 sends when it quits or ends a preview (blobs ``quit`` and ``end``; the
    contract's table named the jump alone). EZCAD2 asks the board where the beam is and
    measures the jump from there; ours never relies on a position, and says the longest
    length there is (:data:`HOME_FROM_UNKNOWN`). galvoplotter's own ``abort()`` sends
    padding only and leaves the beam where it was; ours jumps home there too, because every
    list we send but a preview's loop list measures its first jump from the centre.
    """
    _dialect(settings)
    try:
        speed = speed_word(settings.jump_speed_mm_s, field, settings)
        delay = jump_delay_word(settings.jump_delay)
    except PlanError as exc:
        raise ConfigError(str(exc)) from exc
    commands: tuple[Command, ...] = (
        (op.listReadyMark,),
        (op.listJumpSpeed, speed),
        (op.listJumpDelay, delay),
        (op.listJumpTo, CENTRE, CENTRE, 0, HOME_FROM_UNKNOWN),
    )
    (packet,) = build_packets(commands)
    return packet


def harmless_list(settings: ControllerSettings, field: FieldCalibration) -> tuple[Step, ...]:
    """``ResetList``, the harmless packet, ``SetEndOfList(0)``, ``ExecuteList``."""
    return (
        (op.ResetList,),
        harmless_packet(settings, field),
        (op.SetEndOfList, 0),
        (op.ExecuteList,),
    )


def exit_sequence(settings: ControllerSettings, field: FieldCalibration) -> tuple[Step, ...]:
    """Stop anything: oscillator off, ``StopExecute``, oscillator off, the harmless list,
    then oscillator off and outputs off. The same in both dialects.

    Two orders differ from the contract's table. The oscillator-off comes before
    ``StopExecute`` (see :func:`safe_state`). And the harmless list comes straight after
    the oscillator is off, before the outputs are switched off: a mark chunk left in the
    board's memory could be run again by a hardware input, so writing over it is the first
    thing tried once the oscillator is off, before anything else that can fail.
    """
    _dialect(settings)
    return (
        (op.Fiber_SetMo, 0),
        (op.StopExecute,),
        (op.Fiber_SetMo, 0),
        *harmless_list(settings, field),
        (op.Fiber_SetMo, 0),
        (op.WritePort, 0),
    )


# ---------------------------------------------------------------------------- preview


def preview_before(settings: ControllerSettings) -> tuple[Command, ...]:
    """Single commands before the preview list.

    ``ezcad``: red pointer on with ``WritePort``, then ``ResetList`` (blobs ``start``).
    ``galvoplotter``: ``ResetList``; the pointer goes on inside the list.
    """
    if _dialect(settings) == "ezcad":
        return ((op.WritePort, light_word(settings)), (op.ResetList,))
    return ((op.ResetList,),)


def preview_head(settings: ControllerSettings, field: FieldCalibration) -> tuple[Command, ...]:
    """The preview list's first commands; only ``listJumpTo`` follows them.

    ``ezcad`` (blobs ``start``): ``listReadyMark``, jump speed and mark speed both at the
    preview speed, the on, off and polygon delays at 0, jump delay 0. ``galvoplotter``
    (``lighting_configuration()`` then ``light()``): ``listReadyMark``, ``listWritePort``
    with the light bit, jump speed at the preview speed, the jump delay from the settings.
    """
    speed = speed_word(settings.preview_speed_mm_s, field, settings)
    if _dialect(settings) == "ezcad":
        return (
            (op.listReadyMark,),
            (op.listJumpSpeed, speed),
            (op.listMarkSpeed, speed),
            (op.listLaserOnDelay, 0, 0),
            (op.listLaserOffDelay, 0),
            (op.listPolygonDelay, 0),
            (op.listJumpDelay, 0),
        )
    return (
        (op.listReadyMark,),
        (op.listWritePort, light_word(settings)),
        (op.listJumpSpeed, speed),
        (op.listJumpDelay, jump_delay_word(settings.jump_delay)),
    )


# ------------------------------------------------------------------------ mark chunks
#
# One mark chunk is a complete list that marks and ends by itself at the centre of the
# field:
#
#   chunk_before        single commands: ResetList
#   the list, uploaded: chunk_head (the parameter block and the open-oscillator wait;
#                         galvoplotter: the oscillator-on in front of that wait)
#                       + jump to the first point (from the centre)
#                       + oscillator_open (nothing, in both dialects)
#                       + the jumps and marks + oscillator_close (the end delay;
#                         galvoplotter: then the oscillator-off)
#                       + chunk_tail (the jump back to the centre)
#   chunk_arm           single commands once the chunk is in the board; none can emit
#   chunk_open          ezcad: Fiber_SetMo(1), the very last write before ExecuteList
#   ExecuteList
#   chunk_after         single commands, once the list has finished: Fiber_SetMo(0)
#
# before_first_chunk comes once before the first chunk's chunk_before, and after_last_chunk
# once after the last chunk has finished, in place of its chunk_after.
#
# In ezcad the one single command that opens the oscillator is chunk_open, and SafeLink
# holds it to a rule of its own (link.py, "the oscillator rule"). In galvoplotter no single
# command opens it: galvoplotter itself sends WritePort with bit 0 and Fiber_SetMo(1) before
# it uploads; here the oscillator-on is in the list, and bit 0 is raised only once the whole
# chunk is in the board.


def before_first_chunk(settings: ControllerSettings) -> tuple[Command, ...]:
    """``ezcad``: red pointer off, then ``Fiber_GetStMO_AP``, the source status EZCAD2 reads
    before every job (blobs ``mark_prefix``; not in the contract's table). ``galvoplotter``:
    nothing."""
    if _dialect(settings) == "ezcad":
        return ((op.WritePort, 0), (op.Fiber_GetStMO_AP,))
    return ()


def chunk_before(settings: ControllerSettings) -> tuple[Command, ...]:
    """Single commands before each chunk's upload: ``ResetList``."""
    _dialect(settings)
    return ((op.ResetList,),)


def chunk_arm(settings: ControllerSettings) -> tuple[Command, ...]:
    """Single commands once a chunk's upload is whole, before the start's last checks and
    :func:`chunk_open`.

    ``galvoplotter`` (``marking_configuration()``): ``WritePort`` with bit 0, which
    galvoplotter raises while it marks. ``ezcad``: nothing. Nothing here can emit:
    galvoplotter's ``Fiber_SetMo(1)`` is never sent; its list opens the oscillator itself.
    """
    if _dialect(settings) == "ezcad":
        return ()
    return ((op.WritePort, _LASER_BIT_WORD),)


def chunk_open(settings: ControllerSettings) -> tuple[Command, ...]:
    """The single command that opens the oscillator for a chunk: SafeLink sends it as the
    very last write before that chunk's ``ExecuteList``, once the whole chunk is in the
    board and every check has passed, and nothing else between the two.

    ``ezcad``: ``Fiber_SetMo(1)``, as EZCAD2 sends it before every mark list on this B4
    (A12; owner decision of 2026-11-18). EZCAD2 sends it before it uploads the list,
    after ``ResetList``, ``GetPositionXY`` and ``GotoXY``; ours comes after the upload, so
    that a host lost during an upload, or a start refused after it, leaves the oscillator
    off. ``galvoplotter``: nothing; its list opens the oscillator itself.
    """
    if _dialect(settings) == "ezcad":
        return ((op.Fiber_SetMo, 1),)
    return ()


def chunk_head(
    params: LaserParams, settings: ControllerSettings, field: FieldCalibration
) -> tuple[Command, ...]:
    """A mark chunk's first commands: the open-oscillator wait and the parameter block of one
    pass, before the chunk's first jump.

    ``ezcad`` (this B4's EZCAD2, A12, the A8 square at 22:56:17.93): ``listReadyMark``, the
    open-oscillator wait, Q-switch period, mark current, jump speed, mark speed, laser-on,
    laser-off and polygon delays, jump delay. No ``listFiberOpenMO``: the host opens the
    oscillator with :func:`chunk_open` just before the list runs, so the wait is served
    first, as EZCAD2 serves it (since owner decision of 2026-11-18; until then the list
    opened the oscillator itself, after the jump delay). ``galvoplotter``
    (``marking_configuration()``, ``set()``, ``goto()``): ``listReadyMark``,
    ``listFiberOpenMO(1)`` (ours, where galvoplotter has sent ``Fiber_SetMo(1)`` before the
    list), the open-oscillator wait, ``listWritePort`` with bit 0, jump speed, mark
    current, Q-switch period, mark speed, the three delays, jump delay.

    In ``galvoplotter`` the oscillator-on stands before anything in the list takes time (lmc
    D1, the designer's ruling 1 of 2026-11-16), so that a chunk has its one oscillator-on
    behind it as soon as the board has begun it, however fast or slow the board's jumps
    are, and a stop never finds a chunk that may still open it. In both dialects the
    oscillator is then on during the chunk's first jump, as during every later jump of it.

    A pulse width is refused: it is for MOPA sources, and its list command is never sent.
    """
    name = _dialect(settings)
    if params.pulse_width_ns is not None:
        raise PlanError("A pulse width was asked for, but the B4 20W's source has none.")
    period = qswitch_period(params.frequency_khz)
    current = power_word(params.power_pct)
    jump_speed = speed_word(settings.jump_speed_mm_s, field, settings)
    mark_speed = speed_word(params.speed_mm_s, field, settings)
    on_delay = (op.listLaserOnDelay, *laser_on_delay_words(settings.laser_on_delay_us))
    off_delay = (op.listLaserOffDelay, laser_off_delay_word(settings.laser_off_delay_us))
    polygon = (op.listPolygonDelay, *polygon_delay_words(settings.polygon_delay_us, name))
    jump_delay = (op.listJumpDelay, jump_delay_word(settings.jump_delay))
    open_wait = (op.listDelayTime, open_mo_delay_count(settings.open_mo_delay_ms))
    if name == "ezcad":
        return (
            (op.listReadyMark,),
            open_wait,
            (op.listQSwitchPeriod, period),
            (op.listMarkCurrent, current),
            (op.listJumpSpeed, jump_speed),
            (op.listMarkSpeed, mark_speed),
            on_delay,
            off_delay,
            polygon,
            jump_delay,
        )
    return (
        (op.listReadyMark,),
        (op.listFiberOpenMO, 1),
        open_wait,
        (op.listWritePort, _LASER_BIT_WORD),
        (op.listJumpSpeed, jump_speed),
        (op.listMarkCurrent, current),
        (op.listQSwitchPeriod, period),
        (op.listMarkSpeed, mark_speed),
        on_delay,
        off_delay,
        polygon,
        jump_delay,
    )


def oscillator_open(settings: ControllerSettings) -> tuple[Command, ...]:
    """In-list commands after the jump to the chunk's first point and before its first mark:
    nothing, in both dialects.

    The open-oscillator wait is in :func:`chunk_head`, before the first jump, in both, with
    ``listFiberOpenMO(1)`` in front of it in ``galvoplotter``. Until lmc D1 (the designer's
    ruling 1 of 2026-11-16) the ``ezcad`` dialect had the oscillator-on and its wait here,
    where EZCAD2 had them on Balor's board (ThreeOvals.pcap).
    """
    _dialect(settings)
    return ()


def oscillator_close(settings: ControllerSettings) -> tuple[Command, ...]:
    """In-list commands after the last mark: the end delay, and in ``galvoplotter`` then
    ``listFiberOpenMO(0)``.

    ``ezcad`` (A12): the end delay alone, as EZCAD2 ends a list on this B4. The list does
    not close the oscillator: the host does, with :func:`chunk_after`, once the list has
    ended (owner decision of 2026-11-18). ``galvoplotter``: the end delay and the
    oscillator-off, our addition, so that the board itself drops the oscillator even if the
    host is gone.
    """
    end = (op.listDelayTime, end_delay_count(settings.end_delay_us))
    if _dialect(settings) == "ezcad":
        return (end,)
    return (end, (op.listFiberOpenMO, 0))


def chunk_tail(settings: ControllerSettings, start: tuple[int, int]) -> tuple[Command, ...]:
    """In-list commands after :func:`oscillator_close`, the beam being at ``start``: the
    jump home to the centre, in both dialects and after every chunk, so that the next list
    starts from a known point. (EZCAD2's list jumps home once, at its end, after its end
    delay; galvoplotter's never does.)"""
    _dialect(settings)
    return (jump((CENTRE, CENTRE), start),)


def chunk_after(settings: ControllerSettings) -> tuple[Command, ...]:
    """Single commands once a chunk's list has finished, before anything of the next chunk:
    the oscillator off, in both dialects.

    ``ezcad``: this is what closes the oscillator that :func:`chunk_open` opened, as EZCAD2
    sends ``Fiber_SetMo(0)`` once its list has ended (A12; about 54 ms after the A8 square
    began). ``galvoplotter``: once more, after the list has closed it itself. SafeLink
    demands exactly this. After a job's last chunk :func:`after_last_chunk` takes its
    place, and begins with the same oscillator-off."""
    _dialect(settings)
    return ((op.Fiber_SetMo, 0),)


def after_last_chunk(settings: ControllerSettings, field: FieldCalibration) -> tuple[Step, ...]:
    """After the job's last chunk, in both dialects: oscillator off; the harmless list
    written over the chunk (``ResetList``, the packet, ``SetEndOfList(0)``); the mark time;
    ``ExecuteList``; outputs off.

    Each reference has its own order here (EZCAD2, blobs ``mark_suffix``: ``WritePort(0)``,
    ``Fiber_SetMo(0)``, ``GetMarkTime(3)``; galvoplotter, ``initial_configuration()``:
    ``Fiber_SetMo(0)``, ``WritePort(0)``, ``GetMarkTime(3)``) and neither writes anything
    over its list. Ours is neither, on purpose: the last chunk stays in the board's memory
    until something is written over it, and a hardware input could run it again, so that
    comes first once the oscillator is off. The mark time is asked before the harmless
    list is run, while the time on the board is still the chunk's.
    """
    reset, packet, commit, execute = harmless_list(settings, field)
    return (
        (op.Fiber_SetMo, 0),
        reset,
        packet,
        commit,
        (op.GetMarkTime, GET_MARK_TIME_ARGUMENT),
        execute,
        (op.WritePort, 0),
    )
