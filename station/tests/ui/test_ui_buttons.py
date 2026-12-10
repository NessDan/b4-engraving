"""The Mini PiTFT's two buttons and the page they choose.

The buttons only ever change what the screen shows. ``TwoButtons`` reads them through
gpiozero (mock pins here) and hands back presses from ``poll``, which never blocks. ``Pages``
is the page logic, pure: next page, back to the main page, the main page taken over by any
state that matters for safety, and back to the main page after 20 s without a press.
"""

from __future__ import annotations

import ast
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from gpiozero.pins.mock import MockFactory

import laserstation.ui.buttons as buttons_module
from laserstation.errors import ConfigError
from laserstation.model import Job, JobState, Outcome, Problem, StationMode, StationStatus
from laserstation.ui.buttons import (
    MAIN_PAGE,
    PAGES,
    RETURN_AFTER_S,
    NoButtons,
    Pages,
    TwoButtons,
    takes_over,
)

A, B = 23, 24


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def factory() -> MockFactory:
    return MockFactory()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def two(factory: MockFactory, clock: FakeClock) -> Iterator[TwoButtons]:
    pair = TwoButtons(a_pin=A, b_pin=B, pin_factory=factory, clock=clock)
    yield pair
    pair.close()


def press(factory: MockFactory, clock: FakeClock, pin: int, hold_s: float = 0.15) -> None:
    factory.pin(pin).drive_low()
    clock.now += hold_s
    factory.pin(pin).drive_high()
    clock.now += 0.3


def job() -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label="NESS",
        order_ref="#1",
        material="gold",
        artwork_sha256="0" * 64,
        state=JobState.READY,
        created_at="2026-11-16T12:00:00Z",
    )


def status(mode: StationMode, **kwargs: object) -> StationStatus:
    return StationStatus(mode=mode, message="", **kwargs)  # type: ignore[arg-type]


CALM = status(StationMode.LASER_OFF, job=job())


# ------------------------------------------------------------------------- the buttons


def test_the_buttons_need_the_pull_ups_and_read_pressed_when_low(
    two: TwoButtons, factory: MockFactory
) -> None:
    assert factory.pin(A).pull == "up"
    assert factory.pin(B).pull == "up"
    assert two.poll() == []


def test_each_press_is_handed_back_once_in_order(
    two: TwoButtons, factory: MockFactory, clock: FakeClock
) -> None:
    press(factory, clock, A)
    press(factory, clock, B)
    press(factory, clock, A)
    assert two.poll() == ["a", "b", "a"]
    assert two.poll() == []


def test_poll_never_blocks(two: TwoButtons) -> None:
    started = time.monotonic()
    for _ in range(1000):
        two.poll()
    assert time.monotonic() - started < 0.5


def test_contact_bounce_on_press_and_release_counts_as_one_press(
    two: TwoButtons, factory: MockFactory, clock: FakeClock
) -> None:
    pin = factory.pin(A)
    # Pressed: the contact chatters for a few milliseconds.
    for _ in range(4):
        pin.drive_low()
        clock.now += 0.002
        pin.drive_high()
        clock.now += 0.001
    pin.drive_low()
    clock.now += 0.2  # held
    # Released: it chatters again.
    for _ in range(4):
        pin.drive_high()
        clock.now += 0.002
        pin.drive_low()
        clock.now += 0.001
    pin.drive_high()
    clock.now += 0.5
    assert two.poll() == ["a"]


def test_two_quick_deliberate_presses_both_count(
    two: TwoButtons, factory: MockFactory, clock: FakeClock
) -> None:
    press(factory, clock, B, hold_s=0.08)
    press(factory, clock, B, hold_s=0.08)
    assert two.poll() == ["b", "b"]


def test_a_pin_that_cannot_be_claimed_is_a_config_error_and_frees_the_other(
    factory: MockFactory, clock: FakeClock
) -> None:
    held = TwoButtons(a_pin=A, b_pin=B, pin_factory=factory, clock=clock)
    try:
        with pytest.raises(ConfigError, match="GPIO"):
            TwoButtons(a_pin=5, b_pin=B, pin_factory=factory, clock=clock)
    finally:
        held.close()
    # GPIO5 was freed again when the second pin failed.
    again = TwoButtons(a_pin=5, b_pin=6, pin_factory=factory, clock=clock)
    again.close()


