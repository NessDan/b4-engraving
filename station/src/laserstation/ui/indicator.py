"""The lamps and the buzzer.

Four lamps sit behind a printed label strip: GOLD, BLACK, LASER and OK. ``LAMP_TABLE`` is the
contract's lamp table as data and ``frame_for`` reads it; nothing else decides what the lamps
show. ``lamp_is_lit`` is the rhythm, as pure arithmetic on the time.

The real indicators (four GPIO lamps, one RGB lamp, the Pi's own green lamp) run one small
daemon thread each that samples ``lamp_is_lit`` about 25 times a second. ``show`` only swaps
a reference. A failed write is logged once per output and retried on every update, so the
other lamps keep working and a glitch heals; nothing is ever raised into the caller after
construction. Each real indicator has ``healthy``: False while any lamp is not showing what
it was given, so the station can refuse to arm with lamps that may lie. ``close`` returns
within about a second, switches everything off and releases the pins.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from laserstation.errors import ConfigError
from laserstation.model import MaterialProfile, Outcome, StationMode, StationStatus
from laserstation.ui.problems import PROBLEMS, shown_problem

log = logging.getLogger(__name__)


class Blink(str, Enum):  # noqa: UP042  the contract's form, as in model.py
    OFF = "off"
    ON = "on"
    SLOW = "slow"
    FAST = "fast"
    HEARTBEAT = "heartbeat"
    """One short flash every 4 s."""
    HEARTBEAT2 = "heartbeat2"
    """Two short flashes every 4 s."""
    # counted flashes are expressed with LampFrame.laser_count


# Each rhythm: (period, lit stretches within the period), in microseconds from t = 0.
# SLOW is 1 Hz, FAST is 4 Hz, a heartbeat flash is 80 ms (contracts/ui.md, indicator.py).
_RHYTHMS_US: dict[Blink, tuple[int, tuple[tuple[int, int], ...]]] = {
    Blink.SLOW: (1_000_000, ((0, 500_000),)),
    Blink.FAST: (250_000, ((0, 125_000),)),
    Blink.HEARTBEAT: (4_000_000, ((0, 80_000),)),
    Blink.HEARTBEAT2: (4_000_000, ((0, 80_000), (400_000, 480_000))),
}

# Counted flashes: 250 ms on, 250 ms off, N times, then 1.5 s dark.
_COUNT_ON_US = 250_000
_COUNT_STEP_US = 500_000
_COUNT_PAUSE_US = 1_500_000


def lamp_is_lit(blink: Blink, t: float, count: int = 0) -> bool:
    """Whether a lamp showing ``blink`` is lit ``t`` seconds after its pattern started.

    With ``count`` above 0 the lamp shows counted flashes instead and ``blink`` is ignored:
    ``count`` flashes of 250 ms on and 250 ms off, then 1.5 s dark, repeating. Every
    pattern starts lit at t = 0. The time is rounded to whole microseconds first, so the
    edges of a flash do not move with floating-point noise.
    """
    us = round(t * 1_000_000)
    if count > 0:
        phase = us % (count * _COUNT_STEP_US + _COUNT_PAUSE_US)
        return phase < count * _COUNT_STEP_US and phase % _COUNT_STEP_US < _COUNT_ON_US
    if blink is Blink.OFF:
        return False
    if blink is Blink.ON:
        return True
    period, stretches = _RHYTHMS_US[blink]
    phase = us % period
    return any(start <= phase < end for start, end in stretches)


# ------------------------------------------------------------------------- the lamp table


@dataclass(frozen=True)
class LampFrame:
    """What the four lamps and the buzzer show at one moment."""

    gold: Blink = Blink.OFF
    black: Blink = Blink.OFF
    laser: Blink = Blink.OFF
    ok: Blink = Blink.OFF
    laser_count: int = 0
    """When above 0 the LASER lamp flashes this many times, pauses, and repeats."""
    beep: str = ""
    """"", "short", "double", "long", "tick" or "lift"."""


class Situation(str, Enum):  # noqa: UP042  as in model.py
    """The rows of the contract's lamp table."""

    STARTING = "starting"
    NOTHING_TO_DO = "nothing_to_do"
    JOB_WAITING_LASER_OFF = "job_waiting_laser_off"
    JOB_WAITING_LASER_ON = "job_waiting_laser_on"
    ARMED = "armed"
    PREVIEW = "preview"
    HOLDING = "holding"
    RELEASING = "releasing"
    """The hold has completed: lifting the foot engraves (the owner's decision of
    2026-11-16)."""
    MARKING = "marking"
    DONE = "done"
    STOPPED = "stopped"
    PROBLEM = "problem"


