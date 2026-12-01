"""The foot pedal: from raw input words to the gestures TAP and HOLD.

Pure logic. No I/O, no clock: every time is an argument, taken from the sample itself.

The rules, in the order a reader should trust them
--------------------------------------------------
The pedal is seen only at the readings, about every 10 ms and sometimes tens of
milliseconds apart. The monitor counts only what the readings show.

1. **Debounce by time, as the contract says.** The debounced level changes once readings
   of the new level have lasted ``debounce_s`` without a reading of the old level in
   between: from the first such reading to a later one. Anything shorter is a glitch.
   One reading never counts as a press, however far apart its neighbours are.
2. **Seen whole.** A silence of more than ``debounce_s`` between two readings could hide
   a whole press or release. After one, the rest before a press starts again, and a
   press under way can no longer become a TAP or a HOLD. (A silence of more than
   ``max_sample_gap_s``, or an UNKNOWN reading, is LOST and forgets everything.)
3. **Clean** means: the readings showed the pedal up, and quiet, for ``up_before_s``, and
   that quiet ended no more than ``debounce_s`` before the press's first DOWN reading.
   Quiet means every reading UP and no silence over ``debounce_s``. A glitch breaks the
   quiet, so noise before a press makes it not clean. The last ``debounce_s`` before the
   press are the switch's own bounce and are not held against it.
4. **HOLD**, the only gesture that can lead to the laser firing: a clean press whose
   every reading, from its first DOWN reading to one ``hold_s`` later, read DOWN, with no
   silence over ``debounce_s``. A foot holding a pedal bounces only at the edges. One UP
   reading inside the press (a loose cable, hum on a floating input) means the HOLD
   will not come; the press still gives its DOWN and its UP, so it still stops the laser.
5. **TAP**: a clean press, seen whole, whose UP came ``tap_min_s``..``tap_max_s`` after
   its DOWN (the times of their first readings). Reported once the pedal has then stayed
   quietly up for ``TAP_QUIET_S`` (0.3 s, or ``up_before_s`` if shorter), with the UP's
   time: noise that carries on after the "release" is not a tap. A second press within
   that time cancels the tap. So the red dot comes on 0.3 s after the foot lifts.
6. **A pedal that reads pressed when the monitor starts** (after ``reset``, or at
   construction) is not believed for the rest of the session: no press is clean until
   the next ``reset``. That is a foot on the pedal at arming, or a pedal wired to its
   normally closed contact after commissioning; with the second, every release would
   look like a press.
7. **STUCK**: the pedal has read down for ``stuck_s``, counted from the first DOWN
   reading and across LOST, as long as the first level seen after the LOST is DOWN again.
8. **UNSTABLE**: more than ``max_glitches_per_minute`` glitches in any 60 s, or more
   than ``GLITCH_BURST`` (3) in any one second. Glitches that come within ``debounce_s``
   of the first glitch of a disturbance are that one disturbance (a switch bouncing at
   one edge), however fast the loop reads them.
9. **SLOW** (added for the owner's ruling 9 of 2026-11-16, on the designer's
   recommendation): the readings fail to cover the pedal. In the last ``SLOW_READINGS_S``
   (0.5 s) there were ``SLOW_SILENCES`` (3) or more silences of more than ``debounce_s``
   between two readings, or such silences covered more than half of it, whatever short gaps
   lie between them. A press can then come and go between two readings unseen, so a job must
   not keep running (the gate stops it). Said when it begins and again every
   ``SLOW_READINGS_S`` while it lasts; ``slow`` holds it as a level. Changed for the
   verifiers' defects D1 and D2 of 2026-11-17: it was "every reading more than
   ``debounce_s`` after the one before for over half a second, once a stretch", and the
   laser loop reads the pedal twice a turn while a job runs, so the pairs ended every
   stretch and SLOW never came.

10. **The release of a completed hold** (added for the verifiers' start attack D5 of
    2026-11-17). It fires the laser, so its ``clean`` speaks for the time after the HOLD too.
    The UP is clean only if, from the HOLD to the release, no silence over ``debounce_s``
    came, the contact was never read closed again for ``debounce_s`` or more after an
    opening shorter than ``debounce_s`` (a glitch), and the first such glitch came no more
    than twice ``debounce_s`` before the release's first UP reading. That is the switch's own
    bounce as it opens (less than ``debounce_s``), plus at most one wait for the next
    reading. A contact that shorts cleanly for two seconds and then chatters before it opens
    is the failing cable the owner's decision targets; its release is not clean, and the gate
    cancels it ("lift your foot, then hold again").

11. **HOLD_LOST** (added for the verifiers' start attack D6 of 2026-11-17): a clean press
    under way, before its HOLD, that a silence over ``debounce_s`` or a glitch has broken can
    never become a HOLD (rules 2 and 4). The monitor says so once, at the first reading down
    more than ``debounce_s`` after the break, so that the gate ends the hold at once. A break
    that the release follows within ``debounce_s`` is the release's own bounce: that press
    simply comes up, and is "released early".

The release that fires the laser (the owner's decision of 2026-11-16) is the UP of the press
whose HOLD came. It is reported once, by rule 1: only once the contact has stayed open for
``debounce_s`` after its last bounce, so a contact that bounces as it opens, for less than
``debounce_s`` (20 ms is tested), gives neither a second DOWN nor a second UP.

The price of rules 1 to 5 is paid in missed gestures, never in false ones. On the 10 ms
loop the station runs, taps from 80 ms and holds are recognised every time. On a loop as
slow as 35 ms a tap needs about 120 ms of contact. On a loop that often leaves more than
``debounce_s`` between readings no gesture is recognised at all.

The ``at`` of a DOWN or UP is the time of the first reading of the run that produced it,
and ``held_s`` of an UP is the time from the DOWN's ``at`` to its own.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from enum import Enum

from laserstation.errors import ConfigError

GLITCH_WINDOW_S = 60.0
"""The "minute" of ``max_glitches_per_minute``."""

GLITCH_BURST = 3
"""More glitches than this within one second is UNSTABLE, whatever the minute says. A
bouncing switch counts once per edge; a floating or noisy line gives more than three in
well under a second."""

TAP_QUIET_S = 0.3
"""How long the pedal must stay quietly up after a release before it is a TAP (or
``up_before_s``, if that is shorter, so a tap is settled before the next press can be
clean)."""

ALL_ONES = 0xFFFF
"""What a failed read looks like. Never believed, whatever the configuration."""

CHECKED_BITS = 0xFFF0
"""The input bits ``check_mask`` must include, the pedal's own aside. The low four are the
laser source's status lines and may be left out (interlock.md)."""
MAX_DEBOUNCE_S = 0.1
MAX_STUCK_S = 30.0

