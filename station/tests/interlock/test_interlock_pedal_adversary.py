"""Adversarial tests for the pedal monitor (``interlock/pedal.py``).

Written by a second agent to attack a monitor it did not write. Two directions:

(A) False gestures. A physical contact waveform (bounce, spikes, flicker, hum, a stuck
    pedal, a cable fault, garbage words) is sampled by an irregular loop and fed through
    ``level_of`` into the monitor. An oracle that reads the *waveform*, not the monitor's
    debounced view, decides whether a clean tap or a clean hold as the contract defines
    them really happened. The monitor must never report TAP or HOLD without one.

(B) Missed gestures. A real foot on a jittery loop: every tap from 120 ms and every hold
    must be recognised exactly once under the normal timing profile.

The oracle applies the contract's words to continuous time, with generous tolerances so
that it never blames the monitor for something sampling cannot see:

* an opening of the contact of at least ``debounce_s`` is a release (shorter is bounce);
* a press needs at least one closure of ``debounce_s / 2`` without a break that any
  sample saw (the contract says ``debounce_s``; half of it is the lenient reading, and
  an opening that fell between two samples is not held against the monitor);
* a press is clean when no closure of ``debounce_s`` or more touched the ``up_before_s``
  before it, and the station could see the pedal for all of that time (no reset, no
  unreadable word, no silence longer than ``max_sample_gap_s``).

The loop in the main property tests never leaves a gap between ``debounce_s`` and
``max_sample_gap_s``, so anything the contract counts can be seen. Slower loops have
their own test.
"""

from __future__ import annotations

import bisect
import math
import random
from collections import Counter
from dataclasses import dataclass, replace

import pytest
from hypothesis import HealthCheck, given, note, settings
from hypothesis import strategies as st

from laserstation.errors import ConfigError
from laserstation.interlock.machine import (
    Attached,
    EngraveFinished,
    EngraveRefused,
    EngraveStarted,
    Gate,
    GateConfig,
    JournalReady,
    Offer,
    Pedal,
    PreviewStatus,
    Report,
    RequestJournal,
    StartEngrave,
    StartPreview,
    StopLink,
    Tick,
)
from laserstation.interlock.pedal import (
    Level,
    PedalConfig,
    PedalEvent,
    PedalEventKind,
    PedalMonitor,
    level_of,
)

K = PedalEventKind
CFG = PedalConfig(bit=15, pressed_level=0, idle_word=0xFFFA)
PRESSED_WORD = CFG.idle_word & ~(1 << CFG.bit)
EPS = 0.001

HYPOTHESIS = settings(
    max_examples=1000,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


# --------------------------------------------------------------- the physical contact


class Wave:
    """The physical pedal contact over time, plus spells where the input word is disturbed."""

    def __init__(
        self,
        closed: list[tuple[float, float]],
        disturb: list[tuple[float, float, int]],
        end: float,
    ) -> None:
        self.closed = closed  # the contact is closed (pedal pressed) on [s, e)
        self.starts = [s for s, _ in closed]
        self.disturb = disturb  # (start, end, xor mask) on the input word
        self.end = end

    def is_closed(self, t: float) -> bool:
        i = bisect.bisect_right(self.starts, t) - 1
        return i >= 0 and t < self.closed[i][1]

    def word(self, t: float, *, inverted: bool = False) -> int:
        pressed = self.is_closed(t) != inverted
        word = PRESSED_WORD if pressed else CFG.idle_word
        for s, e, mask in self.disturb:
            if s <= t < e:
                word ^= mask
        return word


class Contact:
    """Draws a contact waveform from left to right."""

    def __init__(self, *, closed_at_start: bool = False) -> None:
        self.t = 0.0
        self.state = closed_at_start
        self.closed_at_start = closed_at_start
        self.edges: list[float] = []
        self.disturb: list[tuple[float, float, int]] = []

    def to(self, closed: bool) -> None:
        if closed != self.state:
            self.edges.append(self.t)
            self.state = closed

    def stay(self, closed: bool, seconds: float) -> None:
        self.to(closed)
        self.t += max(seconds, 0.0)

    def chatter(self, pieces: list[float], final: bool) -> None:
        """Contact bounce: alternate, starting with ``final``, and settle on ``final``."""
        for i, p in enumerate(pieces):
            self.stay(final if i % 2 == 0 else not final, p)
        self.to(final)

    def press(self, seconds: float, bounce_in: list[float], bounce_out: list[float]) -> None:
        start = self.t
        self.chatter(bounce_in, True)
        self.stay(True, seconds - (self.t - start))
        self.chatter(bounce_out, False)

    def garble(self, seconds: float, mask: int) -> None:
        mask &= 0xFFFF & ~(1 << CFG.bit)  # a disturbed pedal bit is a press; see spikes
        if mask:
            self.disturb.append((self.t, self.t + seconds, mask))
        self.t += seconds

    def wave(self) -> Wave:
        closed: list[tuple[float, float]] = []
        state = self.closed_at_start
        start = -10.0  # closed since long before the station started looking
        for e in self.edges:
            if state:
                closed.append((start, e))
            else:
                start = e
            state = not state
        if state:
            closed.append((start, math.inf))
        merged: list[tuple[float, float]] = []
        for s, e in closed:
            if e <= s:
                continue
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(e, merged[-1][1]))
            else:
                merged.append((s, e))
        return Wave(merged, list(self.disturb), self.t)


# ------------------------------------------------------------------ the polling loop


@dataclass(frozen=True)
class Loop:
    shortest: float
    longest: float
    seed: int
    silences: tuple[tuple[float, float], ...] = ()  # (at, seconds): the loop stalls
    repeats: tuple[float, ...] = ()  # a sample whose timestamp repeats
    resets: tuple[float, ...] = ()

    def ops(self, end: float) -> list[tuple[str, float]]:
        rng = random.Random(self.seed)
        times: list[float] = []
        t = 0.0
        while t <= end:
            times.append(t)
            if self.shortest == self.longest:  # a steady loop: no rounding drift
                t = round(len(times) * self.shortest, 9)
            else:
                t += rng.uniform(self.shortest, self.longest)
        for at, seconds in self.silences:
            times = [x for x in times if not at < x < at + seconds]
        for at in self.repeats:
            i = bisect.bisect_left(times, at)
            if i < len(times):
                times.insert(i, times[i])
        ops = [("reset", 0.0)] + [("sample", x) for x in times]
        for at in sorted(self.resets):
            i = bisect.bisect_left([o[1] for o in ops], at)
            ops.insert(i, ("reset", at))
        return ops


@dataclass(frozen=True)
class Trace:
    events: tuple[PedalEvent, ...]
    blind: tuple[float, ...]  # resets, unreadable words, the first sample after a silence
    readings: tuple[tuple[float, Level], ...]


def observe(wave: Wave, loop: Loop, *, cfg: PedalConfig = CFG, inverted: bool = False) -> Trace:
    mon = PedalMonitor(cfg)
    events: list[PedalEvent] = []
    blind: list[float] = []
    readings: list[tuple[float, Level]] = []
    previous: float | None = None
    for kind, t in loop.ops(wave.end):
        if kind == "reset":
            mon.reset(t)
            blind.append(t)
        else:
            level = level_of(wave.word(t, inverted=inverted), cfg)
            if previous is None or t - previous > cfg.max_sample_gap_s or level is Level.UNKNOWN:
                blind.append(t)
            readings.append((t, level))
            events.extend(mon.sample(level, t))
        previous = t
    return Trace(tuple(events), tuple(blind), tuple(readings))


