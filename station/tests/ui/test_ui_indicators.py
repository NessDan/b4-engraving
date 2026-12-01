"""The indicators: the null and recording ones, and the real ones against stand-ins.

GPIO runs against gpiozero's mock pin factory, the Pi's own lamp against a temporary folder
standing in for /sys/class/leds/ACT. The real indicators run their own thread, so the tests
drive a fake clock and wait (briefly) for the thread to catch up.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from gpiozero import LED
from gpiozero.pins.mock import MockFactory, MockPin, MockPWMPin

from laserstation.errors import ConfigError
from laserstation.model import Job, JobState, MaterialProfile, Outcome, StationMode, StationStatus
from laserstation.ui.indicator import (
    LAMP_TABLE,
    Blink,
    FourLampIndicator,
    Indicator,
    LampFrame,
    NullIndicator,
    OnboardLampIndicator,
    RecordingIndicator,
    RgbLampIndicator,
    Situation,
    buzzer_is_on,
    frame_for,
    give_back_onboard_lamp,
    single_lamp,
)

OFF, ON, SLOW, FAST = Blink.OFF, Blink.ON, Blink.SLOW, Blink.FAST
GOLD, BLACK, LASER, OK, BUZZER = 21, 26, 20, 16, 19
LOGGER = "laserstation.ui.indicator"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class FlakyPin(MockPin):
    """A mock pin that raises once ``fail`` is set, like a pin whose wire was pulled."""

    fail = False

    def _set_state(self, value: object) -> None:
        if self.fail:
            raise OSError("the pin could not be written")
        super()._set_state(value)


def wait_until(condition: Callable[[], bool], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


def settle() -> None:
    """Long enough for several turns of an indicator thread (about 25 a second)."""
    time.sleep(0.2)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def factory() -> MockFactory:
    return MockFactory()


@pytest.fixture
def four(factory: MockFactory, clock: FakeClock) -> Iterator[FourLampIndicator]:
    indicator = FourLampIndicator(
        gold_pin=GOLD,
        black_pin=BLACK,
        laser_pin=LASER,
        ok_pin=OK,
        buzzer_pin=BUZZER,
        pin_factory=factory,
        clock=clock,
    )
    yield indicator
    indicator.close()


def high(factory: MockFactory, pin: int) -> bool:
    return bool(factory.pin(pin).state)


def lamps_lit(factory: MockFactory) -> dict[str, bool]:
    return {
        name: high(factory, pin)
        for name, pin in [("gold", GOLD), ("black", BLACK), ("laser", LASER), ("ok", OK)]
    }


# ------------------------------------------------------------------- null and recording


def test_null_indicator_accepts_everything() -> None:
    indicator = NullIndicator()
    indicator.show(LampFrame(laser=ON))
    indicator.close()
    indicator.close()


def test_recording_indicator_keeps_every_frame_in_order() -> None:
    indicator = RecordingIndicator()
    frames = [LampFrame(ok=Blink.HEARTBEAT), LampFrame(gold=ON), LampFrame(gold=ON)]
    for frame in frames:
        indicator.show(frame)
    assert indicator.frames == frames
    assert not indicator.closed
    indicator.close()
    indicator.close()
    assert indicator.closed


def test_every_indicator_is_an_indicator(tmp_path: Path, factory: MockFactory) -> None:
    led_dir = make_led_dir(tmp_path)
    made = [
        NullIndicator(),
        RecordingIndicator(),
        FourLampIndicator(gold_pin=1, black_pin=2, laser_pin=3, ok_pin=4, pin_factory=factory),
        OnboardLampIndicator(led_dir=str(led_dir)),
    ]
    try:
        for indicator in made:
            assert isinstance(indicator, Indicator)
    finally:
        for indicator in made:
            indicator.close()


# ------------------------------------------------------------------------ four lamps


def test_pins_follow_steady_lamps(four: FourLampIndicator, factory: MockFactory) -> None:
    four.show(LampFrame(gold=ON, ok=ON))
    expected = {"gold": True, "black": False, "laser": False, "ok": True}
    assert wait_until(lambda: lamps_lit(factory) == expected)
    four.show(LampFrame(black=ON, laser=ON))
    expected = {"gold": False, "black": True, "laser": True, "ok": False}
    assert wait_until(lambda: lamps_lit(factory) == expected)


def test_pins_follow_the_rhythm(
    four: FourLampIndicator, factory: MockFactory, clock: FakeClock
) -> None:
    four.show(LampFrame(laser=FAST))
    assert wait_until(lambda: high(factory, LASER))
    clock.now = 0.2  # FAST: dark from 125 to 250 ms
    assert wait_until(lambda: not high(factory, LASER))
    clock.now = 0.3
    assert wait_until(lambda: high(factory, LASER))


def test_counted_flashes_on_the_laser_pin(
    four: FourLampIndicator, factory: MockFactory, clock: FakeClock
) -> None:
    clock.now = 10.0
    four.show(LampFrame(laser_count=2))
    for at, lit in [
        (10.1, True),
        (10.3, False),
        (10.6, True),
        (10.8, False),
        (11.5, False),
        (12.4, False),
        (12.6, True),
    ]:
        clock.now = at
        assert wait_until(lambda lit=lit: high(factory, LASER) is lit), at


def test_a_new_frame_starts_its_pattern_lit(
    four: FourLampIndicator, factory: MockFactory, clock: FakeClock
) -> None:
    clock.now = 5.2  # in the dark half of a FAST blink if the pattern ran from 0
    four.show(LampFrame(gold=FAST))
    assert wait_until(lambda: high(factory, GOLD))


def test_active_low_lamps_are_inverted(factory: MockFactory) -> None:
    indicator = FourLampIndicator(
        gold_pin=GOLD,
        black_pin=BLACK,
        laser_pin=LASER,
        ok_pin=OK,
        active_high=False,
        pin_factory=factory,
    )
    try:
        indicator.show(LampFrame(gold=ON))
        expected = {"gold": False, "black": True, "laser": True, "ok": True}
        assert wait_until(lambda: lamps_lit(factory) == expected)
    finally:
        indicator.close()
    assert lamps_lit(factory) == {"gold": True, "black": True, "laser": True, "ok": True}


def test_a_beep_plays_once_per_new_value(
    four: FourLampIndicator, factory: MockFactory, clock: FakeClock
) -> None:
    four.show(LampFrame(gold=SLOW, beep="short"))
    assert wait_until(lambda: high(factory, BUZZER))
    clock.now = 0.5
    assert wait_until(lambda: not high(factory, BUZZER))
    four.show(LampFrame(gold=SLOW, beep="short"))  # the same frame again: no new beep
    clock.now = 1.0
    settle()
    assert not high(factory, BUZZER)
    four.show(LampFrame(gold=FAST))
    settle()
    four.show(LampFrame(gold=SLOW, beep="short"))  # entering ARMED again: a new beep
    assert wait_until(lambda: high(factory, BUZZER))


def test_a_long_beep_is_longer_than_a_short_one(
    four: FourLampIndicator, factory: MockFactory, clock: FakeClock
) -> None:
    four.show(LampFrame(laser_count=1, beep="long"))
    assert wait_until(lambda: high(factory, BUZZER))
    clock.now = 0.3
    settle()
    assert high(factory, BUZZER)
    clock.now = 1.0
    assert wait_until(lambda: not high(factory, BUZZER))


def test_tick_repeats_twice_a_second_while_it_stays(
    four: FourLampIndicator, factory: MockFactory, clock: FakeClock
) -> None:
    four.show(LampFrame(gold=ON, laser=FAST, beep="tick"))
    for at, on in [(0.0, True), (0.2, False), (0.5, True), (0.7, False), (1.0, True)]:
        clock.now = at
        assert wait_until(lambda on=on: high(factory, BUZZER) is on), at
    four.show(LampFrame(gold=ON, laser=ON))
    clock.now = 1.5
    settle()
    assert not high(factory, BUZZER)


def test_show_never_blocks(four: FourLampIndicator) -> None:
    started = time.monotonic()
    for i in range(10_000):
        four.show(LampFrame(laser_count=i % 7))
    assert time.monotonic() - started < 1.0


def test_close_switches_everything_off_and_releases_the_pins(factory: MockFactory) -> None:
    before = set(threading.enumerate())
    indicator = FourLampIndicator(
        gold_pin=GOLD,
        black_pin=BLACK,
        laser_pin=LASER,
        ok_pin=OK,
        buzzer_pin=BUZZER,
        pin_factory=factory,
    )
    started = set(threading.enumerate()) - before
    assert len(started) == 1
    assert all(thread.daemon for thread in started)
    indicator.show(LampFrame(gold=ON, black=ON, laser=ON, ok=ON, beep="long"))
    assert wait_until(lambda: all(lamps_lit(factory).values()))
    indicator.close()
    assert not any(lamps_lit(factory).values())
    assert not high(factory, BUZZER)
    assert not any(thread.is_alive() for thread in started)
    for pin in (GOLD, BLACK, LASER, OK, BUZZER):
        LED(pin, pin_factory=factory).close()  # free again: claiming it does not raise
    indicator.close()  # twice is fine
    indicator.show(LampFrame(gold=ON))  # and showing after close does nothing
    settle()
    assert not any(lamps_lit(factory).values())


def test_a_pin_that_raises_is_logged_once_and_does_not_break_show(
    factory: MockFactory, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    flaky = factory.pin(LASER, pin_class=FlakyPin)
    indicator = FourLampIndicator(
        gold_pin=GOLD,
        black_pin=BLACK,
        laser_pin=LASER,
        ok_pin=OK,
        pin_factory=factory,
        clock=clock,
    )
    try:
        indicator.show(LampFrame(gold=ON))
        assert wait_until(lambda: high(factory, GOLD))
        flaky.fail = True
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            for i in range(20):
                indicator.show(LampFrame(gold=ON, laser=FAST if i % 2 else ON))
                clock.now += 0.1
                time.sleep(0.02)
            settle()
        errors = [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]
        assert len(errors) == 1
        # Corrected (LAMP-1). This used to check that every lamp went dark ("quiet"). Dark
        # means "the Pi is off", which is false while the station runs, and in ARMED it reads
        # "pedal dead". The other lamps keep working and the indicator reports itself unhealthy,
        # so that the station can refuse to arm.
        assert high(factory, GOLD)
        assert not indicator.healthy
        flaky.fail = False  # the wire is back: the LASER lamp works again, and so does health
        assert wait_until(lambda: indicator.healthy)
    finally:
        indicator.close()
        indicator.close()
    assert not indicator.healthy  # a closed indicator shows nothing


def test_a_pin_in_use_is_a_config_error_and_frees_the_others(factory: MockFactory) -> None:
    taken = LED(OK, pin_factory=factory)
    with pytest.raises(ConfigError):
        FourLampIndicator(
            gold_pin=GOLD, black_pin=BLACK, laser_pin=LASER, ok_pin=OK, pin_factory=factory
        )
    taken.close()
    for pin in (GOLD, BLACK, LASER):
        LED(pin, pin_factory=factory).close()


# ------------------------------------------------------------------------- one lamp


def test_single_lamp_priority() -> None:
    assert single_lamp(LampFrame()) == ("off", OFF, 0)
    assert single_lamp(LampFrame(ok=Blink.HEARTBEAT)) == ("ok", Blink.HEARTBEAT, 0)
    assert single_lamp(LampFrame(gold=ON, ok=Blink.HEARTBEAT)) == ("gold", ON, 0)
    assert single_lamp(LampFrame(black=SLOW)) == ("black", SLOW, 0)
    assert single_lamp(LampFrame(gold=FAST, black=FAST)) == ("both", FAST, 0)
    assert single_lamp(LampFrame(gold=ON, laser=FAST)) == ("laser", FAST, 0)
    # Corrected (LAMP-5): stopped with the pedal (LASER slow) used to be SLOW on one lamp,
    # which is what ARMED looks like there. On one lamp SLOW and FAST now mean only "pedal
    # live" or "about to fire / firing"; the pedal-dead stop is steady, like DONE.
    assert single_lamp(LampFrame(laser=SLOW, ok=ON)) == ("laser", ON, 0)
    assert single_lamp(LampFrame(laser_count=4)) == ("laser", OFF, 4)


def test_on_one_lamp_engraving_blinks_fast() -> None:
    assert single_lamp(LampFrame(gold=ON, laser=ON)) == ("laser", FAST, 0)


def test_on_one_lamp_lift_your_foot_is_the_one_slow_laser_state() -> None:
    """The owner's decision of 2026-11-16: the laser fires on the release after a completed
    hold. On the Pi's one lamp, holding and engraving are FAST; the moment to lift the foot is
    the change to SLOW, the rhythm one lamp keeps for a live pedal."""
    materials = {"gold": MaterialProfile("gold", "Gold", "gold", (1, 0.35, 0), True, ())}
    job = _job()

    def one(mode: StationMode) -> tuple[str, Blink, int]:
        return single_lamp(frame_for(StationStatus(mode=mode, message="", job=job), materials))

    assert one(StationMode.RELEASING) == ("laser", SLOW, 0)
    assert one(StationMode.HOLDING)[1:] == (FAST, 0)
    assert one(StationMode.MARKING)[1:] == (FAST, 0)


def test_lift_beeps_five_times_a_second_where_holding_ticks_twice() -> None:
    def beeps(beep: str) -> int:
        lit = [buzzer_is_on(beep, i / 1000) for i in range(1000)]
        return sum(1 for a, b in zip([False, *lit], lit, strict=False) if b and not a)

    def on_ms(beep: str) -> int:
        return sum(buzzer_is_on(beep, i / 1000) for i in range(1000))

    assert beeps("tick") == 2
    assert beeps("lift") == 5
    assert on_ms("lift") >= 4 * on_ms("tick")  # heard as a different sound, not only faster


def test_on_one_lamp_slow_and_fast_are_kept_for_a_live_pedal() -> None:
    assert single_lamp(LampFrame(ok=FAST)) == ("ok", ON, 0)  # starting
    assert single_lamp(LampFrame(ok=SLOW)) == ("ok", ON, 0)  # finished well
    assert single_lamp(LampFrame(gold=ON, ok=SLOW)) == ("gold", ON, 0)  # job, pedal dead
    assert single_lamp(LampFrame(gold=SLOW)) == ("gold", SLOW, 0)  # armed
    assert single_lamp(LampFrame(black=FAST)) == ("black", FAST, 0)  # red dot


def test_on_one_lamp_a_live_pedal_beats_a_problem_count() -> None:
    # Four lamps show both (LAMP-4); one lamp can show one thing, and "pedal live" must win:
    # a flash count alone is what a pedal-dead problem looks like.
    assert single_lamp(LampFrame(gold=SLOW, laser_count=1)) == ("gold", SLOW, 0)
    assert single_lamp(LampFrame(gold=FAST, black=FAST, laser_count=2)) == ("both", FAST, 0)


# ---------------------------------------------------------------------------- health


def test_null_and_recording_indicators_report_health() -> None:
    assert NullIndicator().healthy
    recording = RecordingIndicator()
    assert recording.healthy
    recording.healthy = False  # a station test can pretend its lamps have failed
    assert not recording.healthy


def test_a_running_indicator_is_healthy_and_a_closed_one_is_not(
    four: FourLampIndicator, factory: MockFactory
) -> None:
    four.show(LampFrame(gold=ON))
    assert wait_until(lambda: four.healthy)
    four.close()
    assert not four.healthy


def test_an_indicator_whose_thread_hangs_in_a_write_becomes_unhealthy(
    factory: MockFactory, clock: FakeClock
) -> None:
    gate = threading.Event()

    class HangingPin(MockPin):
        def _set_state(self, value: object) -> None:
            super()._set_state(value)
            if hang.is_set():
                gate.wait(10.0)

    hang = threading.Event()
    factory.pin(BLACK, pin_class=HangingPin)
    indicator = FourLampIndicator(
        gold_pin=GOLD, black_pin=BLACK, laser_pin=LASER, ok_pin=OK, pin_factory=factory, clock=clock
    )
    try:
        assert wait_until(lambda: indicator.healthy)
        hang.set()  # the thread now hangs inside the next black write
        assert wait_until(lambda: not indicator.healthy, timeout=3.0)
        hang.clear()
        gate.set()
        assert wait_until(lambda: indicator.healthy)
    finally:
        gate.set()
        indicator.close()


def test_a_dead_buzzer_does_not_make_the_lamps_unhealthy(
    factory: MockFactory, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    buzzer = factory.pin(BUZZER, pin_class=FlakyPin)
    indicator = FourLampIndicator(
        gold_pin=GOLD,
        black_pin=BLACK,
        laser_pin=LASER,
        ok_pin=OK,
        buzzer_pin=BUZZER,
        pin_factory=factory,
        clock=clock,
    )
    buzzer.fail = True  # after construction, which writes the buzzer's first level
    try:
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            indicator.show(LampFrame(gold=ON, beep="tick"))
            assert wait_until(lambda: high(factory, GOLD))
            settle()
        assert indicator.healthy  # the buzzer is optional: the lamps carry the meaning
        assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
    finally:
        buzzer.fail = False
        indicator.close()


def test_a_frame_that_cannot_be_drawn_leaves_the_lamps_dark_and_unhealthy_then_recovers(
    four: FourLampIndicator, factory: MockFactory
) -> None:
    four.show(LampFrame(gold=ON, black=ON, laser=ON, ok=ON))
    assert wait_until(lambda: all(lamps_lit(factory).values()))
    four.show(LampFrame(gold="purple"))  # type: ignore[arg-type]  a bug upstream
    assert wait_until(lambda: not any(lamps_lit(factory).values()))
    assert not four.healthy
    four.show(LampFrame(gold=SLOW))
    assert wait_until(lambda: high(factory, GOLD) and four.healthy)


def _job() -> Job:
    return Job(
        id="j",
        attempt=1,
        source="local",
        kind="test",
        label="T",
        order_ref="",
        material="gold",
        artwork_sha256="0" * 64,
        state=JobState.READY,
        created_at="2026-11-15T12:00:00Z",
    )


def test_on_one_lamp_firing_never_looks_like_a_state_where_hands_may_go_in() -> None:
    materials = {"gold": MaterialProfile("gold", "Gold", "gold", (1, 0.35, 0), True, ())}
    job = _job()

    def pattern(**kwargs: object) -> tuple[Blink, int]:
        st = StationStatus(message="", **kwargs)  # type: ignore[arg-type]
        _which, blink, count = single_lamp(frame_for(st, materials))
        return blink, count

    firing = {
        pattern(mode=StationMode.HOLDING, job=job),
        pattern(mode=StationMode.RELEASING, job=job),  # lifting fires (2026-11-16)
        pattern(mode=StationMode.MARKING, job=job),
    }
    hands_in = {
        pattern(mode=StationMode.LASER_OFF),
        pattern(mode=StationMode.LASER_OFF, job=job),
        pattern(mode=StationMode.NOT_ARMED, job=job),
        pattern(mode=StationMode.NOT_ARMED, last_outcome=Outcome.DONE),
        pattern(mode=StationMode.NOT_ARMED, last_outcome=Outcome.STOPPED),
        pattern(mode=StationMode.FAULT),
    }
    assert not firing & hands_in
    assert len(LAMP_TABLE) == len(Situation)


class ReleasePWMPin(MockPWMPin):
    """Remembers the level a pin was driven to when its PWM was stopped on release.

    gpiozero's mock sets a PWM pin's state to 0 when PWM stops, whatever it was before, and
    then makes it an input (on the Pi, lgpio leaves it floating). So what close() switched the
    lamp to is only visible at that moment.
    """

    level_at_release: float | None = None

    def _set_frequency(self, value: object) -> None:
        if value is None and self._frequency is not None:  # the first stop, not the pin's own
            self.level_at_release = float(self.state)
        super()._set_frequency(value)


@pytest.fixture
def pwm_factory() -> MockFactory:
    return MockFactory(pin_class=ReleasePWMPin)


def rgb_of(factory: MockFactory) -> tuple[float, float, float]:
    return tuple(round(float(factory.pin(p).state), 2) for p in (LASER, OK, GOLD))  # type: ignore[return-value]


def rgb_at_release(factory: MockFactory) -> tuple[float | None, ...]:
    assert all(factory.pin(p).function == "input" for p in (LASER, OK, GOLD))
    return tuple(factory.pin(p).level_at_release for p in (LASER, OK, GOLD))


@pytest.mark.parametrize(
    ("frame", "color"),
    [
        (LampFrame(gold=ON, laser=FAST), (1.0, 0.0, 0.0)),  # LASER first, red
        (LampFrame(gold=ON, ok=Blink.HEARTBEAT), (1.0, 0.35, 0.0)),  # then the job: amber
        (LampFrame(black=SLOW), (1.0, 1.0, 1.0)),  # or white
        (LampFrame(gold=ON, black=ON), (0.0, 0.0, 1.0)),  # unknown blank: blue
        (LampFrame(ok=ON), (0.0, 1.0, 0.0)),  # then OK, green
        (LampFrame(laser_count=3), (1.0, 0.0, 0.0)),
    ],
)
def test_rgb_lamp_shows_one_thing_by_priority(
    pwm_factory: MockFactory, frame: LampFrame, color: tuple[float, float, float]
) -> None:
    indicator = RgbLampIndicator(
        red_pin=LASER, green_pin=OK, blue_pin=GOLD, pin_factory=pwm_factory, clock=FakeClock()
    )
    try:
        indicator.show(frame)
        assert wait_until(lambda: rgb_of(pwm_factory) == color), rgb_of(pwm_factory)
    finally:
        indicator.close()
    assert rgb_at_release(pwm_factory) == (0.0, 0.0, 0.0)


def test_rgb_lamp_follows_the_rhythm_and_common_anode_inverts(pwm_factory: MockFactory) -> None:
    clock = FakeClock()
    indicator = RgbLampIndicator(
        red_pin=LASER,
        green_pin=OK,
        blue_pin=GOLD,
        common_anode=True,
        pin_factory=pwm_factory,
        clock=clock,
    )
    try:
        indicator.show(LampFrame(gold=ON, laser=ON))  # engraving: red, fast
        assert wait_until(lambda: rgb_of(pwm_factory) == (0.0, 1.0, 1.0))
        clock.now = 0.2
        assert wait_until(lambda: rgb_of(pwm_factory) == (1.0, 1.0, 1.0))
    finally:
        indicator.close()
    assert rgb_at_release(pwm_factory) == (1.0, 1.0, 1.0)  # common anode: high is dark
    for pin in (LASER, OK, GOLD):
        LED(pin, pin_factory=pwm_factory).close()


# --------------------------------------------------------------------- the Pi's own lamp


def make_led_dir(tmp_path: Path) -> Path:
    led_dir = tmp_path / "ACT"
    led_dir.mkdir()
    (led_dir / "trigger").write_text("none rc-feedback kbd-scrolllock [mmc0] timer heartbeat\n")
    (led_dir / "brightness").write_text("0\n")
    return led_dir


def read(path: Path) -> str:
    return path.read_text().strip()


def test_onboard_lamp_takes_the_lamp_and_gives_it_back(tmp_path: Path) -> None:
    led_dir = make_led_dir(tmp_path)
    clock = FakeClock()
    indicator = OnboardLampIndicator(led_dir=str(led_dir), clock=clock)
    try:
        assert read(led_dir / "trigger") == "none"
        indicator.show(LampFrame(gold=ON, ok=Blink.HEARTBEAT))  # a job waiting: on
        assert wait_until(lambda: read(led_dir / "brightness") == "1")
        indicator.show(LampFrame(black=SLOW))  # armed: slow
        clock.now = 0.7
        assert wait_until(lambda: read(led_dir / "brightness") == "0")
        clock.now = 1.2
        assert wait_until(lambda: read(led_dir / "brightness") == "1")
    finally:
        indicator.close()
    assert read(led_dir / "brightness") == "0"
    assert read(led_dir / "trigger") == "mmc0"
    indicator.close()
    assert read(led_dir / "trigger") == "mmc0"


def test_onboard_lamp_shows_counted_flashes(tmp_path: Path) -> None:
    led_dir = make_led_dir(tmp_path)
    clock = FakeClock()
    indicator = OnboardLampIndicator(led_dir=str(led_dir), clock=clock)
    try:
        indicator.show(LampFrame(laser_count=2, beep="long"))
        for at, lit in [(0.1, "1"), (0.3, "0"), (0.6, "1"), (0.8, "0"), (2.0, "0"), (2.6, "1")]:
            clock.now = at
            assert wait_until(lambda lit=lit: read(led_dir / "brightness") == lit), at
    finally:
        indicator.close()


def test_onboard_lamp_missing_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        OnboardLampIndicator(led_dir=str(tmp_path / "nowhere"))


def test_onboard_lamp_write_error_is_logged_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    led_dir = make_led_dir(tmp_path)
    clock = FakeClock()
    indicator = OnboardLampIndicator(led_dir=str(led_dir), clock=clock)
    try:
        settle()  # the lamp has written its first 0 and writes only on a change
        (led_dir / "brightness").unlink()
        (led_dir / "brightness").mkdir()  # writing to it now fails on every system
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            for i in range(10):
                indicator.show(LampFrame(ok=ON if i % 2 else OFF))
                clock.now += 0.1
                time.sleep(0.03)
            settle()
        errors = [r for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]
        assert len(errors) == 1
        # The lamp is given back to the kernel's own trigger at once, not left at its last
        # brightness, and the indicator says it is no longer showing the station (LAMP-3).
        assert read(led_dir / "trigger") == "mmc0"
        assert not indicator.healthy
    finally:
        indicator.close()
    assert read(led_dir / "trigger") == "mmc0"


def test_onboard_lamp_is_healthy_while_it_works(tmp_path: Path) -> None:
    led_dir = make_led_dir(tmp_path)
    indicator = OnboardLampIndicator(led_dir=str(led_dir), clock=FakeClock())
    try:
        assert wait_until(lambda: indicator.healthy)
    finally:
        indicator.close()
    assert not indicator.healthy


# ------------------------------------------------------------------------- the package


def test_importing_the_package_loads_neither_pil_nor_gpiozero() -> None:
    src = Path(__file__).resolve().parents[2] / "src"
    code = (
        "import sys\n"
        "import laserstation.ui as ui\n"
        "ui.frame_for, ui.FourLampIndicator, ui.PROBLEMS, ui.lamp_is_lit\n"
        "assert 'PIL' not in sys.modules, 'PIL'\n"
        "assert 'gpiozero' not in sys.modules, 'gpiozero'\n"
        "ui.render_frame\n"
        "assert 'PIL' in sys.modules\n"
        "print('ok')\n"
    )
    env = {**os.environ, "PYTHONPATH": str(src)}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_a_buzzer_pin_in_use_frees_the_lamp_pins(factory: MockFactory) -> None:
    taken = LED(BUZZER, pin_factory=factory)
    with pytest.raises(ConfigError):
        FourLampIndicator(
            gold_pin=GOLD,
            black_pin=BLACK,
            laser_pin=LASER,
            ok_pin=OK,
            buzzer_pin=BUZZER,
            pin_factory=factory,
        )
    taken.close()
    for pin in (GOLD, BLACK, LASER, OK, BUZZER):
        LED(pin, pin_factory=factory).close()


def killed(indicator: OnboardLampIndicator) -> None:
    """What the watchdog's exit or a crash leaves: the station gone without giving the lamp
    back. (The thread is stopped so that it writes no more; its give-back is skipped.)"""
    indicator._release = lambda: None  # type: ignore[method-assign]
    indicator.close()


def test_the_lamps_own_trigger_is_kept_in_the_run_folder_while_the_station_holds_it(
    tmp_path: Path,
) -> None:
    led_dir, run_dir = make_led_dir(tmp_path), tmp_path / "run"
    run_dir.mkdir()
    indicator = OnboardLampIndicator(led_dir=str(led_dir), keep_in=run_dir, clock=FakeClock())
    try:
        assert read(run_dir / "onboard-lamp-trigger") == "mmc0"
        assert read(led_dir / "trigger") == "none"
    finally:
        indicator.close()
    assert read(led_dir / "trigger") == "mmc0"
    assert not (run_dir / "onboard-lamp-trigger").exists()  # given back: nothing left


def test_after_a_stop_that_skipped_close_the_lamp_is_given_back_its_own_trigger(
    tmp_path: Path,
) -> None:
    """Found in an earlier round: when the watchdog ended the service, the Pi's lamp was left
    frozen with its trigger at "none", and the next start took that "none" for the lamp's
    own trigger. systemd's step after every stop gives it back from the run folder."""
    led_dir, run_dir = make_led_dir(tmp_path), tmp_path / "run"
    run_dir.mkdir()
    killed(OnboardLampIndicator(led_dir=str(led_dir), keep_in=run_dir, clock=FakeClock()))
    (led_dir / "trigger").write_text("[none] rc-feedback mmc0 timer heartbeat\n")  # as sysfs

    assert give_back_onboard_lamp(led_dir, run_dir) is True

    assert read(led_dir / "trigger") == "mmc0"
    assert not (run_dir / "onboard-lamp-trigger").exists()
    assert give_back_onboard_lamp(led_dir, run_dir) is False  # nothing kept any more