HELD_TOO_LONG_NOTICE = "Held too long: lift, then hold again."
"""What the station says (``StationStatus.notice`` and its message) when the foot stayed down
past the release window after a completed hold, so nothing was engraved. The small screen
shows it as "HELD TOO LONG"."""


@dataclass(frozen=True)
class LampRow:
    situation: str
    """The situation in the operator's words, as the printed card names it."""
    job: Blink
    """The job's lamp: GOLD or BLACK, from the material profile."""
    laser: Blink
    ok: Blink
    beep: str = ""
    laser_counts_problem: bool = False
    """The LASER lamp flashes the problem's count (``PROBLEMS[problem].flashes``)."""
    live_problem_count: bool = False
    """A ``status.problem`` set while in this row adds its count on the LASER lamp and the
    problem row's beep; the job's lamp and OK stay as the row says (the pedal is live)."""


# Short names for the table below, so that each entry fits on one line.
OFF, ON, SLOW, FAST, HEARTBEAT = Blink.OFF, Blink.ON, Blink.SLOW, Blink.FAST, Blink.HEARTBEAT

LAMP_TABLE: dict[Situation, LampRow] = {
    # | Starting | off | off | fast blink | |
    Situation.STARTING: LampRow("Starting", OFF, OFF, FAST),
    # | Nothing to do (LASER_OFF or NOT_ARMED, no job) | off | off | one short flash every 4 s | |
    Situation.NOTHING_TO_DO: LampRow("Nothing to do", OFF, OFF, HEARTBEAT),
    # | A job is waiting, laser off (LASER_OFF with a job) | **on** | off | flash every 4 s | |
    Situation.JOB_WAITING_LASER_OFF: LampRow("Job waiting, laser off", ON, OFF, HEARTBEAT),
    # | Laser on, pedal dead, a job is waiting (NOT_ARMED with a job, no outcome) | on | off |
    # slow blink: "switch the laser off and on" | |
    Situation.JOB_WAITING_LASER_ON: LampRow("Job waiting, pedal dead", ON, OFF, SLOW),
    # | Armed: the pedal is live (ARMED) | slow blink | off | off | one short beep on entering |
    # (not in the contract: a problem set here also counts on LASER, see situation_for)
    Situation.ARMED: LampRow("Armed: pedal live", SLOW, OFF, OFF, "short", live_problem_count=True),
    # | Red dot tracing (PREVIEW) | fast blink | off | off | |
    # (not in the contract: a problem set here also counts on LASER, see situation_for)
    Situation.PREVIEW: LampRow("Red dot tracing", FAST, OFF, OFF, live_problem_count=True),
    # | Hold in progress, about to fire (HOLDING) | on | **fast blink** | off | ticking |
    Situation.HOLDING: LampRow("Holding: about to fire", ON, FAST, OFF, beep="tick"),
    # Not in the contract yet (the owner's decision of 2026-11-16: the laser fires on the
    # release after a completed hold). | Hold done: lift your foot, it engraves (RELEASING) |
    # on | fast blink | **fast blink** | fast beeping |. Told apart from holding and from
    # engraving by position: OK, dark in both, now blinks beside LASER. And by rhythm: LASER
    # blinks where engraving holds it on, and the buzzer beeps fast where holding ticks. On
    # one lamp it is the only SLOW of a laser state (``single_lamp``).
    Situation.RELEASING: LampRow("Hold done: lift your foot", ON, FAST, FAST, beep="lift"),
    # | Engraving (MARKING) | on | **on** | off | |
    Situation.MARKING: LampRow("Engraving", ON, ON, OFF),
    # | Finished well (NOT_ARMED, outcome DONE) | off | off | **on** | two beeps |
    # NOT the contract's steady ON: "DONE. SWITCH LASER OFF" asks him to act, and the contract
    # also says "a state that asks him to act blinks", so a lamp frozen by a crash never looks
    # like an instruction. OK slow, as in "job waiting, pedal dead": go to the laser switch.
    Situation.DONE: LampRow("Finished well", OFF, OFF, SLOW, beep="double"),
    # | Stopped with the pedal (NOT_ARMED, outcome STOPPED) | off | slow blink | on | one long
    # beep |
    Situation.STOPPED: LampRow("Stopped with the pedal", OFF, SLOW, ON, beep="long"),
    # | A problem (`status.problem` set) | off | N flashes, a pause, repeat | off | one long beep
    # on entering |
    Situation.PROBLEM: LampRow("A problem", OFF, OFF, OFF, "long", laser_counts_problem=True),
}

