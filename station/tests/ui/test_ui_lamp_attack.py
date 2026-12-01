"""An attack on the lamp logic and the lamp drivers, written by someone who did not build them.

(A) ``frame_for`` over every status the types allow, against a lamp table written here
    independently from contracts/ui.md, plus the safety rules that must hold for every one.
(B) ``lamp_is_lit`` sampled at 1 ms over 20 s: duty, period, countable flashes, odd times.
(C) The drivers against gpiozero's mock pin factory and a temporary stand-in for
    /sys/class/leds/ACT: blocking and failing pins, close from anywhere, beeps, wiring.

A test that fails here is a finding. None is skipped or marked xfail on purpose.
"""

from __future__ import annotations

import itertools
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path

import pytest
from gpiozero.pins.mock import MockFactory, MockPin, MockPWMPin

from laserstation.model import (
    Job,
    JobState,
    MaterialProfile,
    Outcome,
    Problem,
    StationMode,
    StationStatus,
)
from laserstation.ui.indicator import (
    Blink,
    FourLampIndicator,
    LampFrame,
    OnboardLampIndicator,
    RgbLampIndicator,
    frame_for,
    lamp_is_lit,
    single_lamp,
)

OFF, ON, SLOW, FAST = Blink.OFF, Blink.ON, Blink.SLOW, Blink.FAST
HB, HB2 = Blink.HEARTBEAT, Blink.HEARTBEAT2
M = StationMode
LOGGER = "laserstation.ui.indicator"

# =============================================================================== (A)
# The contract's lamp table, written out from contracts/ui.md, "The lamps". Not read
# from the code. (job's lamp, LASER, OK, buzzer); "count" means N flashes on LASER.

CONTRACT_ROWS: dict[str, tuple[Blink, Blink | str, Blink, str]] = {
    "starting": (OFF, OFF, FAST, ""),
    "nothing to do": (OFF, OFF, HB, ""),
    "job waiting, laser off": (ON, OFF, HB, ""),
    "job waiting, pedal dead": (ON, OFF, SLOW, ""),
    "armed": (SLOW, OFF, OFF, "short"),
    "red dot": (FAST, OFF, OFF, ""),
    "holding": (ON, FAST, OFF, "tick"),
    # Added for the owner's decision of 2026-11-16 (the laser fires on the release after a
    # completed hold), before the contract's table has the row: the hold is done, lift the
    # foot to engrave. OK lit beside LASER, where holding and engraving both leave it dark.
    "lift": (ON, FAST, FAST, "lift"),
    "engraving": (ON, ON, OFF, ""),
    # The contract's table says OK steady ON here, which contradicts its own "a state that asks
    # him to act blinks" and test_finished_well_blinks_something below (LAMP-6). The fixer
    # chose OK slow blink, the side that cannot leave a frozen lamp looking like an instruction.
    "finished well": (OFF, OFF, SLOW, "double"),
    "stopped with the pedal": (OFF, SLOW, ON, "long"),
    "problem": (OFF, "count", OFF, "long"),
}
CONTRACT_FLASHES = {
    Problem.PEDAL: 1,
    Problem.LASER_LINK: 2,
    Problem.JOB_INTERRUPTED: 3,
    Problem.NEEDS_CALIBRATION: 4,
    Problem.NOT_COMMISSIONED: 5,
    Problem.STATION_ERROR: 6,
}
LIVE_ROW = {
    M.ARMED: "armed",
    M.PREVIEW: "red dot",
    M.HOLDING: "holding",
    M.RELEASING: "lift",
    M.MARKING: "engraving",
}
PEDAL_LIVE = {M.ARMED, M.PREVIEW, M.HOLDING, M.RELEASING}
DANGEROUS = PEDAL_LIVE | {M.MARKING}  # the pedal is live, or the beam is about to be / is on
ABOUT_TO_FIRE_OR_FIRING = {M.HOLDING, M.RELEASING, M.MARKING}
ASKS_TO_ACT = {
    "job waiting, laser off",  # load the blank, switch the laser on
    "job waiting, pedal dead",  # switch the laser off and on
    "armed",  # tap
    "red dot",  # check the outline, hold
    "holding",  # keep holding
    "lift",  # lift the foot: it engraves
    "finished well",  # switch the laser off, take the part out
    "stopped with the pedal",  # the blank is scrap, switch the laser off
    "problem",  # the cure
}


def profile(name: str, lamp: str) -> MaterialProfile:
    return MaterialProfile(name, name.title(), lamp, (1.0, 0.35, 0.0), True, ())


MATERIALS = {
    "gold": profile("gold", "gold"),
    "black": profile("black", "black"),
    "red": profile("red", "red"),  # a lamp value the strip does not have
}
JOB_MATERIALS = [None, "gold", "black", "red", "missing"]  # "missing": not in MATERIALS


def make_job(material: str) -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label="NESS",
        order_ref="#1001",
        material=material,
        artwork_sha256="0" * 64,
        state=JobState.READY,
        created_at="2026-11-15T12:00:00Z",
    )


