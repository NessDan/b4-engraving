"""The screen's own thread in the station service (``stationd.ScreenFeeder``).

The screen is fed from a thread of its own, never from the supervisor's pass: a few frames a
second, more only while the pedal is live, the laser fires or a time runs down. The buttons
only change the page. ``laserctl screen-test`` puts the test pattern up. A screen or button
fault is logged once and never stops the station.

The feeder is stepped by hand against stand-ins first; then the whole service runs in this
process with the Mini PiTFT's driver over a fake SPI bus.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import laserstation
from laserstation import commands
from laserstation.config import StationConfig, station_config_from_dict
from laserstation.interlock import GateState
from laserstation.jobs.store import JobStore
from laserstation.laserloop import LoopSnapshot
from laserstation.lmc.link import LinkMode
from laserstation.model import Outcome, Problem, StationMode, StationStatus
from laserstation.spool import Spool
from laserstation.station import HoldAnswer, JournalRequests
from laserstation.stationd import (
    BEHIND,
    CATCH_UP_S,
    FEEDER_ALIVE_S,
    SCREEN_BEAT_S,
    SCREEN_CALM_S,
    SCREEN_CONFIRM_S,
    SCREEN_FAST_S,
    SCREEN_REFRESH_S,
    STALE_AFTER_S,
    STALE_LIVE_S,
    WAIT,
    Decision,
    Live,
    ScreenBeat,
    ScreenFeeder,
    ScreenThread,
    StationView,
    build_display,
    run_station,
    screen_feeder,
    screen_page,
    screen_thread,
)
from laserstation.ui import display as ui
from laserstation.ui.buttons import NoButtons

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"
RAMWR = 0x2C


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class RecordingDisplay:
    def __init__(self) -> None:
        self.frames: list[Any] = []
        self.wakes = 0
        self.healthy = True

    def show(self, frame: Any) -> None:
        self.frames.append(frame)

    def wake(self) -> None:
        self.wakes += 1

    def close(self) -> None:
        pass


class SizedDisplay(RecordingDisplay):
    """A recording stand-in for the Mini PiTFT: landscape, rotation 90."""

    size = (240, 135)
    rotation = 90

    def __init__(self) -> None:
        super().__init__()
        self.dark = 0

    def go_dark(self) -> None:
        self.dark += 1


class FakeButtons:
    def __init__(self) -> None:
        self.waiting: list[str] = []

    def poll(self) -> list[str]:
        presses, self.waiting = self.waiting, []
        return presses

    def close(self) -> None:
        pass


def calm(**kwargs: Any) -> StationStatus:
    return StationStatus(mode=StationMode.LASER_OFF, message="Nothing to engrave.", **kwargs)


class Rig:
    def __init__(self, **feeder: Any) -> None:
        self.clock = FakeClock()
        self.display = RecordingDisplay()
        self.buttons = FakeButtons()
        self.status: StationStatus = calm()
        options: dict[str, Any] = {
            "display": self.display,
            "buttons": self.buttons,
            "status": lambda: self.status,
            "render": lambda status, page, blink_on, picture: ("page", page, status.mode, blink_on),
            "test_pattern": lambda lit: ("test pattern", tuple(sorted(lit))),
            "clock": self.clock,
        }
        options.update(feeder)
        self.feeder = ScreenFeeder(**options)

    def step(self, seconds: float = 0.0) -> None:
        self.clock.now += seconds
        self.feeder.step()

    @property
    def last(self) -> Any:
        return self.display.frames[-1]


# ----------------------------------------------------------------- the feeder, by hand


def test_a_calm_screen_is_drawn_once_and_again_only_when_it_changes() -> None:
    rig = Rig()
    rig.step()
    rig.step(0.05)
    rig.step(SCREEN_CALM_S)
    assert rig.display.frames == [("page", "now", StationMode.LASER_OFF, True)]
    rig.status = calm(queue_length=1)
    rig.step(0.05)
    assert len(rig.display.frames) == 2
    rig.step(SCREEN_REFRESH_S)  # nothing changed: drawn again now and then all the same
    assert len(rig.display.frames) == 3


def test_a_calm_screen_is_drawn_at_most_twice_a_second() -> None:
    rig = Rig()
    for count in range(100):
        rig.status = calm(queue_length=count)
        rig.step(0.05)
    assert len(rig.display.frames) <= 5 * 2 + 1


def test_a_live_screen_is_drawn_up_to_four_times_a_second() -> None:
    rig = Rig()
    for tenth in range(100):
        rig.status = StationStatus(
            mode=StationMode.ARMED, message="Tap.", seconds_left=240.0 - tenth / 10
        )
        rig.step(0.05)
    count = len(rig.display.frames)
    assert 5 / SCREEN_FAST_S - 3 <= count <= 5 / SCREEN_FAST_S + 1


def test_button_a_shows_the_next_page_at_once_and_wakes_the_backlight() -> None:
    rig = Rig()
    rig.step()
    rig.buttons.waiting = ["a"]
    rig.step(0.01)
    assert rig.last[1] == "job"
    assert rig.display.wakes == 1
    rig.buttons.waiting = ["a"]
    rig.step(0.01)
    assert rig.last[1] == "how"
    rig.buttons.waiting = ["b"]
    rig.step(0.01)
    assert rig.last[1] == "now"


def test_a_state_that_matters_for_safety_takes_the_screen_over() -> None:
    rig = Rig()
    rig.buttons.waiting = ["a"]
    rig.step()
    assert rig.last[1] == "job"
    rig.status = StationStatus(mode=StationMode.ARMED, message="Tap.")
    rig.step(0.3)
    assert rig.last[1] == "now"
    rig.buttons.waiting = ["a"]
    rig.step(0.3)
    assert rig.last[1] == "now"


def test_the_backlight_stays_lit_while_the_pedal_is_live_or_the_laser_fires() -> None:
    """Added 2026-11-18, when the screen became the station's only indicator: it never dims
    then, whatever its idle timeout. The display is told once each time that changes."""

    class LitDisplay(RecordingDisplay):
        def __init__(self) -> None:
            super().__init__()
            self.lit: list[bool] = []

        def stay_lit(self, lit: bool) -> None:
            self.lit.append(lit)

    display = LitDisplay()
    rig = Rig(display=display)
    rig.step()
    assert display.lit == [False]
    for live in (
        StationMode.ARMED,
        StationMode.PREVIEW,
        StationMode.HOLDING,
        StationMode.RELEASING,
        StationMode.MARKING,
    ):
        rig.status = StationStatus(mode=live, message="")
        rig.step(0.05)
    assert display.lit == [False, True]
    rig.status = StationStatus(mode=StationMode.NOT_ARMED, message="", last_outcome=Outcome.DONE)
    rig.step(0.05)
    assert display.lit == [False, True, False]


# --------------------------------------- which page: the gate's, not the supervisor's (2026-11-18)

DIGEST = "d" * 64
LATE_S = 0.5


def snap(
    gate: GateState,
    *,
    heartbeat: float = 100.0,
    deadline: float | None = None,
    **fields: Any,
) -> LoopSnapshot:
    values: dict[str, Any] = {
        "heartbeat": heartbeat,
        "gate_state": gate,
        "fault_kind": None,
        "job_digest": DIGEST,
        "deadline": deadline,
        "seconds_left": None,
        "link_mode": LinkMode.IDLE,
        "progress": None,
        "warmup_left_s": 0.0,
        "stopped": False,
    }
    values.update(fields)
    return LoopSnapshot(**values)


def says(mode: StationMode, **fields: Any) -> StationStatus:
    return StationStatus(mode=mode, message="The supervisor's sentence.", **fields)


RECORDED = HoldAnswer(request=7, job_digest=DIGEST, ok=True, at=99.0)


def page_of(
    status: StationStatus,
    snapshot: LoopSnapshot | None,
    *,
    answer: HoldAnswer | None = RECORDED,
    latest: int | None = 7,
    now: float = 100.05,
) -> object:
    return screen_page(Live(status, snapshot, answer, latest, now), late_s=LATE_S)


def test_the_hold_s_page_is_the_gate_s_while_the_supervisor_lags() -> None:
    """The review's finding: a pass waiting 3 s on the journal left the status at HOLDING
    while the gate was RELEASING; a lift meant to back out fired under HOLD."""
    lagging = says(StationMode.HOLDING, seconds_left=1.0)
    shown = page_of(lagging, snap(GateState.RELEASING, deadline=102.5))
    assert isinstance(shown, StationStatus)
    assert shown.mode is StationMode.RELEASING
    assert shown.seconds_left == pytest.approx(2.45)
    holding = page_of(says(StationMode.PREVIEW), snap(GateState.HOLDING, deadline=101.0))
    assert isinstance(holding, StationStatus)
    assert holding.mode is StationMode.HOLDING
    assert holding.seconds_left == pytest.approx(0.95)
    for gate in (GateState.STARTING, GateState.ENGRAVING):
        firing = page_of(lagging, snap(gate, progress=0.25))
        assert isinstance(firing, StationStatus)
        assert firing.mode is StationMode.MARKING
        assert firing.progress == 0.25


@pytest.mark.parametrize(
    ("why", "answer", "latest", "heartbeat", "deadline"),
    [
        ("no answer yet", None, 7, 100.0, 102.0),
        ("answered no", HoldAnswer(7, DIGEST, False, 99.0), 7, 100.0, 102.0),
        ("an earlier hold's answer", RECORDED, 8, 100.0, 102.0),
        ("another job's answer", HoldAnswer(7, "e" * 64, True, 99.0), 7, 100.0, 102.0),
        ("not yet taken by the loop", HoldAnswer(7, DIGEST, True, 100.0), 7, 100.0, 102.0),
        ("the window has ended", RECORDED, 7, 100.0, 100.05),
    ],
)
def test_lift_shows_only_when_lifting_starts_the_laser(
    why: str, answer: HoldAnswer | None, latest: int, heartbeat: float, deadline: float
) -> None:
    gate = snap(GateState.RELEASING, heartbeat=heartbeat, deadline=deadline)
    assert page_of(says(StationMode.RELEASING), gate, answer=answer, latest=latest) == WAIT, why
    recorded = page_of(says(StationMode.RELEASING), snap(GateState.RELEASING, deadline=102.0))
    assert isinstance(recorded, StationStatus)
    assert recorded.mode is StationMode.RELEASING


def test_a_late_snapshot_while_the_pedal_is_live_shows_wait() -> None:
    late = 100.0 + LATE_S + 0.01
    for gate in (GateState.ARMED, GateState.PREVIEW, GateState.HOLDING, GateState.ENGRAVING):
        assert page_of(says(StationMode.ARMED), snap(gate, deadline=200.0), now=late) == WAIT
    # The supervisor says a hold is on, the gate's last word was calm: still WAIT.
    assert page_of(says(StationMode.HOLDING), snap(GateState.IDLE), now=late) == WAIT
    # Calm on both sides: the supervisor's page, late or not.
    calm_status = says(StationMode.LASER_OFF)
    assert page_of(calm_status, snap(GateState.OFFLINE), now=late) is calm_status


def test_a_supervisor_behind_the_gate_never_picks_a_gesture_page() -> None:
    for gate in (GateState.IDLE, GateState.SPENT, GateState.FAULT, GateState.OFFLINE):
        for mode in (StationMode.HOLDING, StationMode.RELEASING):
            assert page_of(says(mode), snap(gate)) == WAIT
        for mode in (StationMode.ARMED, StationMode.PREVIEW, StationMode.MARKING):
            assert page_of(says(mode), snap(gate)) == BEHIND
    agreeing = says(StationMode.NOT_ARMED, last_outcome=Outcome.DONE)
    assert page_of(agreeing, snap(GateState.SPENT)) is agreeing
    # A view with no laser loop (the journal failed at start) shows the status as it is.
    fault = says(StationMode.FAULT, problem=Problem.STATION_ERROR)
    assert page_of(fault, None) is fault
    assert page_of(says(StationMode.ARMED), None) == WAIT


def test_the_live_pedal_s_own_state_comes_from_the_gate() -> None:
    gate = snap(GateState.ARMED, deadline=340.0, warmup_left_s=12.0, pedal_trusted=False)
    shown = page_of(says(StationMode.LASER_OFF), gate)
    assert isinstance(shown, StationStatus)
    assert shown.mode is StationMode.ARMED
    assert shown.warming_up
    assert shown.pedal_ignored
    assert shown.message == ""  # the supervisor's sentence is for another mode
    noticed = says(StationMode.PREVIEW, notice="Held too long: lift, then hold again.")
    shown = page_of(noticed, snap(GateState.PREVIEW, deadline=160.0, pedal_reads_slow=True))
    assert isinstance(shown, StationStatus)
    assert shown.notice == "Held too long: lift, then hold again."
    assert shown.pedal_read_slowly


def wait_rig() -> tuple[Rig, dict[str, object]]:
    """A feeder whose decision the test sets by hand."""
    decided: dict[str, object] = {"page": None}
    rig = Rig(
        decide=lambda status: decided["page"] or status,
        wait=lambda: ("wait",),
    )
    return rig, decided


def test_wait_takes_the_screen_over_and_keeps_it_lit() -> None:
    rig, decided = wait_rig()
    lit: list[bool] = []
    rig.display.stay_lit = lit.append  # type: ignore[attr-defined]
    rig.buttons.waiting = ["a"]
    rig.step()
    assert rig.last[1] == "job"
    decided["page"] = WAIT
    rig.step(0.05)
    assert rig.last == ("wait",)
    assert lit[-1] is True
    rig.buttons.waiting = ["a"]
    rig.step(0.05)
    assert rig.last == ("wait",)  # presses change nothing while it shows
    decided["page"] = None
    rig.step(0.05)
    assert rig.last[1] == "now"


def test_behind_keeps_an_engraving_a_moment_then_shows_wait() -> None:
    rig, decided = wait_rig()
    rig.status = StationStatus(mode=StationMode.MARKING, message="Engraving.", progress=0.9)
    rig.step()
    assert rig.last[2] is StationMode.MARKING
    decided["page"] = BEHIND
    rig.step(0.05)
    rig.step(CATCH_UP_S - 0.1)
    assert rig.last[2] is StationMode.MARKING  # kept: the supervisor is catching up
    rig.step(0.2)
    assert rig.last == ("wait",)


def test_behind_after_a_hold_or_a_lift_shows_wait_at_once() -> None:
    for mode in (StationMode.HOLDING, StationMode.RELEASING):
        rig, decided = wait_rig()
        rig.status = StationStatus(mode=mode, message="", seconds_left=1.0)
        rig.step()
        assert rig.last[2] is mode
        decided["page"] = BEHIND
        rig.step(0.05)
        assert rig.last == ("wait",), mode


def test_the_feeder_says_whether_it_runs_and_drew_its_last_frame() -> None:
    def bad_render(status: StationStatus, *_args: object) -> object:
        if status.mode is StationMode.ARMED:
            raise RuntimeError("cannot draw")
        return ("page", status.mode)

    rig = Rig(render=bad_render, fault=lambda: "screen fault")
    assert not rig.feeder.healthy  # nothing drawn yet
    rig.step()
    assert rig.feeder.healthy
    rig.status = StationStatus(mode=StationMode.ARMED, message="Tap.")
    rig.step(0.05)
    assert rig.last == "screen fault"
    assert not rig.feeder.healthy
    rig.status = calm()
    rig.step(0.05)
    assert rig.feeder.healthy
    rig.clock.now += FEEDER_ALIVE_S + 0.1  # it stopped stepping
    assert not rig.feeder.healthy


def test_a_page_that_cannot_be_decided_shows_wait_and_is_not_healthy() -> None:
    """Never the last page left up, perhaps a HOLD, while the decision fails."""
    broken = [False]

    def decide(status: StationStatus) -> StationStatus:
        if broken[0]:
            raise RuntimeError("cannot decide")
        return status

    rig = Rig(decide=decide)
    rig.status = StationStatus(mode=StationMode.HOLDING, message="", seconds_left=1.0)
    rig.step()
    assert rig.last[2] is StationMode.HOLDING
    assert rig.feeder.healthy
    broken[0] = True
    rig.step(0.05)
    assert rig.last == WAIT
    assert not rig.feeder.healthy
    broken[0] = False
    rig.step(0.05)
    assert rig.feeder.healthy


def test_a_feeder_whose_step_fails_is_not_healthy() -> None:
    broken = [False]
    stop = threading.Event()

    def status() -> StationStatus:
        if broken[0]:
            stop.set()
            raise RuntimeError("the status cannot be read")
        return calm()

    rig = Rig(status=status)
    rig.step()
    assert rig.feeder.healthy
    broken[0] = True
    rig.feeder.run_until(stop)  # one step that fails, then stops
    assert not rig.feeder.healthy


def test_the_service_s_own_screen_thread_decides_from_the_gate(tmp_path: Path) -> None:
    """Through the service's wiring (``screen_thread``, ``screen_feeder`` with the view): the
    supervisor still says HOLDING, the gate is in RELEASING with nothing recorded. The panel
    is given the WAIT page, never HOLD or LIFT."""
    config = make_config(tmp_path, display_kind="st7789")

    class Lagging:
        status = StationStatus(mode=StationMode.HOLDING, message="Keep holding: 1 s")
        ready_plan = None
        hold_answer = None
        loop_snapshot = snap(GateState.RELEASING, heartbeat=500.0, deadline=503.0)

    requests = JournalRequests(queue.Queue())
    requests.latest = 3
    view = StationView()
    view.attach(Lagging(), requests=requests, clock=lambda: 500.05)  # type: ignore[arg-type]
    display = SizedDisplay()
    screen = screen_thread(config, lambda _config: (display, NoButtons()), view)
    assert screen is not None
    screen.start()
    try:
        wait_for(lambda: len(display.frames) >= 1, 5.0)
    finally:
        screen.stop()
    expected = ui.render_wait_frame((240, 135))
    assert list(display.frames[0].getdata()) == list(expected.getdata())


def test_the_screen_thread_is_healthy_only_with_a_working_feeder_and_panel() -> None:
    class Feeder:
        healthy = True

        def run_until(self, stop: threading.Event) -> None:
            stop.wait(10)

    display = SizedDisplay()
    feeder = Feeder()
    screen = ScreenThread(make=lambda: (display, NoButtons()), feeder=lambda d, b: feeder)
    assert not screen.healthy()  # not built yet
    screen.start()
    try:
        wait_for(screen.built.is_set, 5.0)
        wait_for(screen.healthy, 5.0)
        feeder.healthy = False
        assert not screen.healthy()
        feeder.healthy = True
        display.healthy = False
        assert not screen.healthy()
        display.healthy = True
        display.showing = False  # type: ignore[attr-defined]
        assert not screen.healthy()
    finally:
        screen.stop()
    assert not screen.healthy()  # closed


# ------------------------------- the beat: what is on the glass (M1 of the review of 1289113)


class GlassDisplay(RecordingDisplay):
    """A display that says which frame it shows (``on_glass``), as the Mini PiTFT does. While
    ``stuck`` it keeps the frame it has, as when a write to the panel is slow or hangs."""

    def __init__(self) -> None:
        super().__init__()
        self.stuck = False
        self.glass: Any = None

    def show(self, frame: Any) -> None:
        super().show(frame)
        if not self.stuck:
            self.glass = frame

    @property
    def on_glass(self) -> Any:
        return self.glass


def beat_rig(display: RecordingDisplay | None = None) -> tuple[Rig, dict[str, Any]]:
    """A feeder whose decision the test sets: the page, and the heartbeat of the snapshot."""
    decided: dict[str, Any] = {"page": None, "seen": 500.0}
    shown_on = display or RecordingDisplay()
    clock = FakeClock()  # the feeder's own clock, and here the laser loop's too
    rig = Rig(
        display=shown_on,
        decide=lambda status: Decision(decided["page"] or status, decided["seen"]),
        wait=lambda: ("wait",),
        fault=lambda: "screen fault",
        clock=clock,
        loop_clock=clock,
    )
    rig.display, rig.clock = shown_on, clock
    return rig, decided


def releasing() -> StationStatus:
    return StationStatus(mode=StationMode.RELEASING, message="", seconds_left=2.5)


def test_the_beat_says_lift_only_for_this_hold_and_only_for_a_moment() -> None:
    rig, decided = beat_rig()
    shown = rig.clock.now
    later = shown + 0.3  # when the foot comes up
    assert rig.feeder.beat is None
    assert not rig.feeder.shows_lift(500.0, later)
    rig.status = releasing()
    rig.step()
    beat = rig.feeder.beat
    assert beat == ScreenBeat(StationMode.RELEASING, 500.0, shown, shown)
    assert rig.feeder.shows_lift(500.0, later)
    assert rig.feeder.shows_lift(499.0, later)
    assert not rig.feeder.shows_lift(500.01, later)  # decided before this RELEASING
    assert not rig.feeder.shows_lift(500.0, shown - 0.01)  # the foot came up before LIFT
    rig.step(0.05)  # steps without a break keep the time LIFT was first confirmed
    beat = rig.feeder.beat
    assert beat is not None
    assert beat.shown_since == shown
    rig.clock.now += SCREEN_CONFIRM_S + 0.01  # no step since: too old to count
    assert not rig.feeder.shows_lift(500.0, later)
    rig.step()  # a pause that long is a break: LIFT counts only from now
    beat = rig.feeder.beat
    assert beat is not None
    assert beat.shown_since == rig.clock.now
    assert not rig.feeder.shows_lift(500.0, later)
    assert rig.feeder.shows_lift(500.0, rig.clock.now)
    decided["seen"] = None  # a decision with no snapshot never counts
    rig.step(0.05)
    assert not rig.feeder.shows_lift(0.0, later)
    decided["seen"] = 500.0
    decided["page"] = WAIT  # a break: LIFT shown again counts from its return
    rig.step(0.05)
    decided["page"] = None
    rig.step(0.05)
    beat = rig.feeder.beat
    assert beat is not None
    assert beat.shown_since == rig.clock.now
    assert not rig.feeder.shows_lift(500.0, later)


def test_the_beat_is_only_what_the_glass_shows() -> None:
    """LIFT is sent but the panel still shows HOLD: no beat, so a lift would be refused. Once
    the panel takes the frame again (the beat sends it again while lit), LIFT counts."""
    display = GlassDisplay()
    rig, _decided = beat_rig(display)
    rig.status = StationStatus(mode=StationMode.HOLDING, message="", seconds_left=1.0)
    rig.step()
    held = rig.feeder.beat
    assert held is not None
    assert held.page is StationMode.HOLDING
    display.stuck = True
    rig.status = releasing()
    rig.step(0.05)
    assert rig.last[2] is StationMode.RELEASING  # sent
    assert rig.feeder.beat is None
    assert not rig.feeder.shows_lift(500.0, rig.clock.now + 1.0)
    display.stuck = False
    rig.step(SCREEN_BEAT_S + 0.01)  # the same frame again, and now on the glass
    assert rig.feeder.shows_lift(500.0, rig.clock.now)
    assert not rig.feeder.shows_lift(500.0, rig.clock.now - 0.01)
    display.glass = None  # the panel went dark
    rig.step(0.05)
    assert rig.feeder.beat is None


def test_wait_the_test_pattern_and_the_fault_frame_are_never_lift() -> None:
    rig, decided = beat_rig()
    rig.status = releasing()
    decided["page"] = WAIT
    rig.step()
    beat = rig.feeder.beat
    assert beat is not None
    assert beat.page == WAIT
    assert not rig.feeder.shows_lift(0.0, rig.clock.now + 1.0)
    decided["page"] = None
    rig.status = calm()
    rig.feeder.show_test_pattern(5)
    rig.step(0.05)
    assert rig.last[0] == "test pattern"
    assert rig.feeder.beat is None

    def broken(*_args: object) -> object:
        raise RuntimeError("cannot draw")

    rig = Rig(
        render=broken,
        decide=lambda status: Decision(status, 500.0),
        fault=lambda: "screen fault",
    )
    rig.status = releasing()
    rig.step()
    assert rig.last == "screen fault"
    assert rig.feeder.beat is None


def test_a_step_that_raises_shows_the_fault_frame_and_leaves_no_beat() -> None:
    """The thread's own step (``turn``): never the HOLD or LIFT left up, no beat, unhealthy;
    the next step that works draws at once."""
    broken = [False]

    def status() -> StationStatus:
        if broken[0]:
            raise RuntimeError("the status cannot be read")
        return releasing()

    clock = FakeClock()
    rig = Rig(
        status=status,
        decide=lambda s: Decision(s, 500.0),
        fault=lambda: "screen fault",
        clock=clock,
        loop_clock=clock,
    )
    rig.clock = clock
    rig.feeder.turn()
    assert rig.feeder.shows_lift(500.0, clock.now)
    broken[0] = True
    rig.clock.now += 0.05
    rig.feeder.turn()
    assert rig.last == "screen fault"
    assert rig.feeder.beat is None
    assert not rig.feeder.healthy
    broken[0] = False
    rig.clock.now += 0.05  # well inside SCREEN_FAST_S: drawn all the same
    rig.feeder.turn()
    assert rig.last[2] is StationMode.RELEASING
    assert rig.feeder.shows_lift(500.0, clock.now)
    assert not rig.feeder.shows_lift(500.0, clock.now - 0.01)  # LIFT came back just now
    assert rig.feeder.healthy


def test_a_lit_screen_is_sent_its_frame_again_on_the_beat() -> None:
    """While the display is told to stay lit, the frame shown goes to it again at least every
    SCREEN_BEAT_S, the same frame (so the panel draws nothing): a silence of STALE_LIVE_S
    then means the feeder stopped. A calm screen is not sent its frame again."""
    rig = Rig()
    rig.status = StationStatus(mode=StationMode.ARMED, message="Tap.")
    rig.step()
    for _ in range(40):  # 2 s with nothing to change
        rig.step(0.05)
    frames = rig.display.frames
    assert 2 / SCREEN_BEAT_S - 1 <= len(frames) <= 2 / SCREEN_BEAT_S + 2
    assert all(frame is frames[0] for frame in frames)
    calm_rig = Rig()
    for _ in range(40):
        calm_rig.step(0.05)
    assert len(calm_rig.display.frames) == 1
    assert STALE_LIVE_S >= 3 * SCREEN_BEAT_S


def test_a_frame_kept_for_a_lagging_supervisor_is_sent_again_on_the_beat() -> None:
    rig, decided = wait_rig()
    rig.status = StationStatus(mode=StationMode.MARKING, message="Engraving.", progress=0.9)
    rig.step()
    first = rig.last
    decided["page"] = BEHIND
    for _ in range(9):  # 0.45 s, inside CATCH_UP_S
        rig.step(0.05)
    assert rig.display.frames[-1] is first
    assert len(rig.display.frames) >= 2  # sent again while kept


def test_the_screen_thread_answers_the_laser_loop_without_raising() -> None:
    class Feeder:
        healthy = True
        answer: Any = True

        def shows_lift(self, since: float, lifted_at: float) -> Any:
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        def run_until(self, stop: threading.Event) -> None:
            stop.wait(10)

    feeder = Feeder()
    screen = ScreenThread(make=lambda: (SizedDisplay(), NoButtons()), feeder=lambda d, b: feeder)
    assert screen.shows_lift(1.0, 2.0) is False  # not built yet
    screen.start()
    try:
        wait_for(screen.built.is_set, 5.0)
        assert screen.shows_lift(1.0, 2.0) is True
        feeder.answer = RuntimeError("broken")
        assert screen.shows_lift(1.0, 2.0) is False
        feeder.answer = "yes"  # only True counts
        assert screen.shows_lift(1.0, 2.0) is False
    finally:
        screen.stop()


def test_the_holding_screen_blinks() -> None:
    rig = Rig()
    rig.status = StationStatus(mode=StationMode.HOLDING, message="Keep holding.", seconds_left=1.5)
    phases = set()
    for _ in range(8):
        rig.step(SCREEN_FAST_S)
        phases.add(rig.last[3])
    assert phases == {True, False}


def test_the_test_pattern_shows_for_its_seconds_and_lights_a_pressed_letter() -> None:
    rig = Rig()
    rig.step()
    ok, message = rig.feeder.show_test_pattern(10)
    assert ok
    assert "10 s" in message
    rig.step(0.05)
    assert rig.last == ("test pattern", ())
    rig.buttons.waiting = ["b"]
    rig.step(0.05)
    assert rig.last == ("test pattern", ("b",))
    rig.step(9.0)
    assert rig.last[0] == "test pattern"
    rig.step(1.0)
    assert rig.last == ("page", "now", StationMode.LASER_OFF, True)


def test_a_state_that_matters_for_safety_takes_the_screen_back_from_the_test_pattern() -> None:
    rig = Rig()
    rig.feeder.show_test_pattern(600)
    rig.step()
    assert rig.last[0] == "test pattern"
    rig.status = StationStatus(mode=StationMode.NOT_ARMED, message="", problem=Problem.PEDAL)
    rig.step(0.3)
    assert rig.last == ("page", "now", StationMode.NOT_ARMED, True)


def test_without_a_working_screen_the_test_pattern_says_so() -> None:
    rig = Rig(display=ui.NullDisplay())
    ok, message = rig.feeder.show_test_pattern(5)
    assert not ok
    assert "could not be started" in message

    broken = Rig()
    broken.display.healthy = False
    ok, message = broken.feeder.show_test_pattern(5)
    assert ok
    assert "fault" in message


def test_faults_are_logged_once_and_never_raised(caplog: pytest.LogCaptureFixture) -> None:
    def bad_render(*_args: object) -> object:
        raise RuntimeError("cannot draw")

    rig = Rig(render=bad_render, fault=lambda: "screen fault")
    with caplog.at_level(logging.WARNING, logger="laserstation.stationd"):
        for count in range(5):
            rig.status = calm(queue_length=count)
            rig.step(1.0)
    assert len([r for r in caplog.records if r.name == "laserstation.stationd"]) == 1
    # Corrected 2026-11-16 (SCR-2): this said no frame at all was shown, which left the
    # previous picture lit, out of date. The screen says it has a fault instead.
    assert rig.display.frames
    assert set(rig.display.frames) == {"screen fault"}


def test_a_picture_that_cannot_be_drawn_never_leaves_the_old_one_up() -> None:
    def render(status: StationStatus, page: str, blink_on: bool, picture: object) -> object:
        if status.mode is StationMode.ARMED:
            raise RuntimeError("cannot draw")
        return ("page", page, status.mode, blink_on)

    rig = Rig(render=render, fault=lambda: "screen fault")
    rig.step()
    assert rig.last == ("page", "now", StationMode.LASER_OFF, True)
    rig.status = StationStatus(mode=StationMode.ARMED, message="Tap.")
    rig.step(0.05)
    assert rig.last == "screen fault"
    rig.status = calm()
    rig.step(0.05)
    assert rig.last == ("page", "now", StationMode.LASER_OFF, True)


def test_the_station_s_feeder_shows_a_fault_frame_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("cannot draw")

    monkeypatch.setattr(ui, "render_small_frame", broken)
    config = make_config(tmp_path, display_kind="st7789")
    display = SizedDisplay()
    feeder = screen_feeder(config, display, NoButtons(), calm)
    assert feeder is not None
    feeder.step()
    shown = display.frames[-1]
    assert shown.size == (240, 135)
    expected = ui.render_screen_fault((240, 135))
    assert list(shown.getdata()) == list(expected.getdata())


def test_the_jobs_picture_is_drawn_only_while_the_job_page_shows() -> None:
    """Drawing a large engraving costs time in this process: never on the main page, never
    while a state that matters takes the screen over."""
    calls: list[StationStatus] = []

    def picture(status: StationStatus) -> object:
        calls.append(status)
        return "picture"

    rig = Rig(picture=picture)
    for count in range(20):
        rig.status = calm(queue_length=count)
        rig.step(0.3)
    rig.status = StationStatus(mode=StationMode.ARMED, message="Tap.")
    rig.buttons.waiting = ["a"]
    for _ in range(5):
        rig.step(0.3)
    assert calls == []
    rig.status = calm()
    rig.buttons.waiting = ["a"]
    rig.step(0.05)
    assert rig.last[1] == "job"
    assert calls


def test_the_test_pattern_does_not_come_back_after_a_take_over_ends() -> None:
    rig = Rig()
    rig.feeder.show_test_pattern(3600)
    rig.step()
    assert rig.last[0] == "test pattern"
    rig.status = StationStatus(mode=StationMode.ARMED, message="Tap.")
    rig.step(0.3)
    assert rig.last[0] == "page"
    rig.status = StationStatus(
        mode=StationMode.NOT_ARMED, message="Done.", last_outcome=Outcome.DONE
    )
    for _ in range(4):
        rig.step(0.6)
    assert rig.last == ("page", "now", StationMode.NOT_ARMED, True)


def test_the_feeders_thread_starts_and_stops() -> None:
    rig = Rig(clock=time.monotonic)
    rig.feeder.start()
    try:
        wait_for(lambda: len(rig.display.frames) >= 1, 5.0)
    finally:
        started = time.monotonic()
        rig.feeder.stop()
    assert time.monotonic() - started < 1.0


def test_a_display_or_buttons_that_raise_are_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Raising(RecordingDisplay):
        def show(self, frame: Any) -> None:
            raise OSError("gone")

        def wake(self) -> None:
            raise OSError("gone")

    class BadButtons(FakeButtons):
        def poll(self) -> list[str]:
            raise OSError("gone")

    rig = Rig(display=Raising(), buttons=BadButtons())
    with caplog.at_level(logging.WARNING, logger="laserstation.stationd"):
        for count in range(5):
            rig.status = calm(queue_length=count)
            rig.step(1.0)
    messages = [r.getMessage() for r in caplog.records if r.name == "laserstation.stationd"]
    assert len(messages) == 2, messages


def test_no_screen_means_no_feeder(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    assert screen_feeder(config, ui.NullDisplay(), NoButtons(), lambda: None) is None


def test_a_screen_that_could_not_start_gets_no_feeder(tmp_path: Path) -> None:
    """Frames drawn for no panel cost the laser loop CPU for nothing."""
    config = make_config(tmp_path, display_kind="st7789")
    assert screen_feeder(config, ui.NullDisplay(), NoButtons(), lambda: None) is None


def test_a_press_reaches_nothing_but_the_page_and_the_backlight(tmp_path: Path) -> None:
    """The screen's thread holds a view of the station that reads its status and its plan,
    and since 2026-11-18 (after review) the laser loop's snapshot and the hold's journal
    answer, each a frozen object, and nothing else: a press cannot reach a command, the gate,
    the laser loop's controls, the journal or the spool."""
    touched: list[str] = []
    statuses = iter(
        [calm(), StationStatus(mode=StationMode.ARMED, message="Tap.")] * 50 + [calm()] * 1000
    )

    class SpyStation:
        def __getattr__(self, name: str) -> object:
            touched.append(name)
            if name == "status":
                return next(statuses)
            if name in ("ready_plan", "loop_snapshot", "hold_answer"):
                return None
            raise AttributeError(name)

    view = StationView()
    view.attach(SpyStation(), requests=None, clock=time.monotonic)  # type: ignore[arg-type]
    config = make_config(tmp_path, display_kind="st7789")
    display = SizedDisplay()
    buttons = FakeButtons()
    feeder = screen_feeder(config, display, buttons, view.status, view.plan, view=view)
    assert feeder is not None
    for presses in (["a"], ["a"], ["a"], ["a"], ["b"], ["a", "b"], ["a"]) * 20:
        buttons.waiting = presses
        feeder.step()
    feeder.show_test_pattern(5)
    buttons.waiting = ["a"]
    feeder.step()
    assert touched
    assert set(touched) <= {"status", "ready_plan", "loop_snapshot", "hold_answer"}
    assert display.wakes == 7 * 20 + 1
    # Without a station yet, the view has nothing to give.
    assert StationView().status() is None
    assert StationView().plan() is None