# | Backend not reached for 10 minutes (any calm state) | as above | as above | two flashes
# every 4 s instead of one | |
BACKEND_SILENT_OK: dict[Blink, Blink] = {Blink.HEARTBEAT: Blink.HEARTBEAT2}
"""Backend not reached for 10 minutes: the OK lamp's heartbeat becomes a double flash."""
BACKEND_SILENT_SITUATION = "Backend not reached for 10 min"
LIVE_PROBLEM_SITUATION = "A problem while armed or red dot"
"""The card's name for a ``live_problem_count`` row with a problem set."""

# The modes in which the pedal is live or the laser is about to fire or firing.
_LIVE: dict[StationMode, Situation] = {
    StationMode.ARMED: Situation.ARMED,
    StationMode.PREVIEW: Situation.PREVIEW,
    StationMode.HOLDING: Situation.HOLDING,
    StationMode.RELEASING: Situation.RELEASING,
    StationMode.MARKING: Situation.MARKING,
}


def situation_for(status: StationStatus) -> Situation:
    """Which row of the lamp table a status is, when several could apply.

    1. A live pedal, or a laser about to fire or firing (ARMED, PREVIEW, HOLDING, RELEASING,
       MARKING), beats everything, a problem included. The problem row darkens the job's lamp
       and replaces the LASER lamp with a flash code, so letting it win here would show "pedal
       dead" while the pedal is live, or a code instead of a steady LASER while the beam is
       on. In ARMED and PREVIEW the LASER lamp is free, so ``frame_for`` adds the count of
       ``status.problem`` there (``LampRow.live_problem_count``); in HOLDING, RELEASING and
       MARKING the problem shows on the screen only, and on the lamps once the mode is calm.
    2. Otherwise a problem beats everything (``problems.shown_problem``: ``status.problem``,
       or FAULT, NOT_COMMISSIONED or an interrupted outcome).
    3. Otherwise the mode: STARTING; NOT_ARMED with outcome DONE or STOPPED; no job (nothing
       to do); a job with the laser off; a job with the laser on and the pedal dead.

    The backend-silent row is not a situation: ``frame_for`` applies it on top, and it only
    turns the OK lamp's single heartbeat into a double one.
    """
    if status.mode in _LIVE:
        return _LIVE[status.mode]
    if shown_problem(status) is not None:
        return Situation.PROBLEM
    if status.mode is StationMode.STARTING:
        return Situation.STARTING
    if status.mode is StationMode.NOT_ARMED and status.last_outcome is Outcome.DONE:
        return Situation.DONE
    if status.mode is StationMode.NOT_ARMED and status.last_outcome is Outcome.STOPPED:
        return Situation.STOPPED
    if status.job is None:
        return Situation.NOTHING_TO_DO
    if status.mode is StationMode.LASER_OFF:
        return Situation.JOB_WAITING_LASER_OFF
    return Situation.JOB_WAITING_LASER_ON


def job_lamp(status: StationStatus, materials: Mapping[str, MaterialProfile]) -> str | None:
    """ "gold" or "black" from the job's material profile; None when it cannot be told."""
    if status.job is None or status.job.material not in materials:
        return None
    lamp = materials[status.job.material].lamp
    return lamp if lamp in ("gold", "black") else None


def frame_for(
    status: StationStatus | None,
    materials: Mapping[str, MaterialProfile],
    backend_silent: bool = False,
) -> LampFrame:
    """The lamps for a status: the row of ``LAMP_TABLE`` that ``situation_for`` picks.

    Precedence (see ``situation_for``): a live pedal or a firing laser first, then a
    problem, then the mode; backend silence only changes the OK lamp of calm states.

    A problem in ARMED or PREVIEW: the row's job lamp stays (the pedal is live) and the LASER
    lamp flashes the count of ``status.problem``, with the problem's long beep. Only
    ``status.problem`` counts there, not a FAULT mode or a stale interrupted outcome.

    No status at all is all dark. "The job's lamp" is GOLD or BLACK from the material
    profile's ``lamp``. When it cannot be told (no job, a material that is not in
    ``materials``, or a ``lamp`` other than "gold" or "black") BOTH job lamps show the row's
    rhythm, so a job can never look like "nothing to do" and a live pedal is never dark.
    With ``backend_silent`` the OK lamp's heartbeat becomes a double flash; nothing else
    changes.
    """
    if status is None:
        return LampFrame()
    row = LAMP_TABLE[situation_for(status)]
    lamp = job_lamp(status, materials)
    problem = status.problem if row.live_problem_count else shown_problem(status)
    counts = row.laser_counts_problem or row.live_problem_count
    count = PROBLEMS[problem].flashes if counts and problem is not None else 0
    ok = BACKEND_SILENT_OK.get(row.ok, row.ok) if backend_silent else row.ok
    return LampFrame(
        gold=row.job if lamp in ("gold", None) else Blink.OFF,
        black=row.job if lamp in ("black", None) else Blink.OFF,
        laser=row.laser,
        ok=ok,
        laser_count=count,
        beep=LAMP_TABLE[Situation.PROBLEM].beep if count else row.beep,
    )