def test_close_releases_the_pins_and_poll_then_says_nothing(
    factory: MockFactory, clock: FakeClock
) -> None:
    pair = TwoButtons(a_pin=A, b_pin=B, pin_factory=factory, clock=clock)
    press(factory, clock, A)
    pair.close()
    pair.close()
    assert pair.poll() == []
    again = TwoButtons(a_pin=A, b_pin=B, pin_factory=factory, clock=clock)
    again.close()


def test_no_buttons_never_press() -> None:
    none = NoButtons()
    assert none.poll() == []
    none.close()


def test_the_buttons_module_cannot_reach_the_laser() -> None:
    """The buttons only change what the screen shows: the module imports nothing that could
    send a command, arm, cancel, or touch the journal, the spool or the laser."""
    tree = ast.parse(Path(buttons_module.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    allowed = {
        "__future__",
        "collections",
        "collections.abc",
        "logging",
        "math",
        "time",
        "typing",
        "gpiozero",
        "laserstation.errors",
        "laserstation.model",
        "laserstation.ui.problems",
    }
    assert imported <= allowed, imported - allowed


# --------------------------------------------------------------------------- the pages


def test_the_pages_in_order() -> None:
    from laserstation.ui import display  # noqa: PLC0415

    assert PAGES == ("now", "job", "how", "wifi", "about") == display.PAGES
    assert MAIN_PAGE == "now"
    assert RETURN_AFTER_S == 20.0


def test_button_a_goes_to_the_next_page_and_round() -> None:
    pages = Pages()
    seen = [pages.page(CALM, 0.0)]
    for t in range(1, 6):
        pages.press("a", float(t), CALM)
        seen.append(pages.page(CALM, float(t)))
    assert seen == ["now", "job", "how", "wifi", "about", "now"]


def test_button_b_goes_back_to_the_main_page() -> None:
    pages = Pages()
    pages.press("a", 1.0, CALM)
    pages.press("a", 2.0, CALM)
    assert pages.page(CALM, 2.0) == "how"
    pages.press("b", 3.0, CALM)
    assert pages.page(CALM, 3.0) == "now"
    pages.press("b", 4.0, CALM)
    assert pages.page(CALM, 4.0) == "now"


def test_back_to_the_main_page_after_20_s_without_a_press() -> None:
    pages = Pages()
    pages.press("a", 10.0, CALM)
    assert pages.page(CALM, 29.9) == "job"
    assert pages.page(CALM, 30.0) == "now"
    pages.press("a", 31.0, CALM)
    assert pages.page(CALM, 31.0) == "job"


def test_an_unknown_button_does_nothing() -> None:
    pages = Pages()
    pages.press("c", 1.0, CALM)
    assert pages.page(CALM, 1.0) == "now"


TAKE_OVER = {
    "armed": status(StationMode.ARMED, job=job()),
    "red dot": status(StationMode.PREVIEW, job=job()),
    "holding": status(StationMode.HOLDING, job=job()),
    "lift your foot": status(StationMode.RELEASING, job=job()),  # the owner's 2026-11-16 rule
    "engraving": status(StationMode.MARKING, job=job()),
    **{f"problem {p.value}": status(StationMode.NOT_ARMED, problem=p) for p in Problem},
    "fault": status(StationMode.FAULT),
    "not commissioned": status(StationMode.NOT_COMMISSIONED),
    "interrupted": status(StationMode.NOT_ARMED, last_outcome=Outcome.INTERRUPTED),
}
CALM_STATES = {
    "starting": status(StationMode.STARTING),
    "nothing to do": status(StationMode.LASER_OFF),
    "job waiting": CALM,
    "pedal dead": status(StationMode.NOT_ARMED, job=job()),
    "done": status(StationMode.NOT_ARMED, last_outcome=Outcome.DONE),
    "stopped": status(StationMode.NOT_ARMED, last_outcome=Outcome.STOPPED),
}


@pytest.mark.parametrize("name", list(TAKE_OVER))
def test_a_state_that_matters_for_safety_takes_the_screen_over_at_once(name: str) -> None:
    pages = Pages()
    pages.press("a", 1.0, CALM)
    pages.press("a", 2.0, CALM)
    assert pages.page(CALM, 2.0) == "how"
    assert takes_over(TAKE_OVER[name])
    assert pages.page(TAKE_OVER[name], 2.1) == "now"
    # Presses while it lasts change nothing.
    pages.press("a", 2.2, TAKE_OVER[name])
    assert pages.page(TAKE_OVER[name], 2.2) == "now"
    # Afterwards the main page stays until someone presses again.
    assert pages.page(CALM, 2.3) == "now"


@pytest.mark.parametrize("name", list(CALM_STATES))
def test_a_calm_state_leaves_the_page_to_the_buttons(name: str) -> None:
    assert not takes_over(CALM_STATES[name])
    pages = Pages()
    pages.press("a", 1.0, CALM_STATES[name])
    assert pages.page(CALM_STATES[name], 1.0) == "job"


def test_no_status_yet_shows_the_main_page() -> None:
    pages = Pages()
    assert not takes_over(None)
    assert pages.page(None, 0.0) == "now"
    assert pages.page(None, 0.0, hotspot_active=True) == "now"


def test_hotspot_auto_shows_wifi_only_when_idle_with_no_job() -> None:
    idle = status(StationMode.LASER_OFF)
    pages = Pages()
    assert pages.page(idle, 0.0, hotspot_active=False) == "now"
    assert pages.page(idle, 0.0, hotspot_active=True) == "wifi"
    # Waiting job or laser on never auto-shows wifi.
    assert pages.page(CALM, 0.0, hotspot_active=True) == "now"
    assert pages.page(status(StationMode.NOT_ARMED), 0.0, hotspot_active=True) == "now"
    assert pages.page(status(StationMode.STARTING), 0.0, hotspot_active=True) == "now"


def test_buttons_from_auto_shown_wifi_step_cleanly_and_return() -> None:
    idle = status(StationMode.LASER_OFF)
    pages = Pages()
    assert pages.page(idle, 10.0, hotspot_active=True) == "wifi"
    # Button A steps from auto-shown "wifi" to "about", then wraps to "now".
    pages.press("a", 10.0, idle, hotspot_active=True)
    assert pages.page(idle, 10.0, hotspot_active=True) == "about"
    pages.press("a", 11.0, idle, hotspot_active=True)
    assert pages.page(idle, 11.0, hotspot_active=True) == "now"
    # After RETURN_AFTER_S without a press, auto-returns to "wifi".
    assert pages.page(idle, 11.0 + RETURN_AFTER_S - 0.1, hotspot_active=True) == "now"
    assert pages.page(idle, 11.0 + RETURN_AFTER_S, hotspot_active=True) == "wifi"
    # Button B from auto-shown "wifi" lets the operator inspect "now" for RETURN_AFTER_S.
    pages.press("b", 50.0, idle, hotspot_active=True)
    assert pages.page(idle, 50.0, hotspot_active=True) == "now"
    assert pages.page(idle, 50.0 + RETURN_AFTER_S - 0.1, hotspot_active=True) == "now"
    assert pages.page(idle, 50.0 + RETURN_AFTER_S, hotspot_active=True) == "wifi"
    # Unknown button does not disturb auto-shown "wifi".
    pages.press("c", 80.0, idle, hotspot_active=True)
    assert pages.page(idle, 80.0, hotspot_active=True) == "wifi"


@pytest.mark.parametrize("name", list(TAKE_OVER))
def test_take_over_always_beats_hotspot_auto_wifi(name: str) -> None:
    idle = status(StationMode.LASER_OFF)
    pages = Pages()
    assert pages.page(idle, 0.0, hotspot_active=True) == "wifi"
    assert pages.page(TAKE_OVER[name], 1.0, hotspot_active=True) == "now"
    pages.press("a", 1.1, TAKE_OVER[name], hotspot_active=True)
    assert pages.page(TAKE_OVER[name], 1.1, hotspot_active=True) == "now"
