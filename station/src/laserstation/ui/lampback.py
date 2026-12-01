"""``python -m laserstation.ui.lampback --config PATH``: gives the Pi's own green lamp back
its trigger after the station stopped, whatever stopped it. systemd runs it after
``screenoff`` (``ExecStopPost`` in ``deploy/laser-station.service``).

Why: the station drives the lamp with its trigger at "none", and gives the kernel's trigger
back on ``close``. A stop that skips every ``close`` (the watchdog's exit, a crash, a kill by
systemd) left the lamp frozen at its last brightness, perhaps lit as "a job is waiting" or
blinking frozen half-way, and the next start then took that "none" for the lamp's own
trigger. The station keeps the original in its run folder while it holds the lamp
(``indicator.ONBOARD_TRIGGER_RECORD``); this puts it back and forgets it.

It reads only ``run_dir`` and ``[indicator.onboard] led_dir``, and reads them leniently, so
that a configuration the station refused (an old release meeting a new key) still gives the
lamp back. It does nothing when the station kept no trigger. It never touches the laser and
imports nothing that could: the standard library, and ``indicator``, which imports only the
data types. Exit 0; it never raises.
"""

from __future__ import annotations

import argparse
import logging
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

from laserstation.ui.indicator import give_back_onboard_lamp

DEFAULT_STATION_CONFIG = "/etc/laser-station/station.toml"
"""As ``config.DEFAULT_STATION_CONFIG``; not imported, so that nothing else is."""

_LOG = logging.getLogger("laserstation.ui.lampback")
"""Named, not ``__name__``: run with ``-m`` this module is ``__main__``."""


def lamp_places(path: str | Path) -> tuple[str, str] | None:
    """(the lamp's folder, the run folder) from the station's configuration, or None: a file
    that cannot be read as TOML, or either of them missing or not text."""
    try:
        with open(path, "rb") as handle:
            document = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    run_dir = document.get("run_dir")
    indicator = document.get("indicator")
    onboard = indicator.get("onboard") if isinstance(indicator, dict) else None
    led_dir = onboard.get("led_dir") if isinstance(onboard, dict) else None
    if not isinstance(run_dir, str) or not isinstance(led_dir, str) or not run_dir or not led_dir:
        return None
    return led_dir, run_dir


def lamp_back(path: str | Path) -> int:
    """Give the lamp back its kept trigger, if the station kept one. Returns the exit code,
    always 0: a lamp left to the kernel's own trigger is not the station's fault."""
    places = lamp_places(path)
    if places is None:
        _LOG.info("No lamp or run folder in %s: nothing to give back.", path)
        return 0
    led_dir, run_dir = places
    if not give_back_onboard_lamp(led_dir, run_dir):
        _LOG.info("The station kept no trigger for the Pi's lamp: nothing to give back.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m laserstation.ui.lampback",
        description="Give the Pi's own lamp back its trigger after the station stopped.",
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
        return lamp_back(args.config)
    finally:
        root.removeHandler(handler)


if __name__ == "__main__":
    sys.exit(main())