# ----------------------------------------------------------------------------- the buzzer

# Each beep: lit stretches in microseconds from the moment a frame with a new ``beep`` value
# arrived. "tick" and "lift" are not here: they repeat (``_TICK_*``, ``_LIFT_*``) for as long
# as the value stays.
BEEPS_US: dict[str, tuple[tuple[int, int], ...]] = {
    "short": ((0, 100_000),),
    "double": ((0, 100_000), (200_000, 300_000)),
    "long": ((0, 800_000),),
}
_TICK_PERIOD_US = 500_000
_TICK_ON_US = 50_000
_LIFT_PERIOD_US = 200_000
_LIFT_ON_US = 120_000
""""lift" (the hold is done: lift your foot to engrave): 120 ms on, 80 ms off, five times a
second, for as long as it stays. Holding's "tick" is a 50 ms click twice a second, so the
change from one to the other is heard at once, with no look at a lamp."""
REPEATING_BEEPS = frozenset({"tick", "lift"})
"""The beeps that repeat for as long as their frame stays; the others sound once."""


def buzzer_is_on(beep: str, t: float) -> bool:
    """Whether the buzzer sounds ``t`` seconds after a frame with this ``beep`` arrived.

    "short" 100 ms, "double" two of 100 ms with 100 ms between, "long" 800 ms, each once;
    "tick" 50 ms twice a second and "lift" 120 ms five times a second while it stays; "" and
    anything else is silent.
    """
    us = round(t * 1_000_000)
    if beep == "tick":
        return us % _TICK_PERIOD_US < _TICK_ON_US
    if beep == "lift":
        return us % _LIFT_PERIOD_US < _LIFT_ON_US
    return any(start <= us < end for start, end in BEEPS_US.get(beep, ()))


# --------------------------------------------------------------------- one lamp for four


_LIVE_RHYTHMS = (Blink.SLOW, Blink.FAST)


def _calm(blink: Blink) -> Blink:
    """On one lamp SLOW and FAST are kept for a live pedal; any other blink shows steady."""
    return Blink.ON if blink in _LIVE_RHYTHMS else blink


def single_lamp(frame: LampFrame) -> tuple[str, Blink, int]:
    """What one lamp shows for a frame: (which lamp it stands for, rhythm, flash count).

    On one lamp SLOW and FAST mean only "the pedal is live" (armed SLOW, red dot FAST) or
    "about to fire / firing" (FAST), so that a live pedal never looks like a dead one. By
    priority:

    0. The hold is done, lift the foot to engrave (LASER and OK both FAST, which only that
       row shows): ("laser", SLOW). Added for the owner's decision of 2026-11-16. The one
       laser state that is not FAST, so on one lamp the moment to lift is the change from
       fast to slow; the pedal is live then, as SLOW always means.
    1. LASER about to fire or firing (FAST or ON): ("laser", FAST). A firing laser never
       looks like the steady light of "a job is waiting", when hands may go in.
    2. The job's lamp blinking SLOW or FAST (the pedal is live): its rhythm, even over a
       problem's count, which alone is what a pedal-dead problem looks like.
    3. A problem: ("laser", OFF, count).
    4. LASER, then the job's lamp, then OK, with SLOW and FAST shown steady (ON): stopped
       with the pedal, a job waiting, finished well and starting are all pedal-dead.
    5. ("off", OFF, 0).

    The job's lamp is "gold", "black", or "both" when the blank is unknown.
    """
    if frame.laser is Blink.FAST and frame.ok is Blink.FAST:
        return ("laser", Blink.SLOW, 0)
    if frame.laser in (Blink.ON, Blink.FAST):
        return ("laser", Blink.FAST, 0)
    job = _job_part(frame)
    if job is not None and job[1] in _LIVE_RHYTHMS:
        return (job[0], job[1], 0)
    if frame.laser_count > 0:
        return ("laser", Blink.OFF, frame.laser_count)
    if frame.laser is not Blink.OFF:
        return ("laser", _calm(frame.laser), 0)
    if job is not None:
        return (job[0], _calm(job[1]), 0)
    if frame.ok is not Blink.OFF:
        return ("ok", _calm(frame.ok), 0)
    return ("off", Blink.OFF, 0)