# --------------------------------------------------------------------------- oracle


class Physics:
    """What really happened at the pedal, by the contract's rules applied to the waveform."""

    def __init__(self, wave: Wave, trace: Trace, cfg: PedalConfig = CFG) -> None:
        self.c = wave.closed
        self.starts = wave.starts
        self.wave = wave
        self.blind = sorted(trace.blind)
        self.samples = sorted(t for t, _ in trace.readings)
        self.cfg = cfg
        self.release = cfg.debounce_s + EPS  # an opening this long ends a press
        self.counts = cfg.debounce_s + EPS  # a closure this long breaks the rest before a press
        self.real = cfg.debounce_s / 2  # some closure this long, or it was never a press

    def group(self, i: int) -> tuple[int, int]:
        """The physical press around closure ``i``: closures joined by openings shorter
        than a release."""
        j = i
        while j > 0 and self.c[j][0] - self.c[j - 1][1] < self.release:
            j -= 1
        k = i
        while k + 1 < len(self.c) and self.c[k + 1][0] - self.c[k][1] < self.release:
            k += 1
        return j, k

    def rested(self, m: int, until: float) -> bool:
        """The pedal was up, and seen, for up_before_s before closure ``m`` began."""
        a = self.c[m][0]
        lo = a - self.cfg.up_before_s
        for s, e in self.c[:m]:
            if e > lo and e - s >= self.counts:
                return False
        i = bisect.bisect_right(self.blind, lo + 1e-9)
        return not (i < len(self.blind) and self.blind[i] <= until)

    def seen_open(self, x: int) -> bool:
        """Some sample fell in the opening after closure ``x``."""
        i = bisect.bisect_left(self.samples, self.c[x][1])
        return i < len(self.samples) and self.samples[i] < self.c[x + 1][0]

    def is_real(self, m: int, n: int, until: float) -> bool:
        """Closures ``m..n`` hold, up to ``until``, a stretch of ``real`` seconds with no
        opening that a sample saw."""
        start = self.c[m][0]
        for x in range(m, n + 1):
            if min(self.c[x][1], until) - start >= self.real:
                return True
            if x < n and self.seen_open(x):
                start = self.c[x + 1][0]
        return False

    def hold_was_made(self, t: float) -> bool:
        i = bisect.bisect_right(self.starts, t) - 1
        if i < 0 or not t < self.c[i][1]:
            return False  # the contact was open when the hold was reported
        j, _ = self.group(i)
        for m in range(j, i + 1):
            if t - self.c[m][0] < self.cfg.hold_s - 1e-9:
                break
            if self.is_real(m, i, t) and self.rested(m, t):
                return True
        return False

    def tap_was_made(self, t: float) -> bool:
        i = bisect.bisect_right(self.starts, t) - 1
        if i < 0:
            return False
        j, k = self.group(i)
        # The press ends with its last real closure; shorter ones after it are noise. A
        # TAP reported before the end of a press that is itself tap-length is only early;
        # one reported in the middle of a longer press fails the length check below.
        n = k
        while n > j and self.c[n][1] - self.c[n][0] < self.real:
            n -= 1
        b = self.c[n][1]
        for m in range(j, n + 1):
            length = b - self.c[m][0]
            fits = self.cfg.tap_min_s - self.cfg.debounce_s <= length
            fits = fits and length <= self.cfg.tap_max_s + 2 * self.cfg.debounce_s
            if fits and self.is_real(m, n, b) and self.rested(m, t):
                return True
        return False

    def press_of(self, ev: PedalEvent) -> float | None:
        """The start of the physical press an event belongs to. Only closures of ``real``
        length count, so that hum between two presses does not join them into one."""
        start = None
        end = -math.inf
        for s, e in self.c:
            if s > ev.at:
                break
            if e - s < self.real:
                continue
            if s - end >= self.release:
                start = s
            end = e
        return start


def false_gestures(wave: Wave, trace: Trace, kind: PedalEventKind) -> list[PedalEvent]:
    physics = Physics(wave, trace)
    made = physics.hold_was_made if kind is K.HOLD else physics.tap_was_made
    return [ev for ev in trace.events if ev.kind is kind and not made(ev.at)]


# ------------------------------------------------------------------------ strategies

BOUNCE = st.lists(st.floats(0.0002, 0.004), max_size=10).map(
    lambda ps: [p for i, p in enumerate(ps) if sum(ps[: i + 1]) <= 0.02]
)
REST = st.one_of(st.just(0.0), st.floats(0.0, 0.5), st.floats(0.5, 1.5))
PRESS_LENGTH = st.one_of(
    st.floats(0.001, 0.1), st.floats(0.05, 0.8), st.floats(1.9, 3.0), st.floats(0.001, 3.5)
)
THINGS = st.one_of(
    st.tuples(st.just("press"), PRESS_LENGTH, BOUNCE, BOUNCE),
    st.tuples(st.just("press"), PRESS_LENGTH, BOUNCE, BOUNCE),
    st.tuples(st.just("spike"), st.floats(0.0001, 0.06)),
    st.tuples(st.just("spike"), st.floats(0.0001, 0.06)),
    st.tuples(st.just("flicker"), st.lists(st.floats(0.0002, 0.03), min_size=1, max_size=40)),
    st.tuples(
        st.just("hum"), st.sampled_from([50.0, 60.0]), st.floats(0.05, 0.9), st.floats(0.05, 2.5)
    ),
    st.tuples(st.just("garble"), st.floats(0.005, 0.4), st.integers(1, 0xFFFF)),
    st.tuples(st.just("rest"), st.floats(0.0, 2.5)),
    st.tuples(st.just("stuck"), st.floats(10.0, 10.5)),
    # a hold whose cable drops out (reads released) for a moment in the middle
    st.tuples(
        st.just("dropout"), st.floats(0.05, 2.0), st.floats(0.041, 0.4), st.floats(0.05, 2.5)
    ),
)
SEGMENTS = st.tuples(REST, THINGS).map(lambda pair: ("after", pair[0], pair[1]))


def draw_segment(c: Contact, seg: tuple) -> None:
    what = seg[0]
    if what == "after":
        c.stay(False, seg[1])
        draw_segment(c, seg[2])
    elif what == "rest":
        c.stay(False, seg[1])
    elif what == "press":
        c.press(seg[1], seg[2], seg[3])
    elif what == "spike":
        c.stay(True, seg[1])
        c.to(False)
    elif what == "flicker":
        for i, p in enumerate(seg[1]):
            c.stay(i % 2 == 0, p)
        c.to(False)
    elif what == "hum":
        _, hz, duty, seconds = seg
        period = 1.0 / hz
        for _ in range(int(seconds / period)):
            c.stay(True, duty * period)
            c.stay(False, (1.0 - duty) * period)
    elif what == "garble":
        c.garble(seg[1], seg[2])
    elif what == "dropout":
        c.stay(True, seg[1])
        c.stay(False, seg[2])
        c.stay(True, seg[3])
        c.to(False)
    elif what == "stuck":
        c.stay(True, seg[1])
        c.to(False)


