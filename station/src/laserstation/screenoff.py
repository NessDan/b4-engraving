"""``python -m laserstation.screenoff --config PATH``: switches the screen's backlight off
after the station stopped, whatever stopped it. systemd runs it after ``safeoff``
(``ExecStopPost`` in ``deploy/laser-station.service``).

Why: a station that ends without closing its screen (the watchdog's exit, a crash, a kill by
systemd) leaves its last picture lit, perhaps "ENGRAVING" or "TAP FOR RED DOT" while nothing
runs. The ST7789 keeps its picture, and the Pi keeps the backlight pin at its last level
(``persist_gpio_outputs``). A clean close does not do better: gpiozero leaves the pin an
input with no pull. So this drives the backlight pin low with Raspberry Pi OS's ``pinctrl``,
which needs no SPI and holds after it exits; the station's next start claims the pin again.

It reads only ``[display] kind`` and ``[display.st7789] backlight_pin``, and reads them
leniently, so that a configuration the station refused (an old release meeting a new table)
still darkens the screen. It does nothing unless the screen is the Mini PiTFT with a
backlight pin. It never touches the laser and imports nothing that could. Exit 0, or 1 if
``pinctrl`` failed; it never raises.
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

DEFAULT_STATION_CONFIG = "/etc/laser-station/station.toml"
"""As ``config.DEFAULT_STATION_CONFIG``; not imported, so that nothing else is."""
PINCTRL_TIMEOUT_S = 5.0
FAILED_EXIT = 1
GPIO_PINS = range(28)
"""The header's GPIO0 to GPIO27, as ``config.GPIO_PINS``."""

_LOG = logging.getLogger("laserstation.screenoff")
"""Named, not ``__name__``: run with ``-m`` this module is ``__main__``."""

_run: Callable[..., Any] = subprocess.run


def backlight_pin(path: str | Path) -> int | None:
    """The Mini PiTFT's backlight pin from the station's configuration, or None: another
    screen, no backlight pin, or a file that cannot be read as TOML."""
    try:
        with open(path, "rb") as handle:
            document = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    display = document.get("display")
    if not isinstance(display, dict) or display.get("kind") != "st7789":
        return None
    panel = display.get("st7789")
    pin = panel.get("backlight_pin") if isinstance(panel, dict) else None
    if type(pin) is not int or pin not in GPIO_PINS:
        return None
    return pin


def screen_off(path: str | Path, *, run: Callable[..., Any] | None = None) -> int:
    """Drive the backlight pin low, if there is one. Returns the exit code."""
    pin = backlight_pin(path)
    if pin is None:
        _LOG.info("No Mini PiTFT backlight in %s: nothing to switch off.", path)
        return 0
    command = ["pinctrl", "set", str(pin), "op", "dl"]
    try:
        done = (run or _run)(
            command, timeout=PINCTRL_TIMEOUT_S, capture_output=True, text=True, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        _LOG.error("The screen's backlight (GPIO%d) could not be switched off: %s", pin, error)
        return FAILED_EXIT
    if done.returncode != 0:
        why = " ".join(str(done.stderr or "").split())[:200]
        _LOG.error("The screen's backlight (GPIO%d) could not be switched off: %s", pin, why)
        return FAILED_EXIT
    _LOG.info("The screen's backlight (GPIO%d) is off.", pin)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m laserstation.screenoff",
        description="Switch the screen's backlight off after the station stopped.",
    )
    parser.add_argument(
        "--config", default=DEFAULT_STATION_CONFIG, help="the station's configuration file"
    )
    args = parser.parse_args(argv)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        return screen_off(args.config)
    finally:
        root.removeHandler(handler)


if __name__ == "__main__":
    sys.exit(main())