def _job_part(frame: LampFrame) -> tuple[str, Blink] | None:
    """The job's lamp in a frame: ("gold" | "black" | "both", its rhythm), or None."""
    if frame.gold is not Blink.OFF and frame.black is not Blink.OFF:
        return ("both", frame.gold)
    if frame.gold is not Blink.OFF:
        return ("gold", frame.gold)
    if frame.black is not Blink.OFF:
        return ("black", frame.black)
    return None


# The RGB lamp's color for each answer of ``single_lamp`` (red, green, blue, each 0..1).
RGB_COLORS: dict[str, tuple[float, float, float]] = {
    "laser": (1.0, 0.0, 0.0),  # red
    "gold": (1.0, 0.35, 0.0),  # amber
    "black": (1.0, 1.0, 1.0),  # white
    "both": (0.0, 0.0, 1.0),  # blue: a job for a blank the strip has no lamp for
    "ok": (0.0, 1.0, 0.0),  # green
    "off": (0.0, 0.0, 0.0),
}


# --------------------------------------------------------------------------- the indicators


@runtime_checkable
class Indicator(Protocol):
    def show(self, frame: LampFrame) -> None: ...

    def close(self) -> None: ...


class NullIndicator:
    """Shows nothing. For a station without lamps. ``healthy`` is always True: there is
    nothing that can fail."""

    healthy = True

    def show(self, frame: LampFrame) -> None:
        pass

    def close(self) -> None:
        pass


class RecordingIndicator:
    """Keeps every frame it is shown, in order. For tests. ``healthy`` may be set by a test
    to pretend the lamps have failed."""

    def __init__(self) -> None:
        self.frames: list[LampFrame] = []
        self.closed = False
        self.healthy = True

    def show(self, frame: LampFrame) -> None:
        self.frames.append(frame)

    def close(self) -> None:
        self.closed = True