SLOW_READINGS_S = 0.5
"""The stretch rule 9 looks back over: readings that fail to cover the last this long are
SLOW, the pedal cannot be read reliably (the owner's ruling 9 of 2026-11-16). SLOW is said
again this often while it lasts."""
SLOW_SILENCES = 3
"""This many silences of more than ``debounce_s`` within ``SLOW_READINGS_S`` are SLOW, however
close together the readings between them come (the verifiers' defect D1 of 2026-11-17)."""


class Level(str, Enum):  # noqa: UP042 - written as the contract and model.py write it
    UP = "up"
    DOWN = "down"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PedalConfig:
    bit: int
    """Which bit of the input word is the pedal, 0..15."""
    pressed_level: int
    """What that bit reads while the pedal is pressed, 0 or 1."""
    idle_word: int
    """The whole input word at rest, recorded at commissioning."""
    check_mask: int = 0xFFF0
    """The other bits that must equal ``idle_word`` for a reading to be believed."""
    debounce_s: float = 0.04
    """A level counts once it has been steady this long."""
    max_sample_gap_s: float = 0.1
    """A longer silence between samples makes the state UNKNOWN."""
    up_before_s: float = 0.5
    """The pedal must have been up this long for a press to be clean."""
    tap_min_s: float = 0.06
    tap_max_s: float = 0.7
    hold_s: float = 2.0
    stuck_s: float = 10.0
    max_glitches_per_minute: int = 10

    def __post_init__(self) -> None:
        _check_pedal_config(self)