def test_a_start_after_a_stop_that_skipped_close_takes_the_kept_trigger_not_none(
    tmp_path: Path,
) -> None:
    led_dir, run_dir = make_led_dir(tmp_path), tmp_path / "run"
    run_dir.mkdir()
    killed(OnboardLampIndicator(led_dir=str(led_dir), keep_in=run_dir, clock=FakeClock()))
    (led_dir / "trigger").write_text("[none] rc-feedback mmc0 timer heartbeat\n")

    again = OnboardLampIndicator(led_dir=str(led_dir), keep_in=run_dir, clock=FakeClock())
    again.close()

    assert read(led_dir / "trigger") == "mmc0"


def test_none_is_never_kept_as_the_lamps_own_trigger(tmp_path: Path) -> None:
    led_dir, run_dir = make_led_dir(tmp_path), tmp_path / "run"
    run_dir.mkdir()
    (led_dir / "trigger").write_text("[none] rc-feedback mmc0 timer heartbeat\n")

    indicator = OnboardLampIndicator(led_dir=str(led_dir), keep_in=run_dir, clock=FakeClock())
    indicator.close()

    assert not (run_dir / "onboard-lamp-trigger").exists()
    assert give_back_onboard_lamp(led_dir, run_dir) is False


@pytest.mark.parametrize("kept", ["none", "", "mmc0; reboot", "x" * 65, "\x00"])
def test_a_kept_trigger_that_is_not_a_triggers_name_is_ignored(tmp_path: Path, kept: str) -> None:
    led_dir, run_dir = make_led_dir(tmp_path), tmp_path / "run"
    run_dir.mkdir()
    (led_dir / "trigger").write_text("[none] mmc0\n")
    (run_dir / "onboard-lamp-trigger").write_text(kept + "\n")

    assert give_back_onboard_lamp(led_dir, run_dir) is False
    assert read(led_dir / "trigger") == "[none] mmc0"


def test_a_run_folder_that_cannot_be_written_still_lets_the_lamp_work(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    led_dir = make_led_dir(tmp_path)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        indicator = OnboardLampIndicator(
            led_dir=str(led_dir), keep_in=tmp_path / "missing", clock=FakeClock()
        )
    try:
        assert wait_until(lambda: indicator.healthy)
        assert any("could not be kept" in record.getMessage() for record in caplog.records)
    finally:
        indicator.close()
    assert read(led_dir / "trigger") == "mmc0"


def test_onboard_lamp_without_a_marked_trigger_is_left_at_none(tmp_path: Path) -> None:
    led_dir = make_led_dir(tmp_path)
    (led_dir / "trigger").write_text("none mmc0 timer\n")
    indicator = OnboardLampIndicator(led_dir=str(led_dir))
    indicator.close()
    assert read(led_dir / "trigger") == "none"
    assert read(led_dir / "brightness") == "0"
