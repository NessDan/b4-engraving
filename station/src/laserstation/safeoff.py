"""``python -m laserstation.safeoff --config PATH``: leaves the laser's controller in its safe
state, then exits. systemd runs it after the station service stops, for whatever reason
(``ExecStopPost`` in ``deploy/laser-station.service``).

- In simulated mode there is no real controller: nothing to do, exit 0.
- In hardware mode before commissioning the station never opened the controller, and nothing
  else may: nothing to do, exit 0.
- With no controller on USB (sysfs, never libusb): nothing to do, exit 0.
- While another process holds the station's lock (``run_dir/stationd.lock``: the station
  service, or a doctor command), that process holds the controller and opening it again
  would cut into its session: nothing is done, exit 0. Otherwise safeoff holds the lock
  itself while it works, so neither can start in the middle of it. (In the normal
  ``ExecStopPost`` path the service has already exited and released the lock.)
- Otherwise the controller is opened through ``SafeLink``, which sends the safe state
  (``StopExecute``, oscillator off, outputs off) before anything else, then closed, which
  sends the exit sequence. Nothing is prepared and no permit can be redeemed, so nothing that
  could emit can be sent. Exit 0, or 1 if that failed.

It finishes within 10 s whatever the controller does: the work runs on a thread of its own,
which is given up after ``WORK_LIMIT_S``.

That work, ``make_safe``, takes the link from a factory. Since 2026-11-18 (after review) the
laser loop uses it too, with its own factory, for its one attempt to switch the oscillator
off after a failed USB transfer (station.md, ``laserloop.py`` step 5).
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from laserstation._files import LOCK_NAME, take_lock  # noqa: F401
from laserstation.config import (
    DEFAULT_STATION_CONFIG,
    StationConfig,
    commissioning_problem,
    load_station_config,
)
from laserstation.errors import ConfigError, ControllerNotFound
from laserstation.laserloop import SYSFS_USB_DEVICES, Redeem, controller_in_sysfs, load_correction
from laserstation.lmc.corfile import CorTable
from laserstation.lmc.link import SafeLink
from laserstation.lmc.transport import MAX_TIMEOUT_MS, Transport, UsbTransport
from laserstation.model import Permit

SAFEOFF_LIMIT_S = 10.0
WORK_LIMIT_S = 8.0
"""The longest the controller is waited for; the rest of the 10 s is for starting up."""
CONFIG_ERROR_EXIT = 2
FAILED_EXIT = 1

_LOG = logging.getLogger("laserstation.safeoff")
"""Named, not ``__name__``: run with ``-m`` this module is ``__main__``."""


def main(argv: Sequence[str] | None = None) -> int:
    started = time.monotonic()
    parser = argparse.ArgumentParser(
        prog="python -m laserstation.safeoff",
        description="Put the laser's controller in its safe state and exit.",
    )
    parser.add_argument(
        "--config", default=DEFAULT_STATION_CONFIG, help="the station's configuration file"
    )
    args = parser.parse_args(argv)
    try:
        config = load_station_config(args.config)
    except ConfigError as error:
        sys.stderr.write(f"{error}\n")
        return CONFIG_ERROR_EXIT
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    timeout_ms = min(config.controller.usb_timeout_ms, MAX_TIMEOUT_MS)
    left = SAFEOFF_LIMIT_S - (time.monotonic() - started) - 1.0
    return safe_off(
        config,
        present=functools.partial(controller_in_sysfs, SYSFS_USB_DEVICES),
        make_transport=lambda: UsbTransport(timeout_ms=timeout_ms),
        limit_s=max(1.0, min(WORK_LIMIT_S, left)),
    )


def safe_off(
    config: StationConfig,
    *,
    present: Callable[[], bool],
    make_transport: Callable[[], Transport],
    limit_s: float = WORK_LIMIT_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Leave the controller in its safe state. Returns the exit code."""
    if config.mode == "simulated":
        _LOG.info("Simulated mode: there is no real controller to make safe.")
        return 0
    if commissioning_problem(config) is not None:
        _LOG.info("The station is not commissioned, so it never opened the controller.")
        return 0
    if not present():
        _LOG.info("No laser controller is on USB, so there is nothing to make safe.")
        return 0
    try:
        with _station_lock(Path(config.run_dir)) as free:
            if not free:
                _LOG.info("The station or a doctor command holds the controller; left alone.")
                return 0
            return _make_safe(config, make_transport, limit_s=limit_s, clock=clock, sleep=sleep)
    except OSError as error:
        _LOG.error("The station's lock could not be checked, so nothing was done: %s", error)
        return FAILED_EXIT