def _check_pedal_config(cfg: PedalConfig) -> None:
    """Raise ConfigError for settings that are meaningless or below the fixed floors."""

    def refuse(what: str) -> None:
        raise ConfigError(f"The pedal settings are not allowed: {what}.")

    def whole(value: object, lowest: int, highest: int) -> bool:
        return type(value) is int and lowest <= value <= highest

    if not whole(cfg.bit, 0, 15):
        refuse("bit must be a whole number from 0 to 15")
    if not whole(cfg.pressed_level, 0, 1):
        refuse("pressed_level must be 0 or 1")
    if not whole(cfg.idle_word, 0, 0xFFFF) or not whole(cfg.check_mask, 0, 0xFFFF):
        refuse("idle_word and check_mask must be 16-bit words")
    if not whole(cfg.max_glitches_per_minute, 0, 1000):
        refuse("max_glitches_per_minute must be a whole number from 0 to 1000")
    times = (
        cfg.debounce_s,
        cfg.max_sample_gap_s,
        cfg.up_before_s,
        cfg.tap_min_s,
        cfg.tap_max_s,
        cfg.hold_s,
        cfg.stuck_s,
    )
    if not all(isinstance(t, (int, float)) and math.isfinite(t) and t > 0 for t in times):
        refuse("every time must be a positive number of seconds")

    # The resting word says what the pedal bit reads with no foot on it. If that is the
    # pressed level, the polarity is wrong, and letting go would look like pressing.
    if (cfg.idle_word >> cfg.bit) & 1 == cfg.pressed_level:
        refuse("idle_word shows the pedal bit at pressed_level, so the polarity is wrong")
    if cfg.idle_word == ALL_ONES:
        refuse("an idle_word of all ones cannot be told apart from a failed reading")

    # The floors of the contract. No file can go below them.
    if cfg.hold_s < 1.0:
        refuse("hold_s must be at least 1.0")
    if cfg.tap_max_s > cfg.hold_s - 0.5:
        refuse("tap_max_s must be at most hold_s - 0.5")
    if cfg.tap_min_s < 0.03:
        refuse("tap_min_s must be at least 0.03")
    if cfg.tap_min_s > cfg.tap_max_s:
        refuse("tap_min_s must not be above tap_max_s")
    if cfg.debounce_s < 0.02:
        refuse("debounce_s must be at least 0.02")
    if cfg.up_before_s < 0.2:
        refuse("up_before_s must be at least 0.2")
    if cfg.stuck_s < cfg.hold_s + 2.0:
        refuse("stuck_s must be at least hold_s + 2")
    if cfg.max_sample_gap_s > 0.25:
        refuse("max_sample_gap_s must be at most 0.25")

    # Ceilings added after review (interlock D8): no file may switch a rule off with them.
    # A longer debounce shortens the warning and can swallow a stop press; a longer stuck
    # time leaves a pedal stuck down unnoticed; a narrower mask lets a reply swapped with
    # another command's, or a word from a failing link, read as a press.
    if cfg.debounce_s > min(MAX_DEBOUNCE_S, cfg.tap_min_s):
        refuse("debounce_s must be at most 0.1 and at most tap_min_s")
    if cfg.stuck_s > MAX_STUCK_S:
        refuse("stuck_s must be at most 30")
    must_check = CHECKED_BITS & ~(1 << cfg.bit)
    if cfg.check_mask & must_check != must_check:
        refuse("check_mask must include every input bit above the low four but the pedal's")


def level_of(word: int, cfg: PedalConfig) -> Level:
    """Read the pedal from one input word.

    UNKNOWN unless every checked bit other than the pedal's equals the resting word: a
    reply swapped with another command's must not read as a press. A word of all ones,
    which is what a failed read gives, is UNKNOWN whatever the mask says.
    """
    if type(word) is not int or not 0 <= word <= 0xFFFF or word == ALL_ONES:
        return Level.UNKNOWN
    if (word ^ cfg.idle_word) & cfg.check_mask & ~(1 << cfg.bit) != 0:
        return Level.UNKNOWN
    return Level.DOWN if (word >> cfg.bit) & 1 == cfg.pressed_level else Level.UP


