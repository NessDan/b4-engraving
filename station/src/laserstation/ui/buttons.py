"""The Mini PiTFT's two buttons, and which page of the small screen they choose.

**The buttons only change what the screen shows.** Button A shows the next page, button B
the main page, and any press wakes the backlight. They send no command, arm nothing, cancel
nothing, and never reach the pedal gate, the laser loop, the journal or the spool: this
module imports none of them (a test checks it). Whether a button should ever become a
control is owner decision.

``TwoButtons`` reads the two buttons through gpiozero (pressed reads low; the board has 10 kΩ
pull-ups, and the Pi's own are switched on as well). gpiozero calls back on its own thread;
the presses wait in a queue that ``poll`` empties without ever blocking. A press counts only
when the button was quiet for ``debounce_s`` before it, so the contact's chatter, on the way
down and on the way up, is one press.

``Pages`` is the page logic, pure: next, back, the main page whenever the station is armed,
showing the red dot, holding, engraving or has a problem, and back to the main page after
``RETURN_AFTER_S`` without a press.
"""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from laserstation.errors import ConfigError
from laserstation.model import StationMode, StationStatus
from laserstation.ui.problems import shown_problem

log = logging.getLogger(__name__)

PAGES = ("now", "job", "how", "wifi", "about")
"""The same pages as ``display.PAGES`` (a test holds the two together)."""
MAIN_PAGE = "now"
WIFI_PAGE = "wifi"
RETURN_AFTER_S = 20.0
DEBOUNCE_S = 0.05
"""A press counts only after this long without any change on its button."""
MAX_WAITING = 50
"""Presses not yet polled beyond this are dropped: a stuck poller never grows the queue."""

_TAKE_OVER = frozenset(
    {
        StationMode.ARMED,
        StationMode.PREVIEW,
        StationMode.HOLDING,
        StationMode.RELEASING,
        StationMode.MARKING,
    }
)


def takes_over(status: StationStatus | None) -> bool:
    """Whether the main page must be shown whatever page was chosen: the pedal is live, the
    laser is about to fire (the hold, and after it the moment to lift the foot) or firing,
    or a problem is shown."""
    if status is None:
        return False
    return status.mode in _TAKE_OVER or shown_problem(status) is not None


class Pages:
    """Which page the small screen shows. Pure: the time is passed in."""

    def __init__(self, *, return_after_s: float = RETURN_AFTER_S) -> None:
        self._return_after_s = return_after_s
        self._page = MAIN_PAGE
        self._pressed_at = -math.inf

    def _auto_wifi(self, status: StationStatus | None, *, hotspot_active: bool) -> bool:
        return (
            hotspot_active
            and status is not None
            and status.mode is StationMode.LASER_OFF
            and status.job is None
        )

    def press(
        self,
        button: str,
        now: float,
        status: StationStatus | None,
        *,
        hotspot_active: bool = False,
    ) -> None:
        """Button "a": the next page (after the last, the first); "b": the main page. While
        a state that matters for safety is shown, a press changes nothing. While idle in Wi-Fi
        setup hotspot mode, "a" steps from the auto-shown "wifi" page to "about", and "b"
        shows "now" for ``return_after_s``."""
        if takes_over(status):
            self._page = MAIN_PAGE
            return
        current = self.page(status, now, hotspot_active=hotspot_active)
        if button == "a":
            self._page = PAGES[(PAGES.index(current) + 1) % len(PAGES)]
        elif button == "b":
            self._page = MAIN_PAGE
        else:
            return
        self._pressed_at = now

    def page(
        self,
        status: StationStatus | None,
        now: float,
        *,
        hotspot_active: bool = False,
    ) -> str:
        if takes_over(status):
            self._page = MAIN_PAGE
            return MAIN_PAGE
        if now - self._pressed_at < self._return_after_s:
            return self._page
        self._page = MAIN_PAGE
        if self._auto_wifi(status, hotspot_active=hotspot_active):
            return WIFI_PAGE
        return MAIN_PAGE


class NoButtons:
    """A station without buttons: never a press."""

    healthy = True

    def poll(self) -> list[str]:
        return []

    def close(self) -> None:
        pass


class TwoButtons:
    """Button A on ``a_pin`` and button B on ``b_pin`` (BCM numbers; GPIO23 and GPIO24 on
    the Mini PiTFT), through gpiozero. ``poll`` returns the presses since the last call, as
    "a" and "b", oldest first; it never blocks. A pin that cannot be claimed raises
    ``ConfigError`` with the other pin freed again. ``clock`` is for tests."""

    def __init__(
        self,
        *,
        a_pin: int = 23,
        b_pin: int = 24,
        pin_factory: Any = None,
        debounce_s: float = DEBOUNCE_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        from gpiozero import Button  # noqa: PLC0415  only on the Pi, only here

        self._clock = clock or time.monotonic
        self._debounce_s = debounce_s
        self._presses: deque[str] = deque(maxlen=MAX_WAITING)
        self._last_edge: dict[str, float] = {}
        self._closed = False
        self._buttons: dict[str, Any] = {}
        for name, pin in (("a", a_pin), ("b", b_pin)):
            try:
                button = Button(pin, pull_up=True, bounce_time=None, pin_factory=pin_factory)
            except Exception as exc:
                self.close()
                raise ConfigError(
                    f"GPIO{pin} for the screen's button {name.upper()} cannot be used."
                ) from exc
            self._last_edge[name] = -math.inf
            button.when_pressed = self._edge_callback(name, pressed=True)
            button.when_released = self._edge_callback(name, pressed=False)
            self._buttons[name] = button

    healthy = True
    """Always True: a button that stopped working only stops changing pages."""

    def _edge_callback(self, name: str, *, pressed: bool) -> Callable[[], None]:
        def edge() -> None:
            try:
                now = self._clock()
                quiet = now - self._last_edge[name] >= self._debounce_s
                self._last_edge[name] = now
                if pressed and quiet and not self._closed:
                    self._presses.append(name)
            except Exception:  # never into gpiozero's thread
                log.debug("A button press could not be read.", exc_info=True)

        return edge

    def poll(self) -> list[str]:
        presses: list[str] = []
        while True:
            try:
                presses.append(self._presses.popleft())
            except IndexError:
                return presses

    def close(self) -> None:
        self._closed = True
        self._presses.clear()
        for button in self._buttons.values():
            try:
                button.close()
            except Exception:
                log.debug("Could not release a button's pin.", exc_info=True)
        self._buttons = {}