@st.composite
def waves(draw) -> Wave:
    down_at_start = draw(st.booleans())
    c = Contact(closed_at_start=down_at_start)
    if down_at_start:
        c.stay(True, draw(st.floats(0.0, 3.0)))
        c.chatter(draw(BOUNCE), False)
    for seg in draw(st.lists(SEGMENTS, min_size=1, max_size=6)):
        draw_segment(c, seg)
    c.stay(False, 0.6)
    return c.wave()


@st.composite
def loops(draw, slowest: float) -> Loop:
    """A polling loop whose period never exceeds ``slowest``, except in stalls that the
    monitor must notice (longer than max_sample_gap_s)."""
    kind = draw(st.sampled_from(["any", "slow", "ten_ms", "normal"]))
    if kind == "ten_ms":  # "about every 10 ms"
        shortest, longest = 0.008, 0.012
    elif kind == "normal":
        shortest, longest = 0.008, min(0.035, slowest)
    else:
        low = 0.0 if kind == "any" else slowest * 0.6
        shortest = draw(st.floats(low, slowest))
        longest = draw(st.floats(max(shortest, 0.003), max(slowest, 0.003)))
        longest = max(longest, shortest, 0.003)
    return Loop(
        shortest=shortest,
        longest=longest,
        seed=draw(st.integers(0, 2**32 - 1)),
        silences=tuple(
            draw(st.lists(st.tuples(st.floats(0.0, 12.0), st.floats(0.105, 0.6)), max_size=3))
        ),
        repeats=tuple(draw(st.lists(st.floats(0.0, 12.0), max_size=3))),
        resets=tuple(draw(st.lists(st.floats(0.01, 12.0), max_size=2))),
    )


# ===================================================== (A) false gestures: properties


@HYPOTHESIS
@given(wave=waves(), loop=loops(CFG.debounce_s))
def test_no_tap_without_a_physical_clean_tap(wave: Wave, loop: Loop) -> None:
    trace = observe(wave, loop)
    bad = false_gestures(wave, trace, K.TAP)
    note(f"closed={wave.closed[:12]} disturb={wave.disturb[:4]} bad={bad[:3]}")
    assert bad == []


@HYPOTHESIS
@given(wave=waves(), loop=loops(CFG.debounce_s))
def test_no_hold_without_a_physical_clean_hold(wave: Wave, loop: Loop) -> None:
    trace = observe(wave, loop)
    bad = false_gestures(wave, trace, K.HOLD)
    note(f"closed={wave.closed[:12]} disturb={wave.disturb[:4]} bad={bad[:3]}")
    assert bad == []


@settings(HYPOTHESIS, max_examples=3000)
@given(wave=waves(), loop=loops(CFG.max_sample_gap_s))
def test_no_hold_across_a_release_on_a_loop_slower_than_the_debounce(
    wave: Wave, loop: Loop
) -> None:
    """The contract allows samples up to max_sample_gap_s apart; a release longer than
    the debounce must still never be bridged into a HOLD."""
    trace = observe(wave, loop)
    bad = false_gestures(wave, trace, K.HOLD)
    note(f"closed={wave.closed[:12]} bad={bad[:3]}")
    assert bad == []


@HYPOTHESIS
@given(wave=waves(), loop=loops(CFG.debounce_s))
def test_at_most_one_tap_and_one_hold_per_physical_press(wave: Wave, loop: Loop) -> None:
    trace = observe(wave, loop)
    physics = Physics(wave, trace)
    made = {K.TAP: physics.tap_was_made, K.HOLD: physics.hold_was_made}
    # Gestures with no physical press at all are the other tests' business.
    seen = Counter(
        (ev.kind, physics.press_of(ev))
        for ev in trace.events
        if ev.kind in made and made[ev.kind](ev.at)
    )
    events = [(e.kind.value, round(e.at, 4)) for e in trace.events]
    note(f"closed={wave.closed[:12]} events={events}")
    assert all(n == 1 for key, n in seen.items() if key[1] is not None), seen


@HYPOTHESIS
@given(wave=waves(), loop=loops(CFG.max_sample_gap_s))
def test_every_tap_and_hold_belongs_to_a_clean_down_seen_after_a_full_rest(
    wave: Wave, loop: Loop
) -> None:
    """Sample-level bookkeeping: a TAP comes right after its UP, both a TAP and a HOLD
    belong to a clean DOWN with no UP, LOST or reset since, and that DOWN came at least
    up_before_s after the last reset, LOST or unreadable word."""
    trace = observe(wave, loop)
    current: PedalEvent | None = None  # the DOWN of the press in progress
    ended: PedalEvent | None = None  # the DOWN of the press the latest UP ended
    previous: PedalEvent | None = None
    for ev in trace.events:
        press = None
        if ev.kind is K.DOWN:
            current, ended = ev, None
        elif ev.kind is K.UP:
            current, ended = None, current
        elif ev.kind is K.LOST:
            current = ended = None
        elif ev.kind is K.TAP:
            assert previous is not None
            assert previous.kind is K.UP
            assert previous.at == ev.at
            press = ended
        elif ev.kind is K.HOLD:
            press = current
            assert press is not None
            assert ev.at - press.at >= CFG.hold_s
        if ev.kind in (K.TAP, K.HOLD):
            assert press is not None, ev
            assert press.clean, (ev, press)
            lo = press.at - CFG.up_before_s
            blinds = [b for b in trace.blind if lo < b <= ev.at]
            assert blinds == [], (ev, press, blinds)
        previous = ev


@HYPOTHESIS
@given(wave=waves(), loop=loops(CFG.debounce_s))
def test_a_constant_level_never_yields_tap_or_hold(wave: Wave, loop: Loop) -> None:
    for level in (Level.UP, Level.DOWN):
        mon = PedalMonitor(CFG)
        out: list[PedalEvent] = []
        for kind, t in loop.ops(wave.end):
            if kind == "reset":
                mon.reset(t)
            else:
                out.extend(mon.sample(level, t))
        assert not [e for e in out if e.kind in (K.TAP, K.HOLD)]


@HYPOTHESIS
@given(
    wave=waves(),
    loop=loops(CFG.max_sample_gap_s),
    where=st.floats(0.0, 1.0),
    back=st.floats(1e-6, 5.0),
    use_reset=st.booleans(),
)
def test_time_going_backwards_raises_and_changes_nothing(
    wave: Wave, loop: Loop, where: float, back: float, use_reset: bool
) -> None:
    ops = loop.ops(wave.end)
    cut = int(where * (len(ops) - 1)) + 1
    honest, attacked = PedalMonitor(CFG), PedalMonitor(CFG)
    out_h: list[PedalEvent] = []
    out_a: list[PedalEvent] = []
    for i, (kind, t) in enumerate(ops):
        if i == cut:
            earlier = ops[i - 1][1] - back
            with pytest.raises(ValueError, match="backwards"):
                attacked.reset(earlier) if use_reset else attacked.sample(Level.DOWN, earlier)
        for mon, out in ((honest, out_h), (attacked, out_a)):
            if kind == "reset":
                mon.reset(t)
            else:
                out.extend(mon.sample(level_of(wave.word(t), CFG), t))
    assert out_h == out_a


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_a_time_that_is_not_a_number_raises(bad: float) -> None:
    mon = PedalMonitor(CFG)
    mon.sample(Level.UP, 1.0)
    with pytest.raises(ValueError, match="finite"):
        mon.sample(Level.DOWN, bad)
    with pytest.raises(ValueError, match="finite"):
        mon.reset(bad)
    assert mon.sample(Level.UP, 1.01) == ()


# ============================================ (A) false gestures: smallest reproductions