class _LampThread:
    """The thread the real indicators share: about 25 updates a second.

    ``show`` stores the frame and the time it arrived in one reference. The thread starts a
    frame's pattern at that time when the frame differs from the one it shows. A beep starts
    when the ``beep`` value differs from the last one, and a one-shot beep ("short",
    "double", "long") also replays whenever the frame changes, so a problem that follows a
    pedal stop (both "long") is still heard; "tick" just keeps ticking.

    Each output is written in its own ``try`` on every update. A failed write is logged once
    per output (and once more, at info, when it works again) and retried on the next update,
    so one glitch never darkens the other lamps or the lamp itself for good, and a dead
    buzzer never touches the lamps. A frame the thread cannot draw switches the lamps off
    (dark, never frozen) until a good one arrives. The thread itself never stops on an
    error; only ``close`` stops it.

    ``healthy`` is True only while every lamp output (not the buzzer) was written in an
    update that finished less than ``_STALE_S`` ago: a failed write, an undrawable frame, a
    write that hangs, or ``close`` all make it False. The station must not arm, and must
    disarm, while its indicator is not healthy (see contract_notes).

    The thread owns the hardware: when it stops it switches every output off and releases
    it, then sets ``_done``. ``close`` waits for that at most ``_CLOSE_WAIT_S`` (so it never
    blocks its caller on a hanging write), and every caller of ``close`` waits for the same
    event, so a second, concurrent ``close`` does not return before the lamps are off.

    Subclasses give the lamp levels for a frame (``_levels``) and the dark ones (``_dark``),
    write one output (``_write``), and switch off (``_switch_off``) and release
    (``_release``) everything.
    """

    _INTERVAL_S = 0.04
    _STALE_S = 1.0
    _CLOSE_WAIT_S = 1.0

    def __init__(self, name: str, clock: Callable[[], float] | None) -> None:
        self._clock = clock or time.monotonic
        self._incoming: tuple[LampFrame, float] = (LampFrame(), self._clock())
        self._frame: LampFrame | None = None
        self._frame_at = 0.0
        self._beep = ""
        self._beep_at = 0.0
        self._closed = False
        self._good_at: float | None = None
        self._warned: set[str] = set()
        self._failing: set[str] = set()
        self._stopping = threading.Event()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    @property
    def healthy(self) -> bool:
        """Whether the lamps are showing what they were last given, right now."""
        good_at = self._good_at
        fresh = good_at is not None and time.monotonic() - good_at < self._STALE_S
        return fresh and not self._closed

    def show(self, frame: LampFrame) -> None:
        if not self._closed:
            self._incoming = (frame, self._clock())

    def close(self) -> None:
        self._closed = True
        self._stopping.set()
        if not self._done.wait(self._CLOSE_WAIT_S):
            log.warning("The lamps could not be switched off: a lamp output is hanging.")

    def _run(self) -> None:
        try:
            while not self._stopping.is_set():
                try:
                    self._step()
                except Exception:  # a bug, not hardware: dark and unhealthy, keep going
                    self._warn_once("thread", "The lamps hit an unexpected error; dark.")
                    self._good_at = None
                    self._switch_off()
                self._stopping.wait(self._INTERVAL_S)
        finally:
            self._good_at = None
            self._switch_off()
            self._release()
            self._done.set()

    def _step(self) -> None:
        frame, arrived = self._incoming
        if frame != self._frame:
            self._frame, self._frame_at = frame, arrived
            if frame.beep != self._beep or frame.beep in BEEPS_US:
                self._beep, self._beep_at = frame.beep, arrived
        now = self._clock()
        try:
            levels, drawn = self._levels(frame, now - self._frame_at), True
        except Exception:
            self._warn_once("frame", "The lamps cannot show a frame, so they are dark.")
            levels, drawn = self._dark(), False
        written = [self._try_write(name, value) for name, value in levels.items()]
        self._sound(buzzer_is_on(self._beep, now - self._beep_at))
        good = drawn and all(written) and self._showing()
        self._good_at = time.monotonic() if good else None

    def _try_write(self, name: str, value: object) -> bool:
        try:
            self._write(name, value)
        except Exception:
            self._failing.add(name)
            self._warn_once(name, f"The {name} output could not be written; trying again.")
            self._on_write_error(name)
            return False
        if name in self._failing:
            self._failing.discard(name)
            log.info("The %s output works again.", name)
        return True

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log.warning(message, exc_info=True)

    def _levels(self, frame: LampFrame, t: float) -> dict[str, object]:
        raise NotImplementedError

    def _dark(self) -> dict[str, object]:
        raise NotImplementedError

    def _write(self, name: str, value: object) -> None:
        raise NotImplementedError

    def _sound(self, on: bool) -> None:
        """Drive the buzzer, if there is one. Its failures never count against health."""

    def _on_write_error(self, name: str) -> None:
        """Called after a failed write, inside the ``except``."""

    def _showing(self) -> bool:
        """False when the outputs are known not to show the station's frame."""
        return True

    def _switch_off(self) -> None:
        raise NotImplementedError

    def _release(self) -> None:
        raise NotImplementedError


def _claim(make: Callable[[int], Any], pins: Mapping[str, int]) -> dict[str, Any]:
    """One gpiozero device a pin; on any failure the ones already made are closed again."""
    devices: dict[str, Any] = {}
    for name, pin in pins.items():
        try:
            devices[name] = make(pin)
        except Exception as exc:
            for device in devices.values():
                device.close()
            raise ConfigError(f"GPIO{pin} for the {name} output cannot be used.") from exc
    return devices


class _GpioOutputs(_LampThread):
    """Writing, switching off and releasing a set of gpiozero output devices."""

    _devices: dict[str, Any]
    _lamps: tuple[str, ...]

    def _claim_all(
        self,
        make: Callable[[int], Any],
        pins: Mapping[str, int],
        pin_factory: Any,
        buzzer_pin: int | None,
    ) -> None:
        from gpiozero import DigitalOutputDevice  # noqa: PLC0415  only on the Pi, only here

        self._lamps = tuple(pins)
        self._devices = _claim(make, pins)
        if buzzer_pin is None:
            return
        try:
            self._devices |= _claim(
                lambda pin: DigitalOutputDevice(pin, pin_factory=pin_factory),
                {"buzzer": buzzer_pin},
            )
        except ConfigError:
            self._release()
            raise

    def _dark(self) -> dict[str, object]:
        return dict.fromkeys(self._lamps, 0)

    def _write(self, name: str, value: object) -> None:
        self._devices[name].value = value

    def _sound(self, on: bool) -> None:
        if "buzzer" in self._devices:
            self._try_write("buzzer", on)

    def _switch_off(self) -> None:
        for device in self._devices.values():
            try:
                device.off()
            except Exception:
                log.debug("Could not switch an output off.", exc_info=True)

    def _release(self) -> None:
        for device in self._devices.values():
            try:
                device.close()
            except Exception:
                log.debug("Could not release an output.", exc_info=True)