def _make_safe(
    config: StationConfig,
    make_transport: Callable[[], Transport],
    *,
    limit_s: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> int:
    def make_link(redeem: Redeem) -> SafeLink:
        return SafeLink(
            make_transport(),
            config.controller,
            config.field,
            cor=_correction(config),
            redeem=redeem,
            clock=clock,
            sleep=sleep,
        )

    return make_safe(make_link, limit_s=limit_s)


def make_safe(make_link: Callable[[Redeem], SafeLink], *, limit_s: float) -> int:
    """Open a link from ``make_link`` and close it again: the safe state first (the
    oscillator-off first of all), then the exit sequence. The link gets a permit check that
    refuses every permit, and is made, opened and closed on a thread of its own, which is
    given up after ``limit_s`` (it then runs on by itself until its transfers end). Returns
    0 if that worked or the controller has left USB, ``FAILED_EXIT`` otherwise. It writes
    nothing that opening and closing a ``SafeLink`` does not.

    ``safe_off`` gives it a link over a new ``UsbTransport``. Since 2026-11-18 (after
    review) the laser loop calls it too, with its own ``make_link``, for its one attempt
    after a failed transfer that may have left the oscillator on (station.md, step 5)."""
    outcome: dict[str, BaseException] = {}

    def work() -> None:
        try:
            link = make_link(_never)
            try:
                link.open()  # the safe state first, then identify, init, the harmless list
            finally:
                link.close()  # the exit sequence
        except BaseException as error:
            outcome["error"] = error

    thread = threading.Thread(target=work, name="laserstation-safeoff", daemon=True)
    thread.start()
    thread.join(limit_s)
    if thread.is_alive():
        _LOG.error("The controller did not answer within %g s; it was left as it was.", limit_s)
        return FAILED_EXIT
    error = outcome.get("error")
    if isinstance(error, ControllerNotFound):
        _LOG.info("The controller left USB, so there is nothing to make safe.")
        return 0
    if error is not None:
        _LOG.error("The controller could not be made safe: %s", " ".join(str(error).split()))
        return FAILED_EXIT
    _LOG.info("The laser's controller is in its safe state.")
    return 0


@contextlib.contextmanager
def _station_lock(run_dir: Path) -> Iterator[bool]:
    """Hold the station's lock for the block, and say whether it was free: False while
    another process holds it. The same file and kind of lock as ``stationd.take_lock`` and
    ``doctor.hold_station_lock`` (tests hold them together). With no run folder no station or
    doctor command can be running, so it is free and nothing is held. ``OSError`` if the lock
    file cannot be opened."""
    if not run_dir.is_dir():
        yield True
        return
    lock = take_lock(run_dir)
    if lock is None:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


def _correction(config: StationConfig) -> CorTable | None:
    """The configured lens correction, or none if it cannot be read: the safe state does
    not depend on it."""
    try:
        return load_correction(config.field)
    except ConfigError as error:
        _LOG.warning("The lens correction file was not used: %s", error)
        return None


def _never(_permit: Permit, _job_digest: str, _now: float) -> bool:
    """No permit is ever good here."""
    return False


if __name__ == "__main__":
    sys.exit(main())