def grid(period: float) -> Loop:
    """A loop that samples exactly every ``period`` seconds."""
    return Loop(shortest=period, longest=period, seed=0)


def kinds(trace: Trace) -> list[PedalEventKind]:
    return [e.kind for e in trace.events]


def test_a_one_millisecond_spike_on_a_35_ms_loop_is_not_a_tap() -> None:
    """A 1 ms closure (static, a brief short) that happens to land on one sample of a loop
    running at 35 ms: the samples before and after are 70 ms apart, and the monitor counts
    that whole span as a press. The contract counts only what the samples saw."""
    c = Contact()
    c.stay(False, 1.0495)
    c.stay(True, 0.001)  # the sample at 1.050 sees it, no other does
    c.stay(False, 1.0)
    wave = c.wave()
    trace = observe(wave, grid(0.035))
    assert K.TAP not in kinds(trace), trace.events
    assert K.DOWN not in kinds(trace), "one sample is not debounce_s of a steady level"


def test_one_open_sample_inside_a_hold_does_not_split_it_into_a_tap() -> None:
    """A 2 ms chatter in the middle of a 2.5 s hold, seen by one sample of a 35 ms loop,
    is counted as a release: the hold becomes a TAP and the HOLD is lost.

    Corrected by the fixer: this test also asked for the HOLD to come. That contradicts
    the fix for PED-2 (critical): hum on a floating input that reads mostly pressed shows
    exactly this, one open reading inside a press, and through the real gate it fired the
    laser with no foot on the pedal. Any UP reading inside a press now means no HOLD.
    What PED-5 is about still holds: the press is not split, so there is no TAP and one
    DOWN and one UP (the press can still stop the laser)."""
    c = Contact()
    c.stay(False, 1.0)
    c.stay(True, 0.4695)  # pressed from 1.0
    c.stay(False, 0.002)  # 1.4695 .. 1.4715: only the sample at 1.4700 sees it
    c.stay(True, 2.03)
    c.stay(False, 1.0)
    wave = c.wave()
    trace = observe(wave, grid(0.035))
    assert K.TAP not in kinds(trace), trace.events
    assert kinds(trace).count(K.HOLD) == 0, trace.events
    # One press, not two. HOLD_LOST added for the verifiers' start attack D6 of 2026-11-17:
    # the monitor says the press can no longer hold, so the gate ends the hold at once.
    assert kinds(trace)[1:] == [K.DOWN, K.HOLD_LOST, K.UP], trace.events


def test_a_release_the_loop_did_not_see_is_not_bridged_into_a_hold() -> None:
    """The loop samples every 90 ms, inside max_sample_gap_s. The foot lifts for 80 ms
    (twice the debounce) between two samples and presses again; the HOLD comes 2 s after
    the first press although the second press has lasted only about 1 s."""
    c = Contact()
    c.stay(False, 0.6)
    c.stay(True, 1.025)  # 0.600 .. 1.625
    c.stay(False, 0.080)  # 1.625 .. 1.705: between the samples at 1.62 and 1.71
    c.stay(True, 1.1)  # 1.705 .. 2.805
    c.stay(False, 0.5)
    wave = c.wave()
    trace = observe(wave, grid(0.09))
    holds = [e for e in trace.events if e.kind is K.HOLD]
    assert holds == [], f"HOLD at {holds[0].at:.3f}, the press it ended began at 1.705"


def floating_hum(c: Contact, closed_s: float, open_s: float, seconds: float) -> None:
    """A loose cable: the input floats with 50 Hz hum."""
    for _ in range(round(seconds / (closed_s + open_s))):
        c.stay(True, closed_s)
        c.stay(False, open_s)


@pytest.mark.parametrize(("closed_s", "open_s", "seed"), [(0.018, 0.002, 0), (0.019, 0.001, 6)])
def test_hum_on_a_floating_input_that_reads_mostly_pressed_is_not_a_hold(
    closed_s: float, open_s: float, seed: int
) -> None:
    """After a clean rest the input floats with 50 Hz hum: closed 18 (or 19) ms, open 2
    (or 1) ms, every cycle. No closure lasts the debounce time, so by the contract this is
    never a press. On a loop running at about 10 ms every opening the loop sees is a lone
    sample, dismissed as a glitch, and the monitor reports a clean HOLD. The gate is saved
    only if UNSTABLE (the 11th glitch) happens to come first; with 1 ms openings it often
    does not (seed 6: no UNSTABLE at all)."""
    c = Contact()
    c.stay(False, 1.0)
    floating_hum(c, closed_s, open_s, 3.0)
    c.stay(False, 0.5)
    wave = c.wave()
    trace = observe(wave, Loop(shortest=0.008, longest=0.012, seed=seed))
    holds = [e for e in trace.events if e.kind is K.HOLD]
    unstable = [e for e in trace.events if e.kind is K.UNSTABLE]
    assert holds == [], (
        f"HOLD at {holds[0].at:.3f}; first UNSTABLE "
        f"{f'{unstable[0].at:.3f}' if unstable else 'never'}"
    )


def test_a_pedal_rewired_normally_closed_never_holds_with_no_foot_on_it() -> None:
    """Commissioning recorded the resting word correctly, so PedalConfig accepts the
    configuration. Later the pedal is wired to its normally closed contact (or swapped
    for one that is). At rest it now reads pressed. The operator presses and holds for
    2.5 s (this reads as released), lets go, and walks away: 2 s later a clean HOLD is
    reported with nobody touching the pedal."""
    c = Contact()
    c.stay(False, 1.0)  # no foot
    c.press(2.5, [0.001, 0.001, 0.002], [0.002, 0.001])  # the operator holds
    c.stay(False, 3.0)  # the foot is off the pedal
    wave = c.wave()
    trace = observe(wave, grid(0.01), inverted=True)
    assert [e for e in trace.events if e.kind in (K.TAP, K.HOLD)] == [], trace.events


# ----------------------------------------------------- the same signals through the gate


def through_the_gate(wave: Wave, loop: Loop) -> list:
    """Run monitor and gate together as the laser thread would. A job is armed at
    power-on (1 s); the link reports the preview every tick while it runs and the
    supervisor records the job whenever asked. Returns every action."""
    return [action for _, action in timed_through_the_gate(wave, loop)]


def timed_through_the_gate(wave: Wave, loop: Loop) -> list[tuple[float, object]]:
    """As ``through_the_gate``, with the time of each action. (Split out after review,
    interlock D2, so that the accepted-risk test below can show when each thing happened.)"""
    mon = PedalMonitor(CFG)
    gate = Gate(GateConfig(), hold_s=CFG.hold_s)
    actions: list[tuple[float, object]] = [(0.0, a) for a in gate.handle(Attached(0.0, fresh=True))]
    mon.reset(0.0)
    previewing = offered = False
    for kind, t in loop.ops(wave.end):
        if kind != "sample" or t == 0.0:
            continue
        if t >= 1.0 and not offered:
            offered = True
            actions += [(t, a) for a in gate.handle(Offer(t, "a" * 64, "power_on"))]
        step = list(gate.handle(Tick(t)))
        if previewing:
            step += gate.handle(PreviewStatus(t, loops=3))
        for ev in mon.sample(level_of(wave.word(t), CFG), t):
            step += gate.handle(Pedal(ev))
        for a in list(step):
            if isinstance(a, RequestJournal):
                step += gate.handle(JournalReady(t, a.job_digest))
        for a in step:
            if isinstance(a, StartPreview):
                previewing = True
            if isinstance(a, StopLink):
                previewing = False
        actions += [(t, a) for a in step]
    return actions