EDGES = [(None, None), (0.0, 0.0), (1.0, -1.0), (0.5, 1e9)]  # (progress, seconds_left)


@cache
def every_status() -> tuple[tuple[StationStatus, bool], ...]:
    """Every (status, backend_silent) the attack covers: 22 400 combinations."""
    out = []
    for mode, material, outcome, problem, warm, (prog, left), silent in itertools.product(
        list(StationMode),
        JOB_MATERIALS,
        [None, *Outcome],
        [None, *Problem],
        [False, True],
        EDGES,
        [False, True],
    ):
        st = StationStatus(
            mode=mode,
            message="ENGRAVING" if warm else "",  # a message never decides the lamps
            job=None if material is None else make_job(material),
            laser_connected=mode not in (M.LASER_OFF, M.STARTING),
            progress=prog,
            seconds_left=left,
            problem=problem,
            last_outcome=outcome,
            warming_up=warm,
        )
        out.append((st, silent))
    return tuple(out)


def contract_row(st: StationStatus) -> tuple[str | None, str]:
    """(row name, "") when the contract names the row; (None, why) when it does not."""
    live = st.mode in LIVE_ROW
    if st.problem is not None:
        return (None, f"a problem in {st.mode.value}") if live else ("problem", "")
    if live:
        return LIVE_ROW[st.mode], ""
    if st.mode in (M.FAULT, M.NOT_COMMISSIONED):
        return None, f"{st.mode.value} mode with no problem set"
    if st.last_outcome is Outcome.INTERRUPTED:
        return None, f"outcome interrupted with no problem set ({st.mode.value})"
    if st.mode is M.STARTING:
        return "starting", ""
    if st.mode is M.NOT_ARMED and st.last_outcome is Outcome.DONE:
        return "finished well", ""
    if st.mode is M.NOT_ARMED and st.last_outcome is Outcome.STOPPED:
        return "stopped with the pedal", ""
    if st.job is None:
        return "nothing to do", ""
    if st.mode is M.LASER_OFF:
        return "job waiting, laser off", ""
    return "job waiting, pedal dead", ""


def which_job_lamp(st: StationStatus) -> str | None:
    if st.job is None or st.job.material not in MATERIALS:
        return None
    lamp = MATERIALS[st.job.material].lamp
    return lamp if lamp in ("gold", "black") else None


def expected(st: StationStatus, silent: bool) -> tuple[LampFrame | None, str]:
    """The frame the contract asks for, or (None, why the contract does not say)."""
    row, why = contract_row(st)
    if row is None:
        return None, why
    job, laser, ok, beep = CONTRACT_ROWS[row]
    lamp = which_job_lamp(st)
    if job is not OFF and lamp is None:
        return None, f"the job's lamp cannot be told ({row})"
    if silent and st.mode not in LIVE_ROW:
        if ok is HB:
            ok = HB2
        else:
            return None, f"backend silent while {row}"
    count = 0
    if laser == "count":
        laser, count = OFF, CONTRACT_FLASHES[st.problem]  # type: ignore[index]
    return (
        LampFrame(
            gold=job if lamp == "gold" else OFF,
            black=job if lamp == "black" else OFF,
            laser=laser,  # type: ignore[arg-type]
            ok=ok,
            laser_count=count,
            beep=beep,
        ),
        "",
    )


def lamps(frame: LampFrame) -> tuple[Blink, Blink, Blink, Blink, int]:
    """What the four lamps show, without the buzzer."""
    return (frame.gold, frame.black, frame.laser, frame.ok, frame.laser_count)


def describe(st: StationStatus, silent: bool) -> str:
    job = st.job.material if st.job else None
    return (
        f"mode={st.mode.value} job={job} outcome={st.last_outcome and st.last_outcome.value} "
        f"problem={st.problem and st.problem.value} silent={silent}"
    )


def short(frame: LampFrame) -> str:
    parts = [f"{n}={getattr(frame, n).value}" for n in ("gold", "black", "laser", "ok")]
    if frame.laser_count:
        parts.append(f"count={frame.laser_count}")
    if frame.beep:
        parts.append(f"beep={frame.beep}")
    return " ".join(parts)


def report(bad: list[str]) -> str:
    return f"{len(bad)} cases, first ones:\n" + "\n".join(sorted(set(bad))[:12])


def test_every_status_the_contract_names_gets_exactly_its_row() -> None:
    bad = []
    for st, silent in every_status():
        want, _why = expected(st, silent)
        got = frame_for(st, MATERIALS, backend_silent=silent)
        if want is not None and got != want:
            bad.append(f"{describe(st, silent)}: want {short(want)}, got {short(got)}")
    assert not bad, report(bad)