class FourLampIndicator(_GpioOutputs):
    """Four lamps, one GPIO pin each, and an optional buzzer, through gpiozero.

    ``active_high`` applies to the lamps; the buzzer is always driven active-high (an
    active buzzer, or a transistor in front of one). ``clock`` is for tests. A pin that
    cannot be claimed raises ``ConfigError`` and leaves every pin free.
    """

    def __init__(
        self,
        *,
        gold_pin: int,
        black_pin: int,
        laser_pin: int,
        ok_pin: int,
        buzzer_pin: int | None = None,
        active_high: bool = True,
        pin_factory: Any = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__("laserstation-lamps", clock)
        from gpiozero import DigitalOutputDevice  # noqa: PLC0415  only on the Pi, only here

        def lamp(pin: int) -> Any:
            return DigitalOutputDevice(pin, active_high=active_high, pin_factory=pin_factory)

        lamps = {"gold": gold_pin, "black": black_pin, "laser": laser_pin, "ok": ok_pin}
        self._claim_all(lamp, lamps, pin_factory, buzzer_pin)
        self._thread.start()

    def _levels(self, frame: LampFrame, t: float) -> dict[str, object]:
        return {
            "gold": lamp_is_lit(frame.gold, t),
            "black": lamp_is_lit(frame.black, t),
            "laser": lamp_is_lit(frame.laser, t, frame.laser_count),
            "ok": lamp_is_lit(frame.ok, t),
        }


class RgbLampIndicator(_GpioOutputs):
    """One RGB lamp: one thing at a time (``single_lamp``), by color (``RGB_COLORS``) and
    rhythm. Needs PWM for amber. The buzzer is driven active-high. ``clock`` is for tests."""

    def __init__(
        self,
        *,
        red_pin: int,
        green_pin: int,
        blue_pin: int,
        common_anode: bool = False,
        buzzer_pin: int | None = None,
        pin_factory: Any = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__("laserstation-rgb-lamp", clock)
        from gpiozero import PWMLED  # noqa: PLC0415  only on the Pi, only here

        def channel(pin: int) -> Any:
            return PWMLED(pin, active_high=not common_anode, pin_factory=pin_factory)

        channels = {"red": red_pin, "green": green_pin, "blue": blue_pin}
        self._claim_all(channel, channels, pin_factory, buzzer_pin)
        self._thread.start()

    def _levels(self, frame: LampFrame, t: float) -> dict[str, object]:
        which, blink, count = single_lamp(frame)
        red, green, blue = RGB_COLORS[which] if lamp_is_lit(blink, t, count) else (0, 0, 0)
        return {"red": red, "green": green, "blue": blue}


def _active_trigger(listing: str) -> str | None:
    """The active trigger in a sysfs ``trigger`` listing: the word in square brackets."""
    for word in listing.split():
        if word.startswith("[") and word.endswith("]"):
            return word[1:-1]
    return None


ONBOARD_TRIGGER_RECORD = "onboard-lamp-trigger"
"""The file in the station's run folder that keeps the Pi lamp's own trigger while the station
holds the lamp, so it can be given back after any stop (``give_back_onboard_lamp``), and so a
start after a stop that skipped ``close`` does not take the "none" it left for the original."""
_TRIGGER_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _recorded_trigger(record: Path | None) -> str | None:
    """The trigger kept in ``record``, or None: no record, or not a trigger's name."""
    if record is None:
        return None
    try:
        text = record.read_text(encoding="ascii").strip()
    except (OSError, ValueError):  # UnicodeDecodeError is a ValueError
        return None
    if _TRIGGER_NAME.fullmatch(text) is None or text == "none":
        return None
    return text


def give_back_onboard_lamp(
    led_dir: str | os.PathLike[str], run_dir: str | os.PathLike[str]
) -> bool:
    """Give the Pi's lamp back the trigger the station kept in ``run_dir``, and forget it.
    For after a stop that skipped ``close`` (the watchdog's exit, a crash, a kill by
    systemd), which leaves the lamp frozen with its trigger at "none". Returns whether a
    trigger was given back. Raises nothing: there is nothing to give back, or it is logged."""
    try:
        record = Path(run_dir) / ONBOARD_TRIGGER_RECORD
    except (TypeError, ValueError):
        return False
    original = _recorded_trigger(record)
    if original is None:
        return False
    try:
        (Path(led_dir) / "trigger").write_text(original, encoding="ascii")
    except (OSError, ValueError):
        log.warning("The Pi's own lamp could not be given back its trigger %s.", original)
        return False
    with contextlib.suppress(OSError):
        record.unlink()
    log.info("The Pi's own lamp has its trigger %s back.", original)
    return True


class OnboardLampIndicator(_LampThread):
    """The Pi's own green ACT lamp, through ``/sys/class/leds``: no wiring at all.

    One lamp and no color, so it shows one thing at a time by priority and rhythm only
    (``single_lamp``): armed and the hold done (lift the foot) are SLOW, the red dot, about to
    fire and engraving are FAST, a problem is its flash count, and every pedal-dead state (a
    job waiting, finished, stopped, starting) is steady ON or a heartbeat. It writes ``none``
    to the lamp's ``trigger`` file on start, 1 or 0 to ``brightness``, and puts the original
    trigger back on ``close``. A missing or unwritable lamp raises ``ConfigError``.

    With the trigger at ``none`` the kernel holds the last brightness. So if ``brightness``
    cannot be written, the lamp is given back to its original trigger at once (a different
    file, which usually still works), instead of being left lit or dark as it was; from then
    on the indicator leaves the lamp to the kernel and is not ``healthy`` until ``close``.

    ``keep_in`` (the station's run folder) keeps the original trigger in a file
    (``ONBOARD_TRIGGER_RECORD``) from the start until it is given back. A stop that skips
    ``close`` leaves the lamp frozen at "none"; systemd then gives it back from that file
    (``laserstation.ui.lampback``), and the next start takes the trigger from the file, not the
    "none" it finds. "none" itself is never taken for the original.
    """

    def __init__(
        self,
        *,
        led_dir: str = "/sys/class/leds/ACT",
        keep_in: str | os.PathLike[str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__("laserstation-onboard-lamp", clock)
        self._trigger = Path(led_dir) / "trigger"
        self._brightness = Path(led_dir) / "brightness"
        self._record = None if keep_in is None else Path(keep_in) / ONBOARD_TRIGGER_RECORD
        try:
            if not self._brightness.is_file():
                raise FileNotFoundError(self._brightness)
            active = _active_trigger(self._trigger.read_text(encoding="ascii"))
            self._original = _recorded_trigger(self._record) or (
                None if active == "none" else active
            )
            self._keep_original()
            self._trigger.write_text("none", encoding="ascii")
        except OSError as exc:
            raise ConfigError(f"The Pi's own lamp at {led_dir} cannot be used.") from exc
        self._lit: bool | None = None
        self._given_back = False
        self._thread.start()

    def _keep_original(self) -> None:
        """Write the original trigger to the record, whole or not at all, before the lamp is
        taken. A record that cannot be written is logged: the lamp still works, but only
        ``close`` can give it back then."""
        record, original = self._record, self._original
        if record is None or original is None:
            return
        temporary = record.with_name(f".{record.name}.tmp")
        try:
            temporary.write_text(f"{original}\n", encoding="ascii")
            os.replace(temporary, record)
        except OSError:
            log.warning("The Pi's lamp's own trigger could not be kept in %s.", record.parent)
            with contextlib.suppress(OSError):
                temporary.unlink()

    def _levels(self, frame: LampFrame, t: float) -> dict[str, object]:
        _which, blink, count = single_lamp(frame)
        return {"lamp": lamp_is_lit(blink, t, count)}

    def _dark(self) -> dict[str, object]:
        return {"lamp": False}

    def _write(self, _name: str, value: object) -> None:  # one output: "lamp"
        if self._given_back or value == self._lit:
            return
        self._brightness.write_text("1" if value else "0", encoding="ascii")
        self._lit = bool(value)

    def _on_write_error(self, _name: str) -> None:
        self._given_back = True
        self._release()

    def _showing(self) -> bool:
        return not self._given_back

    def _switch_off(self) -> None:
        try:
            self._brightness.write_text("0", encoding="ascii")
        except OSError:
            log.debug("Could not switch the Pi's lamp off.", exc_info=True)

    def _release(self) -> None:
        if self._original is None:
            return
        try:
            self._trigger.write_text(self._original, encoding="ascii")
        except OSError:
            log.debug("Could not give the Pi's lamp back.", exc_info=True)
            return
        if self._record is not None:  # given back: nothing is left for after a stop
            with contextlib.suppress(OSError):
                self._record.unlink()