def test_a_one_millisecond_short_then_a_lasting_one_cannot_fire_the_laser() -> None:
    """Nobody touches the pedal. At 70 s a damaged cable shorts for 1 ms, which lands on
    one sample of a 35 ms loop: it must not become the TAP that starts the preview, so the
    lasting short at 73 s, a clean press held 2 s, finds no preview to hold.

    Renamed after review (interlock D2, the designer's ruling 3). It was called "an
    intermittent short cannot fire the laser with nobody at the machine", but it tries only
    a 1 ms short, shorter than any tap. A clean contact of 60 ms or more followed by a
    lasting one fired until the owner's decision of 2026-11-16 (fire on the release); the
    tests below show that it no longer does, and the residual that remains."""
    c = Contact()
    c.stay(False, 69.9995)
    c.stay(True, 0.001)  # the brief short
    c.stay(False, 3.0)
    c.stay(True, 3.0)  # closes for good
    actions = through_the_gate(c.wave(), grid(0.035))
    fired = [a for a in actions if isinstance(a, StartEngrave)]
    assert fired == [], f"StartEngrave at {fired[0].permit.issued_at:.3f} with nobody there"


def brief_then_lasting(
    brief_at: float, brief_s: float, lasting_at: float, end: float | None = None
) -> Wave:
    """Nobody at the pedal: a clean brief contact (with ordinary bounce), then, later, a
    contact that closes for good (a damaged cable, a pedal rewired normally closed with a
    foot resting on it at arming)."""
    c = Contact()
    c.stay(False, brief_at)
    c.press(brief_s, [0.002, 0.001, 0.003], [0.002, 0.002])
    c.stay(False, lasting_at - c.t)
    c.chatter([0.003, 0.001, 0.002], True)
    c.stay(True, (end if end is not None else lasting_at + 4.0) - c.t)
    return c.wave()


def fired_at(actions: list[tuple[float, object]]) -> list[float]:
    return [a.permit.issued_at for _, a in actions if isinstance(a, StartEngrave)]


def test_a_brief_contact_then_a_lasting_one_never_fires_at_any_length_up_to_ten_minutes() -> None:
    """The opposite of the accepted risk this test used to pin (interlock D2, the designer's
    ruling 3), made so by the owner's decision of 2026-11-16: the laser fires on the release
    after a completed hold, not on the hold.

    It pinned that a clean brief contact (a TAP, the red dot comes on) followed by a contact
    that closes for good (a clean HOLD) fired the laser with nobody at the pedal: a damaged
    cable, or a pedal rewired to its normally closed contact with a foot resting on it. A
    lasting short never releases, so now nothing fires, however long it lasts. Shown for
    contacts that stay closed until ten minutes after they closed, and for contacts that
    open again only after the release window has ended, at lengths from 5 s to 10 minutes;
    on a steady 10 ms loop and on a jittery one, for brief contacts of 60 ms and 600 ms."""
    window = GateConfig().release_window_s
    steady, jittery = grid(0.01), Loop(shortest=0.008, longest=0.012, seed=7)
    for brief_s in (0.06, 0.6):
        for lasting_after in (2.5, 40.0):  # after the brief contact ended
            closes = 70.0 + brief_s + lasting_after
            # Closed for good: watched until ten minutes after it closed.
            never_opens = brief_then_lasting(70.0, brief_s, closes, end=closes + 600.0)
            for loop in (steady, jittery):
                actions = timed_through_the_gate(never_opens, loop)
                assert fired_at(actions) == [], (brief_s, lasting_after, loop)
                # The hold did complete, and was told to lift the foot: it was a real hold.
                completed = [a for _, a in actions if getattr(a, "kind", "") == "hold_completed"]
                assert completed, (brief_s, lasting_after)
    # Contacts that open again, but only after the window: 5 s (the hold, plus the whole
    # window) up to ten minutes.
    for length in (CFG.hold_s + window, 5.5, 8.0, 10.0, 12.0, 60.0, 300.0, 600.0):
        wave = brief_opening_after(70.0, 0.1, 72.5, length)
        for loop in (steady, jittery):
            assert fired_at(timed_through_the_gate(wave, loop)) == [], (length, loop)


def brief_opening_after(brief_at: float, brief_s: float, closes: float, length: float) -> Wave:
    """As ``brief_then_lasting``, but the second contact opens again ``length`` seconds after
    it closed (with ordinary bounce), and stays open for ten seconds."""
    c = Contact()
    c.stay(False, brief_at)
    c.press(brief_s, [0.002, 0.001, 0.003], [0.002, 0.002])
    c.stay(False, closes - c.t)
    c.press(length, [0.003, 0.001, 0.002], [0.002, 0.003, 0.001])
    c.stay(False, 10.0)
    return c.wave()


def test_residual_risk_a_brief_contact_then_one_of_2_to_5_s_fires_and_what_bounds_it() -> None:
    """RESIDUAL RISK, documented for the owner's decision of 2026-11-16. This test pins what
    the station does; it is not a property the station promises.

    Firing on the release closes the lasting short, but not a part that makes three clean
    movements by itself: a brief contact (a TAP), then a contact of at least hold_s (2 s),
    then an opening inside the release window, which is exactly the gesture. What bounds it,
    each shown below:

    1. The timing: the second contact must last at least hold_s and open again less than
       release_window_s (3 s) after the hold completed, so 2 to about 5 s; shorter is
       "released early", longer is "held too long". Each contact must also follow a clean
       rest of up_before_s (0.5 s), read DOWN at every reading for the whole hold, and the
       opening must stay open for debounce_s; the start then reads the pedal itself and
       refuses unless it is released, and any contact after that stops the laser.
    2. The armed window and the red dot: only a job that was waiting when the laser was
       switched on is armed, and it expires after arm_timeout_s (600 s) without pedal
       activity; the second contact must begin at least min_preview_s (2 s) after the red
       dot came on and before preview_timeout_s (60 s) without pedal activity.
    3. The warm-up: nothing fires within warmup_s (60 s) of switching the laser on.
    4. The warning: the lamps warn through the hold and through the release window, from
       debounce_s after the contact closes until the laser fires.
    """
    loop = grid(0.01)
    window = GateConfig().release_window_s

    # It fires: a 100 ms contact at 70 s, then a contact of 2.5 s beginning 2.5 s later.
    actions = timed_through_the_gate(brief_opening_after(70.0, 0.1, 72.5, 2.5), loop)
    fired = fired_at(actions)
    assert len(fired) == 1
    # It fires at the opening (the permit's age counts from it), not at the hold.
    assert fired[0] == pytest.approx(72.5 + 2.5, abs=0.011)
    # 4. The warning: from the hold's start (debounce_s after the contact closed) through
    # the completed hold to the opening.
    (hold_began,) = [t for t, a in actions if isinstance(a, RequestJournal)]
    assert fired[0] - hold_began >= CFG.hold_s - CFG.debounce_s

    # 1. The timing: shorter than hold_s, or open only once the window has passed: nothing.
    for length in (1.9, CFG.hold_s + window):
        wave = brief_opening_after(70.0, 0.1, 72.5, length)
        assert fired_at(timed_through_the_gate(wave, loop)) == [], length
    # ... and inside, it fires.
    for length in (2.05, 3.0, 4.0, CFG.hold_s + window - 0.1):
        wave = brief_opening_after(70.0, 0.1, 72.5, length)
        assert len(fired_at(timed_through_the_gate(wave, loop))) == 1, length

    # A contact shorter than a tap is not one: nothing fires.
    wave = brief_opening_after(70.0, 0.03, 72.5, 2.5)
    assert fired_at(timed_through_the_gate(wave, loop)) == []

    # 2. The red dot: the second contact must not come too soon after it came on, nor
    # after it timed out.
    soon = brief_opening_after(70.0, 0.1, 71.5, 2.5)
    assert fired_at(timed_through_the_gate(soon, loop)) == []
    late = brief_opening_after(70.0, 0.1, 70.0 + 61.0, 2.5)
    assert fired_at(timed_through_the_gate(late, loop)) == []
    expired = brief_opening_after(602.0, 0.1, 604.5, 2.5)
    assert fired_at(timed_through_the_gate(expired, grid(0.02))) == []

    # 3. The warm-up: the same thing within warmup_s of switching on never fires.
    early = brief_opening_after(30.0, 0.1, 32.5, 2.5)
    assert fired_at(timed_through_the_gate(early, loop)) == []