def unspecified_choices() -> dict[str, set[str]]:
    """Every combination the contract does not cover, with what the code shows for it."""
    out: dict[str, set[str]] = {}
    for st, silent in every_status():
        want, why = expected(st, silent)
        if want is None:
            out.setdefault(why, set()).add(short(frame_for(st, MATERIALS, backend_silent=silent)))
    return out


def test_the_combinations_the_contract_leaves_open_are_the_known_ones() -> None:
    """A list for the report; it changes when the contract or the code changes."""
    reasons = set(unspecified_choices())
    assert {
        "a problem in armed",
        "a problem in preview",
        "a problem in holding",
        "a problem in marking",
        "fault mode with no problem set",
        "not_commissioned mode with no problem set",
        "backend silent while starting",
        "backend silent while job waiting, pedal dead",
        "backend silent while finished well",
        "backend silent while stopped with the pedal",
        "backend silent while problem",
        "the job's lamp cannot be told (armed)",
        "the job's lamp cannot be told (job waiting, laser off)",
    } <= reasons


def problem_state(st: StationStatus) -> bool:
    """A problem the operator must see: named, or implied by FAULT / NOT_COMMISSIONED / an
    interrupted engraving while the laser is calm."""
    if st.problem is not None:
        return True
    if st.mode in LIVE_ROW:
        return False
    return st.mode in (M.FAULT, M.NOT_COMMISSIONED) or st.last_outcome is Outcome.INTERRUPTED


def laser_lit(frame: LampFrame) -> bool:
    return frame.laser is not OFF or frame.laser_count > 0


def test_laser_lamp_lights_for_firing_a_problem_and_a_pedal_stop_and_never_otherwise() -> None:
    bad = []
    for st, silent in every_status():
        stop = st.mode is M.NOT_ARMED and st.last_outcome is Outcome.STOPPED
        # RELEASING joins HOLDING and MARKING (the owner's decision of 2026-11-16): lifting
        # the foot then fires the laser.
        want = st.mode in ABOUT_TO_FIRE_OR_FIRING or problem_state(st) or stop
        got = laser_lit(frame_for(st, MATERIALS, backend_silent=silent))
        if got != want:
            bad.append(f"{describe(st, silent)}: LASER {'lit' if got else 'dark'}")
    assert not bad, report(bad)


def test_a_live_pedal_never_looks_like_a_dead_one() -> None:
    live: dict[tuple, str] = {}
    dead: dict[tuple, str] = {}
    for st, silent in every_status():
        frame = lamps(frame_for(st, MATERIALS, backend_silent=silent))
        (live if st.mode in DANGEROUS else dead).setdefault(frame, describe(st, silent))
    shared = set(live) & set(dead)
    assert not shared, [(live[f], dead[f]) for f in shared][:5]


def test_no_status_is_all_dark() -> None:
    dark = lamps(LampFrame())
    bad = [
        describe(st, silent)
        for st, silent in every_status()
        if lamps(frame_for(st, MATERIALS, backend_silent=silent)) == dark
    ]
    assert not bad, report(bad)


def blinking(frame: LampFrame) -> bool:
    rhythms = (frame.gold, frame.black, frame.laser, frame.ok)
    return frame.laser_count > 0 or any(b not in (OFF, ON) for b in rhythms)


def asks_to_act(st: StationStatus) -> bool:
    if st.mode is M.MARKING:  # the beam is on: he waits (any press stops it)
        return False
    if problem_state(st):
        return True
    row, _why = contract_row(st)
    return row in ASKS_TO_ACT


def test_every_state_that_asks_him_to_act_has_a_blinking_lamp() -> None:
    bad = []
    for st, silent in every_status():
        frame = frame_for(st, MATERIALS, backend_silent=silent)
        if asks_to_act(st) and not blinking(frame):
            bad.append(f"{describe(st, silent)}: {short(frame)}")
    assert not bad, report(bad)


def test_no_two_problems_share_a_flash_count_and_each_count_is_the_contracts() -> None:
    counts = {}
    for problem in Problem:
        st = StationStatus(mode=M.NOT_ARMED, message="", problem=problem)
        counts[problem] = frame_for(st, MATERIALS).laser_count
    assert counts == CONTRACT_FLASHES
    assert len(set(counts.values())) == len(counts)


def test_warming_up_progress_time_left_and_message_never_change_the_lamps() -> None:
    seen: dict[tuple, LampFrame] = {}
    bad = []
    for st, silent in every_status():
        key = (st.mode, st.job, st.last_outcome, st.problem, silent)
        frame = frame_for(st, MATERIALS, backend_silent=silent)
        if seen.setdefault(key, frame) != frame:
            bad.append(describe(st, silent))
    assert not bad, report(bad)


# Smallest reproductions of what the sweep above finds.


@pytest.mark.parametrize("mode", [M.ARMED, M.PREVIEW])
def test_a_problem_while_the_pedal_is_live_still_shows_its_flash_count(mode: StationMode) -> None:
    st = StationStatus(mode=mode, message="", job=make_job("gold"), problem=Problem.PEDAL)
    frame = frame_for(st, MATERIALS)
    assert frame.gold is not OFF  # the pedal is live: the job's lamp keeps blinking
    assert frame.laser_count == 1  # and the stuck pedal must be visible: one flash