class PedalEventKind(str, Enum):  # noqa: UP042 - written as the contract and model.py write it
    DOWN = "down"
    """Debounced: the pedal has gone down. ``clean`` says whether it was up for
    ``up_before_s`` first."""
    UP = "up"
    """Debounced: the pedal has come up. ``held_s`` is how long it was down."""
    TAP = "tap"
    """A clean press released after ``tap_min_s``..``tap_max_s``, then quiet for
    ``TAP_QUIET_S``. Comes after its UP, never with it, and carries the UP's time."""
    HOLD = "hold"
    """A clean press has now read DOWN at every reading for ``hold_s``. Once per press."""
    STUCK = "stuck"
    """Down for ``stuck_s``. Once per time the pedal goes down."""
    UNSTABLE = "unstable"
    """More glitches than a foot makes."""
    LOST = "lost"
    """The state became UNKNOWN: a gap between samples, or an UNKNOWN reading."""
    HOLD_LOST = "hold_lost"
    """A clean press under way can no longer become a HOLD (rule 11): a silence over
    ``debounce_s``, or a glitch, broke it. Said once, at the first reading down more than
    ``debounce_s`` after the break. Added for the verifiers' start attack D6 of 2026-11-17, so
    that the gate ends a hold that cannot complete instead of counting it down until the pedal
    faults as stuck."""
    SLOW = "slow"
    """The readings fail to cover the pedal (rule 9): in the last ``SLOW_READINGS_S``,
    ``SLOW_SILENCES`` silences of more than ``debounce_s``, or such silences over half of it.
    Said when it begins and again every ``SLOW_READINGS_S`` while it lasts. Added for the
    owner's ruling 9 of 2026-11-16: while the laser runs, the gate stops it; during a hold it
    ends the hold."""


@dataclass(frozen=True)
class PedalEvent:
    kind: PedalEventKind
    at: float
    clean: bool = False
    held_s: float = 0.0


@dataclass(frozen=True)
class _Run:
    """Readings that differ from the debounced level and have not yet counted."""

    level: Level
    first: float
    """Time of the first reading of ``level``."""


@dataclass
class _Press:
    """The debounced press in progress."""

    at: float
    """Time of its first DOWN reading."""
    clean: bool
    seen_whole: bool
    """No silence over debounce_s since its first DOWN reading."""
    may_hold: bool
    """Seen whole, and every reading since its first DOWN reading read DOWN."""
    hold_reported: bool = False
    quiet_after_hold: bool = True
    """No silence over debounce_s since its HOLD (rule 10)."""
    first_disturbed_at: float | None = None
    """The first glitch since its HOLD: a reading that broke a run of UP readings (rule 10)."""
    disturbed_at: float | None = None
    """The latest such glitch (rule 10)."""
    reclosed: bool = False
    """Since its HOLD the contact opened and was then read closed again for debounce_s or
    more (rule 10): chatter, not the release's own bounce."""
    broken_at: float | None = None
    """Before its HOLD: when a silence or a glitch broke it, so no HOLD can come (rule 11)."""
    hold_lost_said: bool = False


@dataclass(frozen=True)
class _Tap:
    """A tap waiting for the pedal to stay quietly up for TAP_QUIET_S."""

    up_at: float
    held_s: float