def test_hum_on_a_loose_cable_cannot_fire_the_laser_after_a_tap() -> None:
    """The operator taps at 70 s to see the outline and never presses again. At 73 s the
    pedal cable comes loose and the input floats with 50 Hz hum (19 ms closed, 1 ms
    open) on a 10 ms loop."""
    c = Contact()
    c.stay(False, 70.0)
    c.press(0.2, [0.002, 0.001, 0.002], [0.003])
    c.stay(False, 73.0 - c.t)
    floating_hum(c, 0.019, 0.001, 3.0)
    c.stay(False, 0.5)
    actions = through_the_gate(c.wave(), Loop(shortest=0.008, longest=0.012, seed=6))
    fired = [a for a in actions if isinstance(a, StartEngrave)]
    assert fired == [], f"StartEngrave at {fired[0].permit.issued_at:.3f} with no hold"


# ==================================================================== level_of


@pytest.mark.parametrize(
    ("bit", "pressed_level", "idle_word"),
    [(15, 0, 0xFFFA), (14, 0, 0xFFFA), (15, 1, 0x7FFA), (14, 1, 0xBFFA), (15, 0, 0x8000)],
)
def test_level_of_with_every_single_bit_disturbance(
    bit: int, pressed_level: int, idle_word: int
) -> None:
    cfg = PedalConfig(bit=bit, pressed_level=pressed_level, idle_word=idle_word)
    pressed = idle_word ^ (1 << bit)
    assert level_of(idle_word, cfg) is Level.UP
    assert level_of(pressed, cfg) is Level.DOWN
    for i in range(16):
        flip = 1 << i
        for base, own in ((idle_word, Level.UP), (pressed, Level.DOWN)):
            word = base ^ flip
            if word == 0xFFFF:
                expected = Level.UNKNOWN
            elif i == bit:
                expected = Level.DOWN if own is Level.UP else Level.UP
            elif flip & cfg.check_mask:
                expected = Level.UNKNOWN
            else:
                expected = own  # the laser source's status lines are not checked
            assert level_of(word, cfg) is expected, (hex(word), i)


def test_level_of_refuses_failed_reads_and_swapped_replies() -> None:
    for word in (0xFFFF, 0x0000, 0x10000, -1, 0x1FFFA):
        assert level_of(word, CFG) is Level.UNKNOWN, hex(word)
    assert level_of(True, CFG) is Level.UNKNOWN  # type: ignore[arg-type]
    assert level_of(0xFFFA, CFG) is Level.UP


def test_a_wrong_bit_never_produces_a_gesture() -> None:
    """The configuration names bit 14, but the pedal is on bit 15: every press changes a
    checked bit, so it reads UNKNOWN (LOST), never DOWN."""
    cfg = PedalConfig(bit=14, pressed_level=0, idle_word=0xFFFA)
    rng = random.Random(3)
    for _ in range(50):
        c = Contact()
        c.stay(False, 1.0)
        for _ in range(4):
            c.press(rng.choice([0.2, 2.5]), [0.002], [0.003])
            c.stay(False, 0.8)
        wave = c.wave()
        trace = observe(wave, Loop(0.008, 0.035, rng.randrange(2**32)), cfg=cfg)
        assert not [e for e in trace.events if e.kind in (K.TAP, K.HOLD, K.DOWN)]
        assert K.LOST in kinds(trace)


def test_a_commissioning_record_with_the_wrong_polarity_is_refused() -> None:
    with pytest.raises(ConfigError):
        PedalConfig(bit=15, pressed_level=1, idle_word=0xFFFA)


# =================================================== (B) a real foot on a real loop

TAPS = (0.08, 0.12, 0.2, 0.4, 0.6)
HOLDS = (2.2, 2.5, 3.0, 4.0)
NORMAL = (0.008, 0.035)
TEN_MS = (0.008, 0.012)  # "about every 10 ms": the loop the station runs
SLOW = (0.008, 0.039)  # slow, but never more than debounce_s between readings
BAD_DAY = (0.008, 0.080)
RUNS = 5000
# Corrected by the fixer: on the 8-35 ms loop the taps start at 120 ms, as this file's
# docstring says. An 80 ms tap there can show as two readings 8 ms apart, which is what
# a 10 ms spike shows too; the fix for PED-1 refuses both. 80 ms taps are tested on the
# 10 ms loop, where every one is recognised.
TAPS_FROM_120 = tuple(g for g in TAPS if g >= 0.12)


def foot_bounce(rng: random.Random) -> list[float]:
    total = rng.uniform(0.003, 0.008)
    pieces: list[float] = []
    while sum(pieces) < total:
        pieces.append(min(rng.uniform(0.0002, 0.0015), total - sum(pieces) + 1e-6))
    return pieces


@dataclass
class Tally:
    exact: int = 0  # recognised exactly once, nothing else
    missed: int = 0
    double: int = 0
    wrong: int = 0  # a TAP for a hold or a HOLD for a tap
    worst_latency: float = -math.inf  # HOLD.at minus (first contact + hold_s)
    trouble: int = 0  # UNSTABLE, STUCK or LOST anywhere in the session


def foot_on_loop(
    profile: tuple[float, float], runs: int, seed: int, tap_lengths: tuple[float, ...] = TAPS
) -> dict[float, Tally]:
    rng = random.Random(seed)
    tallies = {g: Tally() for g in tap_lengths + HOLDS}
    for _ in range(runs):
        gestures = list(tap_lengths + HOLDS)
        rng.shuffle(gestures)
        c = Contact()
        c.stay(False, rng.uniform(0.7, 1.0))
        marks: list[tuple[float, float]] = []
        for g in gestures:
            c.stay(False, rng.uniform(0.7, 1.0))  # at least 700 ms after the last bounce
            marks.append((g, c.t))
            c.press(g, foot_bounce(rng), foot_bounce(rng))
        c.stay(False, 0.8)
        wave = c.wave()
        loop = Loop(profile[0], profile[1], rng.randrange(2**32))
        trace = observe(wave, loop)
        trouble = any(e.kind in (K.UNSTABLE, K.STUCK, K.LOST) for e in trace.events)
        bounds = [t0 for _, t0 in marks[1:]] + [math.inf]
        for (g, t0), t1 in zip(marks, bounds, strict=True):
            mine = [e for e in trace.events if t0 <= e.at < t1]
            taps = sum(e.kind is K.TAP for e in mine)
            holds = [e for e in mine if e.kind is K.HOLD]
            tally = tallies[g]
            tally.trouble += trouble
            want_hold = g in HOLDS
            right, other = (len(holds), taps) if want_hold else (taps, len(holds))
            if other:
                tally.wrong += 1
            elif right == 1:
                tally.exact += 1
            elif right == 0:
                tally.missed += 1
            else:
                tally.double += 1
            for h in holds:
                tally.worst_latency = max(tally.worst_latency, h.at - (t0 + CFG.hold_s))
    return tallies