def test_finished_well_blinks_something() -> None:
    st = StationStatus(
        mode=M.NOT_ARMED, message="DONE. SWITCH LASER OFF", last_outcome=Outcome.DONE
    )
    assert blinking(frame_for(st, MATERIALS))


# =============================================================================== (B)

STEP_MS = 1


def sample(blink: Blink, count: int = 0, seconds: float = 20.0, start: float = 0.0) -> list[bool]:
    return [lamp_is_lit(blink, start + i / 1000, count) for i in range(round(seconds * 1000))]


def lit_runs(s: list[bool]) -> list[tuple[int, int]]:
    """(start ms, length ms) of every lit stretch, including partial ones at the ends."""
    runs, start = [], None
    for i, lit in enumerate(s):
        if lit and start is None:
            start = i
        elif not lit and start is not None:
            runs.append((start, i - start))
            start = None
    if start is not None:
        runs.append((start, len(s) - start))
    return runs


@pytest.mark.parametrize(
    ("blink", "on_ms", "starts"),
    [
        (SLOW, 500, [1000]),
        (FAST, 125, [250]),
        (HB, 80, [4000]),
        (HB2, 80, [400, 3600]),
    ],
)
def test_rhythm_duty_and_period_over_20_s(blink: Blink, on_ms: int, starts: list[int]) -> None:
    s = sample(blink)
    runs = lit_runs(s)
    assert all(length == on_ms for _start, length in runs), runs[:5]
    gaps = [b[0] - a[0] for a, b in itertools.pairwise(runs)]
    assert gaps == (starts * len(gaps))[: len(gaps)]
    assert abs(sum(s) / len(s) - on_ms * len(starts) / sum(starts)) < 0.001


def test_on_and_off_over_20_s() -> None:
    assert all(sample(ON))
    assert not any(sample(OFF))


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 6])
def test_a_person_counting_flashes_between_pauses_gets_exactly_n(n: int) -> None:
    s = sample(OFF, count=n)
    runs = lit_runs(s)
    assert all(length == 250 for _start, length in runs[:-1])
    groups: list[list[int]] = [[runs[0][0]]]
    for a, b in itertools.pairwise(runs):
        gap = b[0] - (a[0] + a[1])
        assert gap == 250 or gap >= 1500, gap  # inside a group, or a long pause
        if gap >= 1000:
            groups.append([b[0]])
        else:
            groups[-1].append(b[0])
    complete = groups[:-1]  # the last group may be cut by the end of the 20 s
    assert len(complete) >= 3
    assert all(len(g) == n for g in complete), [len(g) for g in complete]
    assert all(b[0] - a[0] == n * 500 + 1500 for a, b in itertools.pairwise(complete))


@pytest.mark.parametrize("n", [0, 1, 2, 3, 4, 5, 6])
@pytest.mark.parametrize("blink", list(Blink))
def test_t_zero_negative_and_very_large_times(blink: Blink, n: int) -> None:
    period_ms = n * 500 + 1500 if n else 4000  # 4 s covers every plain rhythm
    if blink is not OFF or n:
        assert lamp_is_lit(blink, 0.0, n)  # every pattern starts lit
    for i in range(-2 * period_ms, 0, 7):  # negative time continues the pattern backwards
        assert lamp_is_lit(blink, i / 1000, n) == lamp_is_lit(blink, (i + 4 * period_ms) / 1000, n)
    base = round(1e7 / (period_ms / 1000)) * period_ms / 1000  # about 1e7 s, a whole period
    for i in range(0, 2 * period_ms, 3):
        assert lamp_is_lit(blink, base + i / 1000, n) == lamp_is_lit(blink, i / 1000, n), i


def test_slow_and_fast_cannot_be_confused_in_any_one_second_window() -> None:
    slow, fast = sample(SLOW, seconds=4.0), sample(FAST, seconds=4.0)
    for start in range(0, 3000):
        n_slow = len(lit_runs(slow[start : start + 1000]))
        n_fast = len(lit_runs(fast[start : start + 1000]))
        assert n_slow <= 2, start
        assert n_fast >= 4, start


# =============================================================================== (C)

GOLD, BLACK, LASER, OK, BUZZER = 21, 26, 20, 16, 19
LAMP_PINS = {"gold": GOLD, "black": BLACK, "laser": LASER, "ok": OK}


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class AttackPin(MockPin):
    """A mock pin that can raise, block or be slow on a write, and remembers what it was
    last driven to while it was an output."""

    fail_writes = 0  # this many writes raise; -1: every write raises
    gate: threading.Event | None = None  # when set to an Event, each write waits for it
    delay = 0.0  # seconds every write takes, after the level has changed
    last_driven: float | None = None

    def _set_state(self, value: object) -> None:
        if self.fail_writes:
            if self.fail_writes > 0:
                self.fail_writes -= 1
            raise OSError("the pin could not be written")
        super()._set_state(value)
        self.last_driven = float(value)  # type: ignore[arg-type]
        if self.delay:
            time.sleep(self.delay)
        gate = self.gate
        if gate is not None:
            gate.wait(10.0)