class PedalMonitor:
    """Turns pedal samples into events. Feed it every sample, in order."""

    def __init__(self, cfg: PedalConfig) -> None:
        self._cfg = cfg
        self._last: float | None = None  # time of the latest sample or reset
        self._tap_quiet_s = min(TAP_QUIET_S, cfg.up_before_s)
        most = max(cfg.max_glitches_per_minute, GLITCH_BURST)
        self._glitches: deque[float] = deque(maxlen=most + 1)  # when each disturbance began
        self._trusted: bool | None = None  # None until the first level after reset
        self._down_since: float | None = None  # for STUCK; survives LOST
        self._stuck_reported = False
        # Rule 9: the silences over debounce_s of the last SLOW_READINGS_S, as (from, to).
        self._silences: deque[tuple[float, float]] = deque()
        self._slow = False
        self._slow_said_at: float | None = None  # when SLOW was last said, while it lasts
        self._forget()

    @property
    def level(self) -> Level:
        """The debounced level."""
        return self._level

    @property
    def trusted(self) -> bool | None:
        """Whether the pedal is believed (rule 6): None until the first debounced level
        since the last ``reset``, then True if that level was UP and False if it was DOWN.
        While False no press is clean, so no TAP or HOLD can come, until the next ``reset``.
        Added after review (interlock D3), so that the station can say so."""
        return self._trusted

    @property
    def slow(self) -> bool:
        """Whether, at the last reading, the readings failed to cover the pedal (rule 9), as
        a level. Added for the verifiers' defect D2 of 2026-11-17."""
        return self._slow

    def reset(self, now: float) -> None:
        """Start again from nothing, as after the controller appears."""
        self._advance(now)
        self._forget()
        self._glitches.clear()
        self._trusted = None
        self._down_since = None
        self._stuck_reported = False
        self._silences.clear()
        self._slow = False
        self._slow_said_at = None

    def sample(self, level: Level, now: float) -> tuple[PedalEvent, ...]:
        """Take one reading. Returns the events it completes, in the order they happened."""
        cfg = self._cfg
        level = Level(level)
        previous = self._advance(now)
        events: list[PedalEvent] = []

        # 0. Readings that fail to cover the pedal (rule 9).
        if self._say_slow(previous, now):
            events.append(PedalEvent(PedalEventKind.SLOW, now))

        # 1. A reading we cannot believe, or a silence too long: forget everything.
        too_long = previous is not None and now - previous > cfg.max_sample_gap_s
        if level is Level.UNKNOWN or too_long:
            if self._level is not Level.UNKNOWN:
                events.append(PedalEvent(PedalEventKind.LOST, now))
            self._forget()
            if level is Level.UNKNOWN:
                return tuple(events)

        # 2. Seen whole: a silence over debounce_s could hide a press or a release.
        if previous is None or now - previous > cfg.debounce_s:
            self._unseen_at = now
            self._quiet_from = None
            self._tap = None
            if self._press is not None:
                self._press.seen_whole = self._press.may_hold = False
                if self._press.hold_reported:
                    self._press.quiet_after_hold = False  # rule 10
                elif self._press.broken_at is None:
                    self._press.broken_at = now  # rule 11

        # 3. The quiet before a press, and what an UP reading does to a press.
        if level is Level.UP:
            if self._quiet_from is None:
                self._quiet_from = now
            if now - self._quiet_from >= cfg.up_before_s:
                self._rested_at = now
            if self._press is not None:
                self._press.may_hold = False
        else:
            self._quiet_from = None
            self._tap = None

        # 4. Debounce by time.
        run = self._run
        if run is not None and level is not run.level:
            self._run = run = None
            events.extend(self._glitch(now))
            if self._press is not None and self._press.hold_reported:
                self._press.disturbed_at = now  # rule 10
                if self._press.first_disturbed_at is None:
                    self._press.first_disturbed_at = now
            elif self._press is not None and self._press.broken_at is None:
                self._press.broken_at = now  # rule 11
        if level is not self._level:
            if run is None:
                run = self._run = _Run(level, first=now)
            if now - run.first >= cfg.debounce_s:
                self._run = None
                events.extend(self._edge(run))

        # 5. What has lasted: a tap followed by quiet, a hold, a pedal stuck down.
        tap = self._tap
        if tap is not None and now - tap.up_at >= self._tap_quiet_s:
            self._tap = None
            events.append(PedalEvent(PedalEventKind.TAP, tap.up_at, clean=True, held_s=tap.held_s))
        press = self._press
        if press is not None and level is Level.DOWN:
            held = now - press.at
            opened = press.disturbed_at
            if opened is not None and now - opened >= cfg.debounce_s:
                press.reclosed = True  # rule 10: closed again for debounce_s after an opening
            if press.clean and press.may_hold and not press.hold_reported and held >= cfg.hold_s:
                press.hold_reported = True
                events.append(PedalEvent(PedalEventKind.HOLD, now, clean=True, held_s=held))
            broken = press.broken_at
            lost = press.clean and not press.hold_reported and not press.hold_lost_said
            if lost and broken is not None and now - broken > cfg.debounce_s:
                press.hold_lost_said = True  # rule 11
                events.append(PedalEvent(PedalEventKind.HOLD_LOST, now, clean=True, held_s=held))
        down_since = self._down_since
        still_down = self._level is Level.DOWN and level is Level.DOWN
        if still_down and down_since is not None and not self._stuck_reported:
            held = now - down_since
            if held >= cfg.stuck_s:
                self._stuck_reported = True
                clean = press is not None and press.clean
                events.append(PedalEvent(PedalEventKind.STUCK, now, clean=clean, held_s=held))
        return tuple(events)

    def _advance(self, now: float) -> float | None:
        """Check and store the time of this call. Returns the time of the one before."""
        if not math.isfinite(now):
            raise ValueError("pedal sample time must be a finite number")
        previous = self._last
        if previous is not None and now < previous:
            raise ValueError("pedal sample time went backwards")
        self._last = now
        return previous

    def _say_slow(self, previous: float | None, now: float) -> bool:
        """Rule 9: whether to say SLOW at this reading. The readings fail to cover the pedal
        when the last ``SLOW_READINGS_S`` held ``SLOW_SILENCES`` silences of more than
        ``debounce_s``, or such silences over half of it; the short gaps between them do not
        count for anything. Said when that begins, and again every ``SLOW_READINGS_S`` while it
        lasts. The time since a ``reset`` counts like the time since a reading."""
        if previous is not None and now - previous > self._cfg.debounce_s:
            self._silences.append((previous, now))
        start = now - SLOW_READINGS_S
        while self._silences and self._silences[0][1] <= start:
            self._silences.popleft()
        unread = sum(end - max(begin, start) for begin, end in self._silences)
        self._slow = len(self._silences) >= SLOW_SILENCES or unread > SLOW_READINGS_S / 2
        if not self._slow:
            self._slow_said_at = None
            return False
        said = self._slow_said_at
        if said is not None and now - said < SLOW_READINGS_S:
            return False
        self._slow_said_at = now
        return True

    def _forget(self) -> None:
        """Forget the level and every gesture under way, as after LOST."""
        self._level = Level.UNKNOWN
        self._run: _Run | None = None
        self._press: _Press | None = None
        self._tap: _Tap | None = None
        self._quiet_from: float | None = None  # the current quiet stretch began here
        self._rested_at: float | None = None  # latest reading after up_before_s of quiet
        self._unseen_at: float | None = None  # latest reading after a silence over debounce_s

    def _edge(self, run: _Run) -> list[PedalEvent]:
        """The debounced level changes to ``run.level``."""
        cfg = self._cfg
        self._level = run.level
        if self._trusted is None:
            self._trusted = run.level is Level.UP

        if run.level is Level.DOWN:
            rested_at, self._rested_at = self._rested_at, None
            rested = rested_at is not None and run.first - rested_at <= cfg.debounce_s
            clean = self._trusted is True and rested
            whole = self._unseen_at is None or self._unseen_at <= run.first
            self._press = _Press(at=run.first, clean=clean, seen_whole=whole, may_hold=whole)
            if not whole:
                self._press.broken_at = self._unseen_at  # rule 11
            if self._down_since is None:
                self._down_since = run.first
            return [PedalEvent(PedalEventKind.DOWN, run.first, clean=clean)]

        press, self._press = self._press, None
        self._down_since = None
        self._stuck_reported = False
        if press is None:  # the level was not known before: no press was seen
            return [PedalEvent(PedalEventKind.UP, run.first)]
        held = run.first - press.at
        is_tap = press.clean and press.seen_whole and cfg.tap_min_s <= held <= cfg.tap_max_s
        if is_tap and self._quiet_from == run.first:
            self._tap = _Tap(up_at=run.first, held_s=held)
        clean = press.clean
        if press.hold_reported:  # rule 10: the release of a completed hold
            first = press.first_disturbed_at
            bounced = first is None or run.first - first <= 2 * cfg.debounce_s
            clean = clean and press.quiet_after_hold and not press.reclosed and bounced
        return [PedalEvent(PedalEventKind.UP, run.first, clean=clean, held_s=held)]

    def _glitch(self, now: float) -> list[PedalEvent]:
        """A stretch too short to count. Too many of them is not a foot."""
        if self._glitches and now - self._glitches[-1] <= self._cfg.debounce_s:
            return []  # the same disturbance: a switch bouncing at one edge
        self._glitches.append(now)
        while now - self._glitches[0] > GLITCH_WINDOW_S:
            self._glitches.popleft()
        in_a_second = sum(1 for t in self._glitches if now - t <= 1.0)
        if len(self._glitches) > self._cfg.max_glitches_per_minute or in_a_second > GLITCH_BURST:
            return [PedalEvent(PedalEventKind.UNSTABLE, now)]
        return []