def summary(name: str, tallies: dict[float, Tally], runs: int) -> str:
    lines = [f"{name}: {runs} runs per gesture"]
    for g, t in tallies.items():
        what = "hold" if g in HOLDS else "tap"
        latency = f", worst HOLD latency {t.worst_latency * 1000:.0f} ms" if g in HOLDS else ""
        lines.append(
            f"  {what} {g * 1000:5.0f} ms: {100 * t.exact / runs:6.2f}% exact, "
            f"missed {t.missed}, double {t.double}, wrong kind {t.wrong}, "
            f"sessions with trouble {t.trouble}{latency}"
        )
    return "\n".join(lines)


@pytest.mark.parametrize(
    ("profile", "taps", "seed"),
    [(NORMAL, TAPS_FROM_120, 20261115), (TEN_MS, TAPS, 1116)],
    ids=["8 to 35 ms, taps from 120 ms", "8 to 12 ms, taps from 80 ms"],
)
def test_a_real_foot_on_the_normal_loop_is_recognised_every_time(
    profile: tuple[float, float], taps: tuple[float, ...], seed: int
) -> None:
    tallies = foot_on_loop(profile, RUNS, seed=seed, tap_lengths=taps)
    name = f"loop {profile[0] * 1000:.0f} to {profile[1] * 1000:.0f} ms"
    print("\n" + summary(name, tallies, RUNS))
    for g, t in tallies.items():
        assert t.trouble == 0, (g, t)
        assert t.exact == RUNS, (g, t)
        if g in HOLDS:
            # two loop periods plus the bounce at worst
            assert t.worst_latency <= 2 * profile[1] + 0.008, (g, t)


def test_a_real_foot_on_a_bad_day_never_gets_the_wrong_gesture() -> None:
    """8 to 80 ms between samples. Missing a gesture is allowed here (and reported);
    reading a tap as a hold, a hold as a tap, or one gesture twice is not.

    Corrected by the fixer: this test also asked for every hold to be recognised on
    this loop. That contradicts the fix for PED-3 (critical): on a loop that leaves more
    than debounce_s between readings, a release can hide between two of them, so such a
    press is never a HOLD. Holds are now required on the slowest loop that never leaves
    more than debounce_s (next test); on this one they are missed, which is the safe way
    to fail."""
    tallies = foot_on_loop(BAD_DAY, RUNS, seed=1115)
    print("\n" + summary("bad day, 8 to 80 ms", tallies, RUNS))
    for g, t in tallies.items():
        assert t.wrong == 0, (g, t)
        assert t.double == 0, (g, t)


def test_a_real_foot_on_a_slow_loop_still_holds_every_time() -> None:
    """8 to 39 ms between samples: slower than the normal profile, but never a silence
    the debounce cannot cover. Every hold is recognised exactly once, and every tap long
    enough that two readings debounce_s apart are sure to see it (from about 126 ms:
    2 x 39 ms + 8 ms of bounce + 40 ms); shorter taps may be missed, but none is wrong
    or double."""
    tallies = foot_on_loop(SLOW, RUNS, seed=1117)
    print("\n" + summary("slow loop, 8 to 39 ms", tallies, RUNS))
    for g, t in tallies.items():
        assert t.trouble == 0, (g, t)
        assert t.wrong == 0, (g, t)
        assert t.double == 0, (g, t)
        if g in HOLDS or g >= 0.2:
            assert t.exact == RUNS, (g, t)


# ============================================================ STUCK and UNSTABLE


def test_stuck_comes_once_on_time_under_jitter() -> None:
    rng = random.Random(10)
    for run in range(200):
        down_at_start = run % 2 == 1
        c = Contact(closed_at_start=down_at_start)
        if not down_at_start:
            c.stay(False, rng.uniform(0.7, 1.0))
        t0 = 0.0 if down_at_start else c.t
        if down_at_start:
            c.stay(True, 10.6)
        else:
            c.press(10.6, foot_bounce(rng), [])
        c.to(True)
        c.stay(True, 0.0)
        wave = c.wave()
        trace = observe(wave, Loop(*NORMAL, rng.randrange(2**32)))
        stuck = [e for e in trace.events if e.kind is K.STUCK]
        holds = [e for e in trace.events if e.kind is K.HOLD]
        assert len(stuck) == 1, (run, trace.events)
        assert t0 + CFG.stuck_s <= stuck[0].at <= t0 + CFG.stuck_s + 2 * NORMAL[1] + 0.008
        assert len(holds) == (0 if down_at_start else 1)
        assert not [e for e in trace.events if e.kind in (K.TAP, K.UNSTABLE, K.LOST)]


@pytest.mark.parametrize("profile", [NORMAL, (0.008, 0.012), (0.005, 0.015)])
def test_ordinary_bounce_never_trips_unstable(profile: tuple[float, float]) -> None:
    """Fifteen gestures in under a minute, each with 3 to 8 ms of bounce on both edges:
    more than an operator makes, and never a sign of a bad signal."""
    rng = random.Random(42)
    worst = 0
    for _ in range(300):
        c = Contact()
        c.stay(False, 1.0)
        for _ in range(15):
            c.press(rng.choice([0.1, 0.2, 0.3, 2.2]), foot_bounce(rng), foot_bounce(rng))
            c.stay(False, rng.uniform(0.7, 1.0))
        wave = c.wave()
        assert wave.end < 60.0
        trace = observe(wave, Loop(*profile, rng.randrange(2**32)))
        unstable = [e for e in trace.events if e.kind is K.UNSTABLE]
        worst = max(worst, len(unstable))
        assert unstable == [], f"UNSTABLE on a {profile} loop after ordinary bounce"


def test_a_floating_input_trips_unstable_within_a_second() -> None:
    """The other side of the threshold: a line that flickers at random is reported."""
    rng = random.Random(11)
    for _ in range(200):
        c = Contact()
        c.stay(False, 1.0)
        start = c.t
        while c.t < start + 3.0:
            c.stay(True, rng.uniform(0.0005, 0.01))
            c.stay(False, rng.uniform(0.0005, 0.01))
        c.stay(False, 0.5)
        trace = observe(c.wave(), Loop(*NORMAL, rng.randrange(2**32)))
        unstable = [e for e in trace.events if e.kind is K.UNSTABLE]
        assert unstable, "no UNSTABLE in 3 s of a flickering line"
        assert unstable[0].at < start + 1.0, unstable[0]


# ======================================= the release that fires (added 2026-11-16)
#
# The owner's decision of 2026-11-16: the laser fires on the release after a completed hold.
# So the monitor must give exactly one UP for the press whose hold completed, debounced; and
# a contact that bounces as it opens must give neither a second press nor anything else,
# because any press after the release stops the laser it has just started.