def wait_until(condition: Callable[[], bool], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


def settle() -> None:
    time.sleep(0.2)


@pytest.fixture
def factory() -> MockFactory:
    return MockFactory(pin_class=AttackPin)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def four_lamps(
    factory: MockFactory, clock: FakeClock | None, **kwargs: object
) -> FourLampIndicator:
    return FourLampIndicator(
        gold_pin=GOLD,
        black_pin=BLACK,
        laser_pin=LASER,
        ok_pin=OK,
        buzzer_pin=BUZZER,
        pin_factory=factory,
        clock=clock,
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.fixture
def four(factory: MockFactory, clock: FakeClock) -> Iterator[FourLampIndicator]:
    indicator = four_lamps(factory, clock)
    yield indicator
    for pin in (GOLD, BLACK, LASER, OK, BUZZER):
        p = factory.pin(pin)
        p.gate, p.fail_writes, p.delay = None, 0, 0.0
    indicator.close()


def pin(factory: MockFactory, number: int) -> AttackPin:
    return factory.pin(number)  # type: ignore[return-value]


def high(factory: MockFactory, number: int) -> bool:
    return bool(factory.pin(number).state)


def lit_now(factory: MockFactory) -> dict[str, bool]:
    return {name: high(factory, number) for name, number in LAMP_PINS.items()}


def warnings_from(caplog: pytest.LogCaptureFixture) -> int:
    return len([r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING])


GOLD_JOB = make_job("gold")
SITUATIONS: dict[str, StationStatus] = {
    "starting": StationStatus(mode=M.STARTING, message=""),
    "nothing to do": StationStatus(mode=M.LASER_OFF, message=""),
    "job waiting, laser off": StationStatus(mode=M.LASER_OFF, message="", job=GOLD_JOB),
    "job waiting, pedal dead": StationStatus(mode=M.NOT_ARMED, message="", job=GOLD_JOB),
    "armed": StationStatus(mode=M.ARMED, message="", job=GOLD_JOB),
    "red dot": StationStatus(mode=M.PREVIEW, message="", job=GOLD_JOB),
    "holding": StationStatus(mode=M.HOLDING, message="", job=GOLD_JOB),
    "lift": StationStatus(mode=M.RELEASING, message="", job=GOLD_JOB),
    "engraving": StationStatus(mode=M.MARKING, message="", job=GOLD_JOB),
    "finished well": StationStatus(mode=M.NOT_ARMED, message="", last_outcome=Outcome.DONE),
    "stopped with the pedal": StationStatus(
        mode=M.NOT_ARMED, message="", last_outcome=Outcome.STOPPED
    ),
    "problem 2": StationStatus(mode=M.NOT_ARMED, message="", problem=Problem.LASER_LINK),
    "problem 6": StationStatus(mode=M.FAULT, message="", problem=Problem.STATION_ERROR),
}


def test_pins_follow_every_row_of_the_table(four: FourLampIndicator, factory, clock) -> None:
    for name, st in SITUATIONS.items():
        frame = frame_for(st, MATERIALS)
        clock.now += 100.0
        shown_at = clock.now
        four.show(frame)
        for t in (0.01, 0.06, 0.2, 0.6, 1.1, 2.3, 3.95):
            clock.now = shown_at + t
            want = {
                "gold": lamp_is_lit(frame.gold, t),
                "black": lamp_is_lit(frame.black, t),
                "laser": lamp_is_lit(frame.laser, t, frame.laser_count),
                "ok": lamp_is_lit(frame.ok, t),
            }
            assert wait_until(lambda want=want: lit_now(factory) == want), (name, t)


def test_show_returns_at_once_while_a_pin_write_blocks(four, factory, clock) -> None:
    gate = threading.Event()
    four.show(LampFrame(gold=SLOW))
    assert wait_until(lambda: high(factory, GOLD))
    pin(factory, BLACK).gate = gate  # the thread now hangs inside every black write
    try:
        settle()
        started = time.monotonic()
        for i in range(1000):
            four.show(LampFrame(gold=ON, laser=FAST if i % 2 else ON))
        assert time.monotonic() - started < 0.1
    finally:
        gate.set()


def test_close_returns_promptly_while_a_pin_write_blocks(factory, clock) -> None:
    indicator = four_lamps(factory, clock)
    gate = threading.Event()
    indicator.show(LampFrame(gold=SLOW))
    assert wait_until(lambda: high(factory, GOLD))
    pin(factory, GOLD).gate = gate
    releaser = threading.Timer(4.0, gate.set)  # so that the test itself cannot hang
    releaser.start()
    try:
        settle()
        started = time.monotonic()
        indicator.close()
        took = time.monotonic() - started
    finally:
        gate.set()
        releaser.cancel()
    assert took < 1.5, f"close() blocked its caller for {took:.1f} s"


def test_a_pin_that_raises_on_every_write_is_logged_once(
    four, factory, clock, caplog: pytest.LogCaptureFixture
) -> None:
    four.show(LampFrame(ok=HB))
    assert wait_until(lambda: high(factory, OK))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        pin(factory, LASER).fail_writes = -1
        for i in range(40):
            four.show(LampFrame(gold=ON, laser=FAST if i % 2 else ON))
            clock.now += 0.05
            time.sleep(0.025)  # about 1 s at the thread's 25 updates a second
        settle()
    assert warnings_from(caplog) == 1


def test_one_glitch_on_one_pin_does_not_leave_the_lamps_dark_for_good(four, factory, clock) -> None:
    four.show(LampFrame(ok=HB))
    assert wait_until(lambda: high(factory, OK))
    pin(factory, LASER).fail_writes = 1  # a single failed write, then the pin works again
    settle()
    four.show(LampFrame(gold=SLOW))  # the station arms: the pedal is now live
    clock.now += 0.1
    assert wait_until(lambda: high(factory, GOLD)), "pedal live, every lamp dark"


def test_a_dead_buzzer_does_not_darken_the_lamps(four, factory, clock) -> None:
    pin(factory, BUZZER).fail_writes = -1  # the buzzer's wire is pulled
    settle()
    four.show(LampFrame(gold=SLOW, beep="short"))  # armed: the pedal is live
    clock.now += 0.1
    assert wait_until(lambda: high(factory, GOLD)), "pedal live, every lamp dark"


def released_low(factory: MockFactory, numbers: tuple[int, ...]) -> bool:
    return all(
        pin(factory, n).function == "input" and not pin(factory, n).last_driven for n in numbers
    )


ALL_PINS = (GOLD, BLACK, LASER, OK, BUZZER)
EVERYTHING = LampFrame(gold=ON, black=ON, laser=ON, ok=ON, beep="tick")


def test_close_twice_leaves_every_pin_low_and_released(factory, clock) -> None:
    indicator = four_lamps(factory, clock)
    indicator.show(EVERYTHING)
    assert wait_until(lambda: all(lit_now(factory).values()))
    indicator.close()
    assert released_low(factory, ALL_PINS)
    indicator.close()
    indicator.show(EVERYTHING)
    settle()
    assert released_low(factory, ALL_PINS)


def test_close_from_another_thread_leaves_every_pin_low_and_released(factory, clock) -> None:
    indicator = four_lamps(factory, clock)
    indicator.show(EVERYTHING)
    assert wait_until(lambda: all(lit_now(factory).values()))
    closer = threading.Thread(target=indicator.close)
    closer.start()
    closer.join(5.0)
    assert not closer.is_alive()
    assert released_low(factory, ALL_PINS)


def test_close_while_the_thread_is_mid_update(factory, clock) -> None:
    for n in ALL_PINS:
        pin(factory, n).delay = 0.03  # one update now takes about 150 ms
    indicator = four_lamps(factory, clock)
    indicator.show(EVERYTHING)
    assert wait_until(lambda: all(lit_now(factory).values()))
    time.sleep(0.07)  # somewhere in the middle of an update
    indicator.close()
    assert released_low(factory, ALL_PINS)


def test_a_second_concurrent_close_does_not_return_before_the_lamps_are_off(factory, clock):
    indicator = four_lamps(factory, clock)
    indicator.show(LampFrame(gold=ON))
    assert wait_until(lambda: high(factory, GOLD))
    pin(factory, GOLD).delay = 0.5  # the thread spends most of its time in the gold write
    time.sleep(0.6)
    first = threading.Thread(target=indicator.close)
    first.start()
    time.sleep(0.05)
    indicator.close()  # the service's own shutdown, a moment later
    gold_after_close = high(factory, GOLD)
    first.join(5.0)
    assert not gold_after_close, "close() returned with the GOLD lamp still lit"


def test_frames_swapped_from_two_threads_never_stop_the_lamps(
    factory, caplog: pytest.LogCaptureFixture
) -> None:
    indicator = four_lamps(factory, None)  # the real clock
    stop = time.monotonic() + 1.0
    frames = [frame_for(st, MATERIALS) for st in SITUATIONS.values()]
    counts = [0, 0]

    def hammer(k: int) -> None:
        i = 0
        while time.monotonic() < stop:
            indicator.show(frames[(i + k) % len(frames)])
            i += 1
        counts[k] = i

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        workers = [threading.Thread(target=hammer, args=(k,)) for k in (0, 1)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(5.0)
        try:
            assert min(counts) >= 1000
            indicator.show(LampFrame(gold=ON, laser=ON))
            assert wait_until(lambda: high(factory, GOLD) and high(factory, LASER))
        finally:
            indicator.close()
    assert warnings_from(caplog) == 0


def test_the_lamp_thread_dies_with_the_process() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    code = (
        "from gpiozero.pins.mock import MockFactory\n"
        "from laserstation.ui.indicator import Blink, FourLampIndicator, LampFrame\n"
        "ind = FourLampIndicator(gold_pin=21, black_pin=26, laser_pin=20, ok_pin=16,\n"
        "                        pin_factory=MockFactory())\n"
        "ind.show(LampFrame(gold=Blink.FAST))\n"
        "import time; time.sleep(0.2)\n"
        "print('leaving without close', flush=True)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(src)}
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert time.monotonic() - started < 15
    assert "Traceback" not in result.stderr, result.stderr


def buzzer_rises(factory: MockFactory) -> int:
    states = [s.state for s in factory.pin(BUZZER).states]
    return sum(1 for a, b in itertools.pairwise(states) if b and not a)


def test_a_beep_plays_once_however_often_the_same_frame_is_shown(four, factory, clock) -> None:
    armed = frame_for(SITUATIONS["armed"], MATERIALS)
    four.show(armed)
    assert wait_until(lambda: high(factory, BUZZER))
    for at in (0.3, 1.0, 2.0, 3.0, 5.0):
        clock.now = at
        four.show(armed)
        time.sleep(0.06)
    assert buzzer_rises(factory) == 1


def test_tick_stops_as_soon_as_the_frame_changes(four, factory, clock) -> None:
    four.show(frame_for(SITUATIONS["holding"], MATERIALS))
    assert wait_until(lambda: high(factory, BUZZER))
    four.show(frame_for(SITUATIONS["engraving"], MATERIALS))
    before = buzzer_rises(factory)
    for i in range(1, 30):
        clock.now = i * 0.1
        time.sleep(0.03)
    assert not high(factory, BUZZER)
    assert buzzer_rises(factory) == before


def test_the_lift_beeping_follows_the_ticking_and_stops_when_the_engraving_starts(
    four, factory, clock
) -> None:
    """The owner's decision of 2026-11-16: the hold's ticking turns into fast beeping when the
    hold is done (lift the foot to engrave), and the beeping stops once the laser starts."""
    four.show(frame_for(SITUATIONS["holding"], MATERIALS))
    assert wait_until(lambda: high(factory, BUZZER))
    clock.now = 10.0
    four.show(frame_for(SITUATIONS["lift"], MATERIALS))
    rises = buzzer_rises(factory)
    for i in range(1, 21):  # one second of the lift rhythm: five beeps a second
        clock.now = 10.0 + i * 0.05
        time.sleep(0.06)
    assert buzzer_rises(factory) - rises >= 3
    four.show(frame_for(SITUATIONS["engraving"], MATERIALS))
    before = buzzer_rises(factory)
    for i in range(1, 20):
        clock.now = 12.0 + i * 0.1
        time.sleep(0.03)
    assert not high(factory, BUZZER)
    assert buzzer_rises(factory) == before


def test_a_problem_right_after_a_pedal_stop_still_beeps(four, factory, clock) -> None:
    four.show(frame_for(SITUATIONS["stopped with the pedal"], MATERIALS))  # one long beep
    assert wait_until(lambda: high(factory, BUZZER))
    clock.now = 3.0
    assert wait_until(lambda: not high(factory, BUZZER))
    four.show(frame_for(SITUATIONS["problem 2"], MATERIALS))  # "one long beep on entering"
    assert wait_until(lambda: high(factory, BUZZER), timeout=1.0)


@pytest.fixture
def pwm_factory() -> MockFactory:
    return MockFactory(pin_class=MockPWMPin)


@pytest.mark.parametrize(
    ("frame", "rgb"),
    [
        (LampFrame(gold=ON, laser=FAST), (1.0, 0.0, 0.0)),
        (LampFrame(gold=ON), (1.0, 0.35, 0.0)),
        (LampFrame(black=ON), (1.0, 1.0, 1.0)),
        (LampFrame(gold=ON, black=ON), (0.0, 0.0, 1.0)),
        (LampFrame(ok=ON), (0.0, 1.0, 0.0)),
        (LampFrame(), (0.0, 0.0, 0.0)),
    ],
)
@pytest.mark.parametrize("common_anode", [False, True])
def test_rgb_wiring_both_ways(pwm_factory, frame, rgb, common_anode: bool) -> None:
    indicator = RgbLampIndicator(
        red_pin=LASER,
        green_pin=OK,
        blue_pin=GOLD,
        common_anode=common_anode,
        pin_factory=pwm_factory,
        clock=FakeClock(),
    )
    want = tuple(1.0 - c if common_anode else c for c in rgb)

    def levels() -> tuple[float, ...]:
        return tuple(round(float(pwm_factory.pin(p).state), 2) for p in (LASER, OK, GOLD))

    try:
        indicator.show(frame)
        assert wait_until(lambda: levels() == want), levels()
    finally:
        indicator.close()


def one_lamp_pattern(st: StationStatus, *, with_color: bool) -> tuple:
    which, blink, count = single_lamp(frame_for(st, MATERIALS))
    return (which, blink, count) if with_color else (blink, count)


@pytest.mark.parametrize("with_color", [False, True], ids=["one-color lamp", "rgb lamp"])
def test_on_one_lamp_a_live_pedal_never_looks_like_a_dead_one(with_color: bool) -> None:
    live: dict[tuple, str] = {}
    dead: dict[tuple, str] = {}
    for st, silent in every_status():
        if silent:
            continue
        pattern = one_lamp_pattern(st, with_color=with_color)
        (live if st.mode in DANGEROUS else dead).setdefault(pattern, describe(st, silent))
    shared = set(live) & set(dead)
    assert not shared, sorted((str(p), live[p], dead[p]) for p in shared)


def make_led_dir(tmp_path: Path) -> Path:
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none rc-feedback [mmc0] timer heartbeat\n")
    (led_dir / "brightness").write_text("0\n")
    return led_dir


def test_onboard_lamp_folder_vanishing_mid_run_raises_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    led_dir = make_led_dir(tmp_path)
    clock = FakeClock()
    indicator = OnboardLampIndicator(led_dir=str(led_dir), clock=clock)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        indicator.show(LampFrame(gold=ON))
        assert wait_until(lambda: (led_dir / "brightness").read_text().strip() == "1")
        shutil.rmtree(led_dir)
        for i in range(20):
            indicator.show(LampFrame(gold=ON) if i % 2 else LampFrame())
            clock.now += 0.1
            time.sleep(0.03)
        settle()
        indicator.close()
        indicator.close()
    assert warnings_from(caplog) == 1


def test_onboard_lamp_trigger_is_restored_on_close(tmp_path: Path) -> None:
    led_dir = make_led_dir(tmp_path)
    indicator = OnboardLampIndicator(led_dir=str(led_dir), clock=FakeClock())
    assert (led_dir / "trigger").read_text().strip() == "none"
    indicator.show(LampFrame(gold=ON))
    assert wait_until(lambda: (led_dir / "brightness").read_text().strip() == "1")
    indicator.close()
    assert (led_dir / "trigger").read_text().strip() == "mmc0"
    assert (led_dir / "brightness").read_text().strip() == "0"


def test_onboard_lamp_that_cannot_be_written_is_not_left_frozen_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kernel keeps the lamp at its last brightness while the trigger is "none". If the
    lamp can no longer be switched off, the honest thing left is to give it back to the
    kernel's own trigger, instead of leaving it lit while the station runs on."""
    led_dir = make_led_dir(tmp_path)
    clock = FakeClock()
    indicator = OnboardLampIndicator(led_dir=str(led_dir), clock=clock)
    broken = threading.Event()
    write_text = Path.write_text

    def flaky_write(self: Path, data: str, *args: object, **kwargs: object) -> int:
        if broken.is_set() and self.name == "brightness":
            raise OSError(5, "Input/output error")
        return write_text(self, data, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "write_text", flaky_write)
    try:
        indicator.show(LampFrame(gold=ON))  # a job waiting: the lamp is lit
        assert wait_until(lambda: (led_dir / "brightness").read_text().strip() == "1")
        broken.set()
        indicator.show(LampFrame(gold=SLOW))  # the station arms
        clock.now += 0.7
        settle()
        frozen_on = (led_dir / "brightness").read_text().strip() == "1"
        given_back = (led_dir / "trigger").read_text().strip() == "mmc0"
        assert given_back or not frozen_on, "the ACT lamp is stuck lit while the pedal is live"
    finally:
        broken.clear()
        indicator.close()


def test_four_lamps_that_cannot_draw_a_frame_are_dark_not_frozen(factory, clock) -> None:
    # Corrected by the fixer. This test used a failing buzzer to kill the lamp thread and then
    # checked that the lamps stayed dark while ARMED was shown, which recorded the old
    # behaviour and contradicted test_a_dead_buzzer_does_not_darken_the_lamps above (LAMP-1).
    # A hardware error no longer stops the thread. What can still leave the thread unable to
    # draw is a frame it does not understand; then the lamps must be dark (never frozen), the
    # indicator unhealthy, and the next good frame must show again.
    indicator = four_lamps(factory, clock)
    try:
        indicator.show(EVERYTHING)
        assert wait_until(lambda: all(lit_now(factory).values()))
        indicator.show(LampFrame(gold="purple"))  # type: ignore[arg-type]  a bug upstream
        assert wait_until(lambda: not any(lit_now(factory).values()))
        assert not indicator.healthy
        settle()
        assert not any(lit_now(factory).values())  # dark, not frozen at EVERYTHING
        indicator.show(frame_for(SITUATIONS["armed"], MATERIALS))
        assert wait_until(lambda: high(factory, GOLD))
    finally:
        indicator.close()