class IdleFeeder:
    def run_until(self, stop: threading.Event) -> None:
        stop.wait(10)


def test_the_screen_thread_darkens_the_built_panel_when_asked() -> None:
    display = SizedDisplay()
    closed: list[str] = []
    display.close = lambda: closed.append("display")  # type: ignore[method-assign]
    screen = ScreenThread(make=lambda: (display, NoButtons()), feeder=lambda d, b: IdleFeeder())
    screen.go_dark()  # nothing built yet: nothing to do, no error
    screen.start()
    try:
        wait_for(screen.built.is_set, 5.0)
        screen.go_dark()
    finally:
        screen.stop()
    assert display.dark == 1
    assert closed == ["display"]  # closed once, by its own thread


def test_a_screen_whose_build_fails_is_logged_and_the_test_pattern_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> tuple[object, object]:
        raise OSError("no lgpio")

    screen = ScreenThread(make=broken, feeder=lambda d, b: IdleFeeder())
    with caplog.at_level(logging.ERROR, logger="laserstation.stationd"):
        screen.start()
        wait_for(screen.built.is_set, 5.0)
        screen.stop()
    ok, message = screen.show_test_pattern(5)
    assert not ok
    assert "could not be started" in message
    assert any("could not be started" in r.getMessage() for r in caplog.records)