RELEASE_BOUNCE_S = 0.020
"""The longest bounce at the release these tests allow: a worn switch, well past the 3 to 8
ms a sound one shows."""
RELEASE_LOOPS = {"steady 10 ms": (0.010, 0.010), "8 to 12 ms": TEN_MS, "8 to 35 ms": NORMAL}
FLOOR_DEBOUNCE = replace(CFG, debounce_s=0.02)
"""The shortest debounce the configuration accepts: a 20 ms bounce lasts as long as it. On
it the loop must read the pedal at least every 20 ms (pedal rule 2), so the 8 to 35 ms loop
is left out there: no hold is recognised on it at all."""
RELEASE_CASES = {
    **{f"debounce 40 ms, {name}": (CFG, loop) for name, loop in RELEASE_LOOPS.items()},
    "debounce 20 ms, steady 10 ms": (FLOOR_DEBOUNCE, (0.010, 0.010)),
    "debounce 20 ms, 8 to 12 ms": (FLOOR_DEBOUNCE, TEN_MS),
}


def release_bounce(rng: random.Random) -> list[float]:
    """Chatter at the release: open and closed in turn, from 0 to RELEASE_BOUNCE_S in all."""
    total = rng.uniform(0.0, RELEASE_BOUNCE_S)
    pieces: list[float] = []
    while sum(pieces) < total:
        pieces.append(min(rng.uniform(0.0003, 0.005), total - sum(pieces)))
    return pieces


@pytest.mark.parametrize(("pedal", "profile"), RELEASE_CASES.values(), ids=RELEASE_CASES)
def test_a_completed_hold_is_followed_by_exactly_one_up_whatever_bounces_at_the_release(
    pedal: PedalConfig, profile: tuple[float, float]
) -> None:
    rng = random.Random(20261116)
    for run in range(500):
        c = Contact()
        c.stay(False, rng.uniform(0.7, 1.0))
        pressed_at = c.t
        hold = rng.uniform(2.2, 4.0)
        bounce = release_bounce(rng)
        c.press(hold, foot_bounce(rng), bounce)
        opened_at = pressed_at + hold  # the contact first opens here; the bounce follows
        c.stay(False, 1.0)
        trace = observe(c.wave(), Loop(*profile, rng.randrange(2**32)), cfg=pedal)
        events = trace.events
        assert kinds(trace)[1:] == [K.DOWN, K.HOLD, K.UP], (run, events)
        down, held, up = events[1:]
        assert down.clean, (run, events)
        assert held.clean, (run, events)
        assert up.clean, (run, events)
        assert up.held_s >= CFG.hold_s, (run, up)
        # The UP is stamped with its first reading after the contact opened, and is reported
        # only once the contact has stayed open for debounce_s after the last bounce.
        assert opened_at - EPS <= up.at <= opened_at + sum(bounce) + profile[1] + EPS, (run, up)


def engraved(
    wave: Wave, loop: Loop, cfg: GateConfig, pedal: PedalConfig = CFG
) -> list[tuple[float, object]]:
    """Monitor and gate as the laser thread runs them, with a link that starts at once: the
    permit is redeemed at once, the engraving runs 3 s and finishes. A job is armed at
    0.5 s. Returns every action with its time."""
    mon = PedalMonitor(pedal)
    gate = Gate(cfg, hold_s=pedal.hold_s, stuck_s=pedal.stuck_s)
    out: list[tuple[float, object]] = [(0.0, a) for a in gate.handle(Attached(0.0, fresh=True))]
    mon.reset(0.0)
    previewing = offered = False
    ends_at: float | None = None
    for kind, t in loop.ops(wave.end):
        if kind != "sample" or t == 0.0:
            continue
        if t >= 0.5 and not offered:
            offered = True
            out += [(t, a) for a in gate.handle(Offer(t, "a" * 64, "power_on"))]
        step = list(gate.handle(Tick(t)))
        if previewing:
            step += gate.handle(PreviewStatus(t, loops=3))
        if ends_at is not None and t >= ends_at:
            ends_at = None
            step += gate.handle(EngraveFinished(t))
        for ev in mon.sample(level_of(wave.word(t), pedal), t):
            step += gate.handle(Pedal(ev))
        i = 0
        while i < len(step):
            a = step[i]
            if isinstance(a, RequestJournal):
                step += gate.handle(JournalReady(t, a.job_digest))
            elif isinstance(a, StartPreview):
                previewing = True
            elif isinstance(a, StopLink):
                previewing, ends_at = False, None
            elif isinstance(a, StartEngrave):
                previewing = False
                if gate.redeem(a.permit, a.permit.job_digest, t):
                    step += gate.handle(EngraveStarted(t))
                    ends_at = t + 3.0
                else:
                    step += gate.handle(EngraveRefused(t, "refused"))
            i += 1
        out += [(t, a) for a in step]
    return out


@pytest.mark.parametrize(("pedal", "profile"), RELEASE_CASES.values(), ids=RELEASE_CASES)
def test_bounce_at_the_release_is_never_read_as_the_press_that_stops_the_laser(
    pedal: PedalConfig, profile: tuple[float, float]
) -> None:
    """Through the real gate: tap, red dot, hold, and a release that bounces for up to 20
    ms. The laser starts once, at the release, and the job runs to its end: no stop."""
    cfg = GateConfig(warmup_s=1.0)  # so that each run is short; the rules are the same
    rng = random.Random(1116)
    for run in range(200):
        c = Contact()
        c.stay(False, rng.uniform(1.5, 2.0))
        c.press(rng.uniform(0.12, 0.6), foot_bounce(rng), foot_bounce(rng))
        c.stay(False, rng.uniform(2.7, 4.0))  # the red dot on, and min_preview_s with it
        pressed_at = c.t
        hold = rng.uniform(2.2, 4.0)  # every release comes inside the 3 s window
        c.press(hold, foot_bounce(rng), release_bounce(rng))
        c.stay(False, 4.0)
        actions = engraved(c.wave(), Loop(*profile, rng.randrange(2**32)), cfg, pedal)
        starts = [(t, a) for t, a in actions if isinstance(a, StartEngrave)]
        assert len(starts) == 1, (run, actions)
        (started, start) = starts[0]
        assert start.permit.issued_at >= pressed_at + hold - EPS  # counted from the release
        assert started > pressed_at + hold
        reports = [a for _, a in actions if isinstance(a, Report)]
        assert Report("done") in reports, (run, reports)
        assert not [a for a in reports if a.kind == "interrupted"], (run, reports)
        assert StopLink("pedal") not in [a for _, a in actions], run


def test_a_press_after_the_release_still_stops_the_laser() -> None:
    """The other side: a real second press, 0.3 s after the release, stops the job."""
    cfg = GateConfig(warmup_s=1.0)
    c = Contact()
    c.stay(False, 1.5)
    c.press(0.2, [0.002], [0.003])
    c.stay(False, 3.0)
    c.press(2.5, [0.002, 0.001], [0.002, 0.004, 0.003])
    c.stay(False, 0.3)
    c.press(0.15, [0.003], [0.002])
    c.stay(False, 4.0)
    actions = engraved(c.wave(), grid(0.01), cfg)
    assert len([a for _, a in actions if isinstance(a, StartEngrave)]) == 1
    assert Report("interrupted", "Stopped with the pedal.") in [a for _, a in actions]
    assert Report("done") not in [a for _, a in actions]