def test_the_panel_goes_dark_if_its_feeder_falls_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The feeder sends a frame at least every SCREEN_REFRESH_S; the panel is told to switch
    its backlight off after a few of those without one."""
    seen: dict[str, Any] = {}

    class Recorder:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)

    monkeypatch.setattr(ui, "St7789Display", Recorder)
    config = make_config(tmp_path, display_kind="st7789")
    assert isinstance(build_display(config.display), Recorder)
    assert seen["stale_after_s"] == STALE_AFTER_S
    assert 2 * SCREEN_REFRESH_S <= STALE_AFTER_S <= 4 * SCREEN_REFRESH_S
    # M1 (2026-11-18): while it is told to stay lit, a silence of a second is stale.
    # The feeder's beat comes four times in that second, and both are well inside the
    # shortest hold the pedal allows (1 s is its floor; 2 s as shipped).
    assert seen["stale_live_s"] == STALE_LIVE_S
    assert 3 * SCREEN_BEAT_S <= STALE_LIVE_S <= 1.0
    assert SCREEN_CONFIRM_S < 1.0


def test_a_screen_that_cannot_start_is_logged_and_replaced_by_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = make_config(tmp_path, display_kind="st7789")
    with caplog.at_level(logging.ERROR, logger="laserstation.stationd"):
        display = build_display(config.display)  # LASERSTATION_FORBID_SPI=1 in the tests
    assert isinstance(display, ui.NullDisplay)
    assert any("screen could not be started" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------ the whole service, with a panel


def make_config(tmp_path: Path, *, display_kind: str = "none") -> StationConfig:
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        data[key] = str(folder)
    data["indicator"]["kind"] = "none"
    data["display"]["kind"] = display_kind
    data["gate"]["warmup_s"] = 1.0
    config = station_config_from_dict(data, source="test.toml")
    Spool(config.spool_dir).ensure_layout()
    return config


class FakeSpi:
    """A recording SPI bus; the D/C level comes from the mock pin."""

    def __init__(self, dc_level: Callable[[], bool], *, fail: bool = False) -> None:
        self.dc_level = dc_level
        self.fail = fail
        self.writes: list[tuple[bool, bytes]] = []
        self.max_speed_hz = 0
        self.mode = 0
        self.lock = threading.Lock()

    def writebytes2(self, data: Any) -> None:
        if self.fail:
            raise OSError(5, "Input/output error")
        with self.lock:
            self.writes.append((self.dc_level(), bytes(data)))

    def close(self) -> None:
        pass

    def frames(self) -> list[bytes]:
        with self.lock:
            writes = list(self.writes)
        frames: list[bytes] = []
        current: bytearray | None = None
        for is_data, data in writes:
            if not is_data:
                if current is not None:
                    frames.append(bytes(current))
                current = bytearray() if data == bytes([RAMWR]) else None
            elif current is not None:
                current += data
        if current is not None:
            frames.append(bytes(current))
        return frames


def panel(*, fail: bool = False) -> tuple[Callable[[StationConfig], tuple[object, object]], dict]:
    from gpiozero.pins.mock import MockFactory, MockPWMPin  # noqa: PLC0415

    made: dict[str, Any] = {}

    def make(config: StationConfig) -> tuple[object, object]:
        factory = MockFactory(pin_class=MockPWMPin)
        spi = FakeSpi(lambda: bool(factory.pin(25).state), fail=fail)
        settings = dict(vars(config.display.st7789))
        display = ui.St7789Display(**settings, spi=spi, pin_factory=factory, sleep=lambda _s: None)
        made.update(spi=spi, display=display)
        return display, NoButtons()

    return make, made


def run_in_thread(config: StationConfig, **kwargs: Any) -> tuple[threading.Thread, threading.Event]:
    stop = threading.Event()
    thread = threading.Thread(
        target=lambda: run_station(config, stop=stop, **kwargs),
        name="supervisor-under-test",
        daemon=True,
    )
    thread.start()
    return thread, stop


def wait_for(condition: Callable[[], bool], seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the awaited moment never came"
        time.sleep(0.05)


def mode(config: StationConfig) -> str | None:
    import json  # noqa: PLC0415

    try:
        return json.loads(config.status_path.read_text(encoding="ascii")).get("mode")
    except (OSError, ValueError):
        return None


def ask(config: StationConfig, item: commands.Command) -> commands.CommandAnswer:
    store = JobStore(config.journal_path)
    try:
        command_id = commands.send_command(store, item)
    finally:
        store.close()
    answer = commands.wait_for_answer(config.run_dir, command_id, timeout_s=15.0)
    assert answer is not None
    return answer


def test_the_service_feeds_the_panel_from_its_own_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(tmp_path, display_kind="st7789")
    make, made = panel()
    drawn_on: set[str] = set()
    real = ui.render_small_frame

    def spying(*args: Any, **kwargs: Any) -> Any:
        drawn_on.add(threading.current_thread().name)
        return real(*args, **kwargs)

    monkeypatch.setattr(ui, "render_small_frame", spying)
    thread, stop = run_in_thread(config, make_screen=make)
    try:
        wait_for(lambda: mode(config) == "laser_off")
        wait_for(lambda: len(made["spi"].frames()) >= 2)  # cleared, then a page
        answer = ask(config, commands.ScreenTest(seconds=30))
        assert answer.ok, answer.message
        red = b"\xf8\x00" * 20  # a row of the red block
        wait_for(lambda: any(red in frame for frame in made["spi"].frames()))
        assert made["display"].healthy
    finally:
        stop.set()
        thread.join(15)
    assert drawn_on == {"laserstation-screen-feed"}
    # Closed with the service: the panel was blanked last.
    assert made["spi"].frames()[-1] == bytes(240 * 135 * 2)


def test_a_screen_whose_bus_fails_is_logged_once_and_the_station_runs_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = make_config(tmp_path, display_kind="st7789")
    make, made = panel(fail=True)
    with caplog.at_level(logging.WARNING):
        thread, stop = run_in_thread(config, make_screen=make)
        try:
            wait_for(lambda: mode(config) == "laser_off")
            assert ask(config, commands.SimPower(on=True)).ok
            wait_for(lambda: mode(config) == "not_armed")
            answer = ask(config, commands.ScreenTest(seconds=5))
            assert answer.ok
            assert "fault" in answer.message
            assert not made["display"].healthy
            assert thread.is_alive()
        finally:
            stop.set()
            thread.join(15)
    screen = [r for r in caplog.records if r.name == "laserstation.ui.display"]
    assert len([r for r in screen if r.levelno >= logging.WARNING]) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]


def test_the_screen_is_built_on_its_own_thread_and_never_delays_the_station(
    tmp_path: Path,
) -> None:
    """Starting the screen can take seconds on a cold start (lgpio on a stalling SD card):
    the laser loop and the journal never wait for it."""
    config = make_config(tmp_path, display_kind="st7789")
    built_on: list[str] = []
    release = threading.Event()
    display = SizedDisplay()

    def slow_screen(_config: StationConfig) -> tuple[object, object]:
        built_on.append(threading.current_thread().name)
        release.wait(20)
        return display, NoButtons()

    thread, stop = run_in_thread(config, make_screen=slow_screen)
    try:
        wait_for(lambda: mode(config) == "laser_off", 15.0)
        answer = ask(config, commands.ScreenTest(seconds=5))
        assert not answer.ok
        assert "starting" in answer.message
        release.set()
        wait_for(lambda: len(display.frames) >= 1)
        assert ask(config, commands.ScreenTest(seconds=5)).ok
    finally:
        release.set()
        stop.set()
        thread.join(15)
    assert built_on == ["laserstation-screen-feed"]


def test_a_screen_that_could_not_start_refuses_the_test_pattern_politely(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path, display_kind="st7789")
    thread, stop = run_in_thread(config, make_screen=lambda _c: (ui.NullDisplay(), NoButtons()))
    try:
        wait_for(lambda: mode(config) == "laser_off")
        deadline = time.monotonic() + 10
        while True:
            answer = ask(config, commands.ScreenTest(seconds=5))
            if "starting" not in answer.message or time.monotonic() > deadline:
                break
            time.sleep(0.1)
    finally:
        stop.set()
        thread.join(15)
    assert not answer.ok
    assert "could not be started" in answer.message


def test_without_a_screen_the_test_pattern_is_refused_politely(tmp_path: Path) -> None:
    config = make_config(tmp_path, display_kind="none")
    thread, stop = run_in_thread(config)
    try:
        wait_for(lambda: mode(config) == "laser_off")
        answer = ask(config, commands.ScreenTest(seconds=5))
    finally:
        stop.set()
        thread.join(15)
    assert not answer.ok
    assert answer.message == "This station has no screen to test."
