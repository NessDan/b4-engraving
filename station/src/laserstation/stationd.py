"""The station service: ``python -m laserstation.stationd --config PATH``.

The contract is ``docs/superpowers/specs/contracts/station.md`` ("Services") with
``station-addendum.md`` sections 1 and 9. In order:

1. Take the lock ``run_dir/stationd.lock``. A second copy exits with ``LOCKED_EXIT``.
2. Open the journal and run ``recover_after_restart``. A journal that has disappeared while
   its marker ``state_dir/journal-created`` is still there is never made again: the service
   shows STATION_ERROR ("The job database is missing...") and runs no laser loop.
3. Build everything: the lamps from the configuration, the laser side for the mode (a
   simulated controller on the wall clock; the real one through USB; or, in hardware mode
   before commissioning, nothing that can open the controller at all), the laser loop and
   the supervisor.
4. Start the laser thread and run the supervisor on this thread. A watchdog thread checks
   both: **if either thread dies or its heartbeat is older than 5 s, the laser loop is asked
   to stop, the process waits one second and exits with an error**, so systemd runs
   ``safeoff`` (and ``screenoff``) and starts it again; nothing resumes. Just before that
   exit the screen's backlight is switched off, since the exit skips every ``close``.
5. systemd hears ``READY=1`` once both loops run, ``WATCHDOG=1`` every 2 s while both are
   fresh, and ``STOPPING=1`` on the way out (``sdnotify``).
5a. The screen and its buttons are built and fed by a thread of their own (``ScreenThread``,
   started after the laser loop, running a ``ScreenFeeder``), which reads the supervisor's
   status and, since 2026-11-18, the laser loop's own snapshot through ``StationView``
   (``screen_page`` decides each page from the gate), and never runs inside its pass. A
   screen or button fault is logged once and never stops the station, but a screen that is
   not working arms nothing (``ScreenThread.healthy``, 2026-11-18); the watchdog does not
   watch this thread, but the panel switches its backlight off when no new frame comes
   (``STALE_AFTER_S``; ``STALE_LIVE_S`` while the pedal is live). Since M1 of the review
   of 1289113 the laser loop asks the screen at the lift whether LIFT was on the glass
   when the foot came up (``ScreenThread.shows_lift``), and refuses the start if not.
6. On SIGTERM (SIGINT; on Windows also CTRL_BREAK): the laser loop is asked to stop, which
   runs the exit sequence, and is waited for up to 5 s; then the journal is closed.

Logging goes to standard output, one line per record, for journald.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import inspect
import logging
import math
import os
import queue
import secrets
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import FrameType
from typing import Any

from laserstation import __version__
from laserstation._files import (  # noqa: F401
    LOCK_NAME,
    Lock,
    replace_file,
    take_lock,
    write_atomic,
)
from laserstation.config import (
    DEFAULT_STATION_CONFIG,
    ButtonSettings,
    DisplaySettings,
    IndicatorSettings,
    StationConfig,
    commissioning_problem,
    load_station_config,
)
from laserstation.errors import ConfigError, ControllerNotFound, StoreError
from laserstation.interlock import GateState
from laserstation.jobs.store import JobStore
from laserstation.laserloop import (
    SYSFS_USB_DEVICES,
    LaserLoop,
    LoopSnapshot,
    MakeLink,
    Redeem,
    controller_in_sysfs,
    load_correction,
)
from laserstation.lmc.link import ALL_INPUTS, SafeLink, boot_clock
from laserstation.lmc.simlmc import SimClock, SimLmc, SimOptions
from laserstation.lmc.transport import MAX_TIMEOUT_MS, UsbTransport
from laserstation.model import (
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    Job,
    JobState,
    Outcome,
    Problem,
    StationMode,
    StationStatus,
)
from laserstation.sdnotify import Notifier
from laserstation.spool import Spool, SpoolStatus
from laserstation.station import (
    HoldAnswer,
    JournalRequests,
    Station,
    iso_now,
    journal_requester,
    station_block,
    status_document,
    write_status_file,
)
from laserstation.ui.indicator import (
    FourLampIndicator,
    NullIndicator,
    OnboardLampIndicator,
    RgbLampIndicator,
    frame_for,
)
from laserstation.ui.network import (
    DEFAULT_NETSETUP_STATUS,
    NetworkInfo,
    NetworkStatusReader,
)

HEARTBEAT_LIMIT_S = 5.0
WATCH_EVERY_S = 0.5
WATCHDOG_EVERY_S = 2.0
FAIL_WAIT_S = 1.0
DARK_WAIT_S = 0.5
"""The longest the watchdog waits for the screen to go dark before it ends the process."""
STOP_WAIT_S = 5.0
TICK_WAIT_S = 0.1
STATUS_EVERY_S = 5.0

CONFIG_ERROR_EXIT = 2
FAILED_EXIT = 1
LOCKED_EXIT = 3

SIMULATED_RECORDS_LIMIT = 10_000
"""How many transfers the simulated board keeps in its record (the designer's ruling 6):
a few seconds of polling, about 1 MB. Nothing in simulated mode reads the record."""

JOURNAL_MISSING = "The job database is missing. Do not engrave until someone has looked."
NOT_COMMISSIONED = (
    "The station has not been set up for this laser yet, so it does not open the controller."
)

_LOG = logging.getLogger("laserstation.stationd")
"""Named, not ``__name__``: run with ``-m`` this module is ``__main__``."""

LaserParts = tuple[MakeLink, Callable[[], bool], Callable[[], float], "SimulatedLaser | None"]


# ------------------------------------------------------------------------ main


class OneLineFormatter(logging.Formatter):
    """``LEVEL logger: message`` on one line; a line break is shown as ``\\n``."""

    def __init__(self) -> None:
        super().__init__("%(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace("\r", "\\r").replace("\n", "\\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m laserstation.stationd",
        description="Run the engraving station: the pedal, the laser and the lamps.",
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
    handler.setFormatter(OneLineFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    stop = threading.Event()
    _stop_on_signals(stop)
    _LOG.info("The station started (version %s) in %s mode.", __version__, config.mode)
    code = run_station(config, stop=stop)
    _LOG.info("The station stopped.")
    return code


def _stop_on_signals(stop: threading.Event) -> None:
    """Each stop signal only sets ``stop``: nothing that takes a lock runs in the handler."""

    def ask_to_stop(_signum: int, _frame: FrameType | None) -> None:
        stop.set()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, ask_to_stop)


# ----------------------------------------------------------------- the service


def run_station(
    config: StationConfig,
    *,
    stop: threading.Event,
    notifier: Any = None,
    usb_core: Any = None,
    sysfs_root: str | os.PathLike[str] = SYSFS_USB_DEVICES,
    make_laser: Callable[..., LaserParts] | None = None,
    exit_now: Callable[[int], object] = os._exit,
    make_screen: Callable[[StationConfig], tuple[object, object]] | None = None,
) -> int:
    """The whole service until ``stop`` is set. Returns the exit code. ``make_screen``
    (for tests) gives the display and its buttons instead of the configuration; either way
    they are built on the screen's own thread, after the laser loop has started."""
    notifier = notifier or Notifier()
    try:
        lock = take_lock(config.run_dir)
    except OSError as error:
        _LOG.error("The station's run folder %s cannot be used: %s", config.run_dir, error)
        return FAILED_EXIT
    if lock is None:
        _LOG.error("Another copy of the station is already running.")
        return LOCKED_EXIT
    indicator = build_indicator(config.indicator, config.run_dir)
    make = make_screen or build_screen
    try:
        try:
            store = open_journal(config)
        except StoreError as error:
            return _show_problem(config, str(error), indicator, make, stop, notifier)
        try:
            try:
                recovered = tuple(store.recover_after_restart())
            except StoreError as error:
                # A full disk or a damaged row, with jobs that may have been mid-way: shown,
                # and the service stays up without the laser loop (spool-net-store D1).
                return _show_problem(config, str(error), indicator, make, stop, notifier)
            for job in recovered:
                _LOG.warning("After the restart job %s is %s.", job.id, job.state.value)
            laser = (make_laser or build_laser)(config, usb_core=usb_core, sysfs_root=sysfs_root)
            parts = (indicator, make, stop, notifier, exit_now)
            return _run(config, store, laser, *parts, recovered=recovered)
        finally:
            store.close()
    finally:
        _close_quietly(indicator)
        with contextlib.suppress(OSError):
            config.status_path.unlink()
        lock.release()


def _run(  # noqa: PLR0917
    config: StationConfig,
    store: JobStore,
    laser: LaserParts,
    indicator: object,
    make_screen: Callable[[StationConfig], tuple[object, object]],
    stop: threading.Event,
    notifier: Any,
    exit_now: Callable[[int], object],
    *,
    recovered: Sequence[Job] = (),
) -> int:
    make_link, present, clock, simulator = laser
    from laserstation.jobs.worker import (  # noqa: PLC0415  (numpy and shapely)
        check_artwork,
        prepare_job,
    )

    # The supervisor and the watchdog compare their times with the laser loop's (its
    # heartbeat, the time of a power-on), so they count on the loop's clock: on the Pi that is
    # CLOCK_BOOTTIME, which runs on through a suspend where time.monotonic does not. The
    # simulated laser's clock is the wall clock brought up to date under the simulator's
    # lock; they read that wall clock itself, the same time without the lock.
    watch_clock = clock if simulator is None else simulator.wall
    view = StationView()
    screen = screen_thread(config, make_screen, view)
    inbox: queue.Queue[object] = queue.Queue()
    requests = journal_requester(inbox)
    loop = LaserLoop(
        make_link=make_link,
        present=present,
        pedal=config.pedal,
        gate=config.gate,
        request_journal=requests,
        reports=inbox,
        clock=clock,
        stall_limit_s=config.stall_limit_s,
        # M1: the lift fires only while the screen shows LIFT (None: no screen configured).
        screen_shows_lift=screen.shows_lift if screen is not None else None,
    )
    set_laser_field = (
        simulator.set_field if simulator is not None else getattr(make_link, "set_field", None)
    )
    station = Station(
        config,
        store=store,
        spool=Spool(config.spool_dir),
        loop=loop,
        prepare=prepare_job,
        check_artwork=check_artwork,
        indicator=indicator,
        display=None,  # the screen is fed from its own thread, never from this pass
        inbox=inbox,
        simulator=simulator,
        clock=watch_clock,
        recovered=recovered,
        screen_test=screen.show_test_pattern if screen is not None else None,
        screen_healthy=screen.healthy if screen is not None else None,
        loop_clock=clock,
        set_laser_field=set_laser_field,
    )
    # The screen reads the laser loop's own snapshot on the loop's clock (2026-11-18).
    view.attach(station, requests=requests, clock=clock)
    thread = threading.Thread(target=loop.run, name="laserstation-laser", daemon=True)
    dog = Watchdog(
        loop=loop,
        thread=thread,
        station=station,
        clock=watch_clock,
        exit_now=exit_now,
        before_exit=screen.go_dark if screen is not None else None,
    )
    watcher = threading.Thread(target=dog.run, name="laserstation-watchdog", daemon=True)
    thread.start()
    watcher.start()
    if screen is not None:
        screen.start()  # after the laser loop: a slow screen never delays it
    code = 0
    ready = False
    fed_at = -math.inf
    try:
        while not stop.is_set():
            station.tick()
            if dog.failed is not None:
                code = FAILED_EXIT
                break
            now = watch_clock()
            if loop.snapshot.heartbeat is not None and dog.check() is None:
                if not ready:
                    ready = True
                    notifier.ready()
                    _LOG.info("The station is ready.")
                if now - fed_at >= WATCHDOG_EVERY_S:
                    fed_at = now
                    notifier.watchdog()
            station.wait(TICK_WAIT_S)
    except Exception:
        _LOG.critical(
            "The supervisor stopped because of an error it did not expect.", exc_info=True
        )
        code = FAILED_EXIT
    finally:
        dog.stop()
        notifier.stopping()
        loop.request_stop()
        thread.join(FAIL_WAIT_S if code else STOP_WAIT_S)
        if thread.is_alive():
            _LOG.error("The laser thread did not stop in time.")
            code = FAILED_EXIT
        try:
            station.finish()
        except Exception:
            _LOG.exception("The last reports of the laser could not be recorded.")
        if screen is not None:
            screen.stop()
    return code


def screen_thread(
    config: StationConfig,
    make_screen: Callable[[StationConfig], tuple[object, object]],
    view: StationView,
) -> ScreenThread | None:
    """The screen's thread, not yet started; None when the configuration names no screen.
    It sees the station only through ``view``, and decides each page with ``screen_page``."""
    if config.display.kind == "none":
        return None
    return ScreenThread(
        make=lambda: make_screen(config),
        feeder=lambda display, buttons: screen_feeder(
            config, display, buttons, view.status, view.plan, view=view
        ),
    )


def _show_problem(  # noqa: PLR0917
    config: StationConfig,
    sentence: str,
    indicator: object,
    make_screen: Callable[[StationConfig], tuple[object, object]],
    stop: threading.Event,
    notifier: Any,
) -> int:
    """No usable journal: run no laser loop, show STATION_ERROR and why, until stopped. The
    status goes to ``run_dir/status.json`` and to the spool's status, which the fetcher sends
    to the backend and the phone, each written again every ``STATUS_EVERY_S`` so that it never
    looks stale (spool-net-store D2)."""
    _LOG.critical("%s The laser is not used.", sentence)
    status = StationStatus(
        mode=StationMode.FAULT,
        message=sentence,
        problem=Problem.STATION_ERROR,
        problem_detail=sentence,
    )
    try:
        indicator.show(frame_for(status, config.materials))  # type: ignore[attr-defined]
    except Exception:
        _LOG.exception("The problem could not be shown on the lamps.")
    view = StationView()
    view.attach(_FixedStatus(status), requests=None, clock=time.monotonic)  # no laser loop
    screen = screen_thread(config, make_screen, view)
    if screen is not None:
        screen.start()
    try:
        return _keep_showing(config, status, stop, notifier)
    finally:
        if screen is not None:
            screen.stop()


class _FixedStatus:
    """What ``StationView`` reads, when the station is no more than one status to show."""

    def __init__(self, status: StationStatus) -> None:
        self.status = status
        self.ready_plan = None


def _keep_showing(
    config: StationConfig, status: StationStatus, stop: threading.Event, notifier: Any
) -> int:
    spool = Spool(config.spool_dir)
    have = _have_from_before(spool)
    notifier.ready()
    written_at = fed_at = -math.inf
    while True:
        now = time.monotonic()
        if now - written_at >= STATUS_EVERY_S:
            with contextlib.suppress(OSError):
                document = status_document(
                    status, station_id=config.station_id, written_at=iso_now()
                )
                write_status_file(config.status_path, document)
            with contextlib.suppress(OSError, ValueError):
                spool.write_status(
                    SpoolStatus(
                        station=station_block(status, config.station_id),
                        have=have,
                        written_at=iso_now(),
                    )
                )
            written_at = now
        if now - fed_at >= WATCHDOG_EVERY_S:
            fed_at = now
            notifier.watchdog()
        if stop.wait(TICK_WAIT_S * 5):
            break
    notifier.stopping()
    return 0


def _have_from_before(spool: Spool) -> tuple[tuple[str, int, str], ...]:
    """The ``have`` list of the last status a normal run wrote, carried over unchanged: with
    no journal to read, the station must neither drop jobs from it (the backend would infer
    that they ended) nor add any."""
    try:
        old = spool.read_status()
    except (OSError, ValueError):
        return ()
    return tuple(old.have) if old is not None else ()


# ------------------------------------------------------------------- the watchdog


class Watchdog:
    """Watches the laser thread and the supervisor. If either dies or stalls for 5 s it asks
    the laser loop to stop, waits one second and ends the process with an error, unless the
    supervisor is already ending it.

    Ending the process that way skips every ``close``, so first ``before_exit`` runs (the
    screen's backlight off, so its last picture does not stay lit), for at most
    ``DARK_WAIT_S``; whatever it does, the process ends."""

    def __init__(
        self,
        *,
        loop: LaserLoop,
        thread: threading.Thread,
        station: Station,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        exit_now: Callable[[int], object] = os._exit,
        limit_s: float = HEARTBEAT_LIMIT_S,
        every_s: float = WATCH_EVERY_S,
        grace_s: float = 2 * FAIL_WAIT_S,
        before_exit: Callable[[], object] | None = None,
    ) -> None:
        self._loop = loop
        self._thread = thread
        self._station = station
        self._clock = clock
        self._sleep = sleep
        self._exit_now = exit_now
        self._limit_s = limit_s
        self._every_s = every_s
        self._grace_s = grace_s
        self._before_exit = before_exit
        self._started_at = clock()
        self._done = threading.Event()
        self.failed: str | None = None

    def check(self) -> str | None:
        """Why the station must stop, or None while both loops are alive and moving."""
        now = self._clock()
        if not self._thread.is_alive():
            return "The laser thread has stopped."
        heartbeat = self._loop.snapshot.heartbeat
        since = self._started_at if heartbeat is None else heartbeat
        if now - since > self._limit_s:
            return "The laser thread has not moved for 5 s."
        if now - self._station.heartbeat > self._limit_s:
            return "The supervisor has not moved for 5 s."
        return None

    def run(self) -> None:
        while not self._done.wait(self._every_s):
            reason = self.check()
            if reason is not None:
                self._fail(reason)
                return

    def stop(self) -> None:
        self._done.set()

    def _fail(self, reason: str) -> None:
        self.failed = reason
        _LOG.critical("%s The laser is stopped and the station exits.", reason)
        self._loop.request_stop()
        self._sleep(FAIL_WAIT_S)
        if self._done.wait(self._grace_s):
            return  # the supervisor saw it and is ending the process itself
        self._darken()
        self._exit_now(FAILED_EXIT)

    def _darken(self) -> None:
        before_exit = self._before_exit
        if before_exit is None:
            return

        def run() -> None:
            try:
                before_exit()
            except Exception:
                _LOG.warning("The screen could not be darkened before the exit.", exc_info=True)

        helper = threading.Thread(target=run, name="laserstation-dark", daemon=True)
        helper.start()
        helper.join(DARK_WAIT_S)


# -------------------------------------------------------------------- the journal


def open_journal(config: StationConfig) -> JobStore:
    """Open the journal. A journal that disappeared is never made again: if the marker
    ``state_dir/journal-created`` exists and the journal does not, ``StoreError`` with
    ``JOURNAL_MISSING``. A journal opened without a marker gets one."""
    path, marker = config.journal_path, config.journal_marker_path
    if not path.exists() and marker.exists():
        raise StoreError(JOURNAL_MISSING)
    store = JobStore(path)
    if not marker.exists():
        try:
            _write_text(marker, f"{iso_now()} {path.name}\n")
        except OSError as error:
            store.close()
            raise StoreError(
                "The station could not record that its job database was made."
            ) from error
        _LOG.info("Recorded that the job database %s exists.", path.name)
    return store


def _write_text(path: Path, text: str) -> None:
    write_atomic(path, text.encode("ascii"))


# ---------------------------------------------------------- the lamps and screen


class BrokenLamps:
    """Lamps that could not be started. Never healthy, so nothing arms (addendum 3)."""

    healthy = False

    def show(self, frame: object) -> None:
        pass

    def close(self) -> None:
        pass


def build_indicator(
    settings: IndicatorSettings, run_dir: str | os.PathLike[str] | None = None
) -> object:
    """The indicator the configuration names. Lamps that cannot be started are
    ``BrokenLamps``, so the station shows STATION_ERROR and arms nothing. The Pi's own lamp
    keeps its original trigger in ``run_dir``, so that it is given back after any stop
    (``laserstation.ui.lampback``)."""
    try:
        if settings.kind == "onboard":
            return OnboardLampIndicator(**asdict(settings.onboard), keep_in=run_dir)
        if settings.kind == "four_lamps":
            return FourLampIndicator(**asdict(settings.four_lamps))
        if settings.kind == "rgb":
            return RgbLampIndicator(**asdict(settings.rgb))
    except Exception as error:
        _LOG.error("The lamps could not be started: %s", error)
        return BrokenLamps()
    return NullIndicator()


def build_display(settings: DisplaySettings) -> object:
    """The display the configuration names. A screen that cannot be used is logged and
    replaced by none; since 2026-11-18 it gets no feeder, so the screen is not healthy and
    nothing arms (it is the station's only indicator)."""
    from laserstation.ui.display import (  # noqa: PLC0415  (loads Pillow)
        FramebufferDisplay,
        NullDisplay,
        PngFileDisplay,
        St7789Display,
    )

    try:
        if settings.kind == "png":
            return PngFileDisplay(settings.png_path)
        if settings.kind == "framebuffer":
            return FramebufferDisplay(settings.framebuffer_device)
        if settings.kind == "st7789":
            return St7789Display(
                **asdict(settings.st7789),
                stale_after_s=STALE_AFTER_S,
                stale_live_s=STALE_LIVE_S,
            )
    except Exception as error:
        _LOG.error("The screen could not be started: %s", error)
    return NullDisplay()


def build_buttons(settings: ButtonSettings) -> object:
    """The screen's buttons the configuration names. Buttons that cannot be read are logged
    and replaced by none: they only ever change what the screen shows."""
    from laserstation.ui.buttons import NoButtons, TwoButtons  # noqa: PLC0415

    if settings.kind == "two":
        try:
            return TwoButtons(a_pin=settings.a_pin, b_pin=settings.b_pin)
        except Exception as error:
            _LOG.error("The screen's buttons could not be started: %s", error)
    return NoButtons()


def build_screen(config: StationConfig) -> tuple[object, object]:
    """The display and its buttons, as the configuration names them."""
    return build_display(config.display), build_buttons(config.buttons)


def release_name() -> str:
    """The installed release's name (``deploy.ps1`` writes it to ``VERSION`` beside the
    code), else the package's version."""
    path = Path(__file__).resolve().parents[2] / "VERSION"
    try:
        text = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return __version__
    return text if 0 < len(text) <= 64 and text.isprintable() else __version__


# ------------------------------------------------------------------- the screen's thread

SCREEN_TICK_S = 0.05
"""How often the screen's thread looks at the buttons and the status."""
SCREEN_CALM_S = 0.5
"""At most two frames a second while nothing blinks, counts down or fires."""
SCREEN_FAST_S = 0.25
"""At most four a second while the pedal is live, the laser fires or a time runs down."""
SCREEN_REFRESH_S = 5.0
"""The frame is drawn again at least this often, even when nothing changed."""
STALE_AFTER_S = 3 * SCREEN_REFRESH_S
"""The Mini PiTFT switches its backlight off when no new frame came for this long: its feeder
has stopped, and the last picture may be out of date."""
SCREEN_BEAT_S = 0.25
"""Added 2026-11-18 (M1 of the review of 1289113): while the display is told to stay lit, the
feeder sends the frame shown again at least this often, the same frame when nothing changed."""
STALE_LIVE_S = 4 * SCREEN_BEAT_S
"""Added 2026-11-18 (M1): while the page is a live pedal, the hold, the lift, the engraving or
WAIT, the Mini PiTFT switches its backlight off when no frame came for this long, so a frozen
HOLD goes dark within a second, well inside the shortest hold."""
SCREEN_CONFIRM_S = 0.5
"""Added 2026-11-18 (M1): how long the feeder's last confirmation that LIFT is on the glass counts
(``ScreenFeeder.shows_lift``). Half the shortest hold the pedal allows (1 s), so a LIFT of an
earlier hold can never count."""
PRESS_LIT_S = 1.0
"""How long the test pattern lights a button's letter after a press."""
NETWORK_POLL_S = 2.0
"""How often the screen's thread polls ``/run/laser-netsetup/status.json``."""
_LIVE_MODES = frozenset(
    {
        StationMode.ARMED,
        StationMode.PREVIEW,
        StationMode.HOLDING,
        StationMode.RELEASING,
        StationMode.MARKING,
    }
)

Render = Callable[..., Any]
"""(status, page, blink_on, picture[, network]) -> the frame to show."""


def _render_network_mode(render: Callable[..., Any]) -> str:
    """How ``render`` accepts the optional fifth ``network`` argument: "kw", "pos" or "none"."""
    try:
        sig = inspect.signature(render)
    except (TypeError, ValueError):
        return "none"
    params = list(sig.parameters.values())
    network_param = sig.parameters.get("network")
    if network_param is not None and network_param.kind in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        return "kw"
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 5:
        return "pos"
    return "none"


# ------------------------------------------------- which page: the gate's, not the supervisor's

WAIT = "wait"
"""``screen_page``'s answer for the WAIT page (``ui.render_wait_frame``)."""
BEHIND = "behind"
"""``screen_page``'s answer when the supervisor still says the pedal is live or the laser
fires while the gate has left those states: the feeder keeps a frame the gate drew for a
moment (``CATCH_UP_S``), then shows WAIT."""
CATCH_UP_S = 0.5
"""How long the screen keeps a PEDAL LIVE, RED BOX ON or ENGRAVING the gate drew after the gate
has left it, while the supervisor has not caught up: a few milliseconds at the end of every
job, more while a pass waits on the journal. Then WAIT."""
_GATE_PAGES: dict[GateState, StationMode] = {
    GateState.ARMED: StationMode.ARMED,
    GateState.PREVIEW: StationMode.PREVIEW,
    GateState.HOLDING: StationMode.HOLDING,
    GateState.RELEASING: StationMode.RELEASING,
    GateState.STARTING: StationMode.MARKING,
    GateState.ENGRAVING: StationMode.MARKING,
}
"""The gate's states whose page the gate itself picks: a live pedal, the hold, the lift and
the engraving."""
_PEDAL_LIVE = (StationMode.ARMED, StationMode.PREVIEW)


@dataclass(frozen=True)
class Live:
    """What the screen decides its page from (added 2026-11-18, after review): the
    supervisor's status, and the laser loop's own snapshot with the supervisor's last answer
    to a hold's journal request and the number of the latest request, at ``now`` on the laser
    loop's clock."""

    status: StationStatus | None
    snapshot: LoopSnapshot | None
    answer: HoldAnswer | None
    latest_request: int | None
    now: float


@dataclass(frozen=True)
class Decision:
    """A page decided by ``StationView.decide`` (added 2026-11-18, M1): the page, and the
    heartbeat of the laser loop's snapshot it was decided from (None without one)."""

    page: StationStatus | str | None
    seen: float | None


@dataclass(frozen=True)
class ScreenBeat:
    """What the screen confirms is on the glass (added 2026-11-18, M1 of the review of
    1289113): the page the feeder decided at its last step (a mode, or WAIT), the heartbeat
    of the snapshot it was decided from, the step's time on the feeder's own clock, and
    since when, on the laser loop's clock, that page has been confirmed at every step
    without a break (None without that clock). It exists only while the frame on the
    glass shows the page decided. Replaced whole."""

    page: StationMode | str
    seen: float | None
    at: float
    shown_since: float | None


def screen_page(live: Live, *, late_s: float) -> StationStatus | str | None:
    """The page the screen shows (added 2026-11-18, after review). The supervisor's status is
    refreshed only at the end of a pass and when it answers a hold's record, and a pass may
    wait seconds on the journal while the gate moves on by itself: it said HOLDING for 2.97 s
    while the gate was RELEASING. So the pages of the gesture come from the laser loop's own
    snapshot, never from a gesture mode in that status. Pure: the feeder and the guard tests
    call it.

    - No status yet: None.
    - A snapshot older than ``late_s`` while the gate or the supervisor says the pedal is
      live or the laser fires: ``WAIT``.
    - A fresh snapshot whose gate is ARMED, PREVIEW, HOLDING, RELEASING, STARTING or
      ENGRAVING: the supervisor's status with the gate's mode and the snapshot's live fields
      (``_from_gate``); in RELEASING only while lifting now starts the laser as far as the
      station can tell (``lift_fires``), ``WAIT`` otherwise.
    - The gate's pedal dead while the supervisor still says HOLDING or RELEASING: ``WAIT``;
      while it still says ARMED, PREVIEW or MARKING: ``BEHIND``.
    - Otherwise the supervisor's status as it is.
    """
    status, snapshot = live.status, live.snapshot
    if status is None:
        return None
    says_live = status.mode in _LIVE_MODES
    if snapshot is None or snapshot.heartbeat is None or snapshot.stopped:
        return WAIT if says_live else status
    mode = _GATE_PAGES.get(snapshot.gate_state)
    if live.now - snapshot.heartbeat > late_s:
        return WAIT if (mode is not None or says_live) else status
    if mode is None:
        if not says_live:
            return status
        if status.mode in (StationMode.HOLDING, StationMode.RELEASING):
            return WAIT
        return BEHIND
    if mode is StationMode.RELEASING and not lift_fires(live):
        return WAIT
    return _from_gate(status, snapshot, mode, live.now)


def lift_fires(live: Live) -> bool:
    """Whether lifting the foot now starts the laser, as far as the station can tell: the gate
    is in RELEASING, its release window is still open, and the hold's record was answered yes
    for the latest journal request (an earlier hold of the same job has the same bytes but
    another request) and taken by the laser loop: the snapshot comes from a turn that began
    after the answer was handed over. The gate's last condition, a fresh report from the red
    box (``_preview_seen``), is not in the snapshot."""
    snapshot, answer = live.snapshot, live.answer
    return (
        snapshot is not None
        and snapshot.gate_state is GateState.RELEASING
        and snapshot.deadline is not None
        and live.now < snapshot.deadline
        and answer is not None
        and answer.ok
        and answer.request == live.latest_request
        and answer.job_digest == snapshot.job_digest
        and snapshot.heartbeat is not None
        and snapshot.heartbeat > answer.at
    )


def _from_gate(
    status: StationStatus, snapshot: LoopSnapshot, mode: StationMode, now: float
) -> StationStatus:
    """The supervisor's status with what the gate says now: the mode, the time left, the
    progress, the warm-up and the pedal's state. The job, a problem and the notice of a hold
    that did not engrave stay the supervisor's; its sentence too, while its mode agrees."""
    pedal_live = mode in _PEDAL_LIVE
    marking = mode is StationMode.MARKING
    same = status.mode is mode
    warmup_left = snapshot.warmup_left_s
    if warmup_left is not None and snapshot.heartbeat is not None:
        warmup_left = max(0.0, warmup_left - max(0.0, now - snapshot.heartbeat))
    warming = pedal_live and warmup_left is not None and warmup_left > 0.0
    if marking:
        seconds_left = status.seconds_left if same else None
    elif warming:
        seconds_left = warmup_left
    else:
        seconds_left = None if snapshot.deadline is None else max(0.0, snapshot.deadline - now)
    notice = status.notice if pedal_live and status.mode in _PEDAL_LIVE else ""
    if not warming and notice.startswith("Not yet: the laser is warming up"):
        notice = ""
    return replace(
        status,
        mode=mode,
        message=status.message if same else "",
        laser_connected=snapshot.laser_connected,
        progress=snapshot.progress if marking else None,
        seconds_left=seconds_left,
        warming_up=warming,
        pedal_ignored=pedal_live and snapshot.pedal_trusted is False,
        pedal_read_slowly=pedal_live and snapshot.pedal_reads_slow,
        notice=notice,
    )


class StationView:
    """What the screen's thread may read, and nothing else: the supervisor's status and its
    prepared plan, and since 2026-11-18 (after review) the laser loop's own snapshot, the
    supervisor's last answer to a hold's journal request and the number of the latest request,
    on the laser loop's clock. Each is one reference to a frozen object or a number: a button
    press cannot reach a command, the gate, the laser loop's controls, the journal or the spool
    (a test checks what it touches). Until ``attach`` all are None."""

    def __init__(self) -> None:
        self._station: Any = None
        self._requests: JournalRequests | None = None
        self._clock: Callable[[], float] = time.monotonic

    def attach(
        self,
        station: Station | _FixedStatus,
        *,
        requests: JournalRequests | None,
        clock: Callable[[], float],
    ) -> None:
        """``requests``: the laser loop's ``request_journal`` (None with no laser loop);
        ``clock``: the laser loop's clock, which its snapshot's times count on. Both must be
        given, so the screen's decision cannot be left without them by mistake."""
        self._station = station
        self._requests = requests
        self._clock = clock

    def status(self) -> StationStatus | None:
        station = self._station
        return None if station is None else station.status

    def plan(self) -> CompiledPlan | None:
        station = self._station
        return None if station is None else station.ready_plan

    def live(self, status: StationStatus | None) -> Live:
        """What ``screen_page`` decides from, read now: the snapshot after the status, and
        the time last, so the snapshot is never newer than the time it is judged at."""
        station, requests = self._station, self._requests
        snapshot = None if station is None else getattr(station, "loop_snapshot", None)
        answer = None if station is None else getattr(station, "hold_answer", None)
        latest = None if requests is None else requests.latest
        return Live(status, snapshot, answer, latest, self._clock())

    def page(self, status: StationStatus | None, *, late_s: float) -> StationStatus | str | None:
        return screen_page(self.live(status), late_s=late_s)

    def now(self) -> float:
        """The laser loop's clock, for the screen's beat (M1)."""
        return self._clock()

    def decide(self, status: StationStatus | None, *, late_s: float) -> Decision:
        """``page``, with the heartbeat of the snapshot it was decided from (M1)."""
        live = self.live(status)
        seen = None if live.snapshot is None else live.snapshot.heartbeat
        return Decision(screen_page(live, late_s=late_s), seen)

    def request_button_arm(self) -> None:
        """Forward a physical Button B press to the supervisor's thread-safe re-arm flag."""
        station = self._station
        fn = None if station is None else getattr(station, "request_button_arm", None)
        if callable(fn):
            fn()


FEEDER_ALIVE_S = 1.0
"""A feeder that has not stepped for this long has stopped: its screen is not working
(``ScreenFeeder.healthy``). It steps every ``SCREEN_TICK_S``."""
_MAIN_ONLY = StationStatus(mode=StationMode.ARMED, message="")
"""What the page logic (``ui.buttons.Pages``) is given while WAIT shows: a status that takes
the screen over, so the main page stays and the buttons change nothing."""


_NOT_TOLD = object()
"""What ``getattr`` gives for a display without ``on_glass``: the frame ``show`` last took is
the one on the glass."""
_SENT_KEPT = 4
"""How many of the frames last handed to the display the feeder remembers, to tell which page
the glass shows (``on_glass`` names one of them while the panel catches up)."""


class ScreenFeeder:
    """Feeds the screen from a thread of its own, never from the supervisor's pass.

    Every ``SCREEN_TICK_S`` it reads the buttons (``poll`` never blocks), lets ``Pages``
    choose the page, and reads the station's status (one reference). Since 2026-11-18 (after
    review) ``decide`` turns that status into the page the screen shows (``screen_page``: the
    gesture's pages from the laser loop's own snapshot, WAIT, or BEHIND; a ``Decision`` also
    carries the snapshot's heartbeat); without it the status is shown as it is. It draws a
    frame when something it shows has changed, at most every ``SCREEN_CALM_S``
    (``SCREEN_FAST_S`` while the pedal is live, the laser fires, WAIT shows or a time runs
    down, and at once after a press or for a new mode), and at least every
    ``SCREEN_REFRESH_S``. The display's ``show`` only swaps the frame in.

    WAIT (``wait``'s frame) takes the screen over as a live pedal does. BEHIND keeps the
    PEDAL LIVE, RED BOX ON or ENGRAVING the screen shows for ``CATCH_UP_S`` without a new
    frame, then shows WAIT; after any other frame, WAIT at once.

    A press wakes the backlight (``display.wake`` when there is one). While the pedal is
    live, the hold runs, the laser fires or WAIT shows, the backlight never dims
    (``display.stay_lit``, told when that changes; added 2026-11-18), and since M1 of the
    review of 1289113 the frame shown is sent again at least every ``SCREEN_BEAT_S``, so the
    panel can call a silence of ``STALE_LIVE_S`` a stopped feeder. The buttons only change the
    page; nothing here can send a command. ``show_test_pattern`` puts the test pattern up for
    some seconds; a state that matters for safety takes the screen back from it at once, as
    from any page, and for good: the pattern does not come back after.

    The job's picture (``picture``) is drawn only while the "job" page shows, which no state
    that matters for safety allows. A page that cannot be drawn is replaced by ``fault``'s
    frame ("SCREEN FAULT"), never left showing the previous, perhaps out-of-date, picture;
    since M1 so is the page of a step that raises (``turn``, the step as the thread runs it).
    ``healthy`` says whether the feeder runs and drew its last frame.

    **The beat** (M1): after each step ``beat`` is what the glass is confirmed to show, a
    frozen ``ScreenBeat``, but only when the frame on the glass shows the page this step
    decided: by ``display.on_glass`` where the display has it, otherwise the frame ``show``
    last took. After any other step, or one that raises, there is none. ``shows_lift`` reads
    it for the laser loop, which starts the laser on a lift only if LIFT was on the glass,
    without a break, since before the foot came up.

    Nothing here ever stops the station: an error is logged once and the thread goes on.
    """

    def __init__(
        self,
        *,
        display: Any,
        buttons: Any,
        status: Callable[[], StationStatus | None],
        render: Render,
        test_pattern: Callable[[frozenset[str]], Any],
        picture: Callable[[StationStatus], Any] = lambda _status: None,
        fault: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        decide: Callable[[StationStatus], Decision | StationStatus | str | None] | None = None,
        wait: Callable[[], Any] = lambda: WAIT,
        loop_clock: Callable[[], float] | None = None,
        on_rearm: Callable[[], None] | None = None,
        network_reader: Any = None,
    ) -> None:
        """``loop_clock`` (M1): the laser loop's clock, which stamps since when the beat's
        page has been on the glass; without it no beat can say LIFT was shown in time."""
        from laserstation.ui.buttons import Pages  # noqa: PLC0415

        self._display = display
        self._buttons = buttons
        self._status = status
        self._render = render
        self._render_network = _render_network_mode(render)
        self._test_pattern = test_pattern
        self._picture = picture
        self._fault = fault
        self._clock = clock
        self._decide = decide
        self._wait = wait
        self._loop_clock = loop_clock
        self._on_rearm = on_rearm
        self._network_reader = network_reader
        self._network: NetworkInfo | None = None
        self._network_at = -math.inf
        self._pages = Pages()
        self._test_until = -math.inf
        self._pressed_at: dict[str, float] = {}
        self._key: object = None
        self._headline: object = None
        self._drawn_at = -math.inf
        self._drawn_mode: object = None
        """The mode of the page last drawn, WAIT, or None (the test pattern, a fault)."""
        self._drawn_ok = False
        self._decided_ok = True
        self._stepped_at = -math.inf
        self._behind_since: float | None = None
        self._lit: bool | None = None
        self._sent: deque[tuple[Any, StationMode | str | None]] = deque(maxlen=_SENT_KEPT)
        """The frames ``show`` took, newest last, each with the page it shows: a mode on the
        main page, WAIT, or None (the test pattern, a fault, another page)."""
        self._sent_at = -math.inf
        self._beat: ScreenBeat | None = None
        self._fault_frame_drawn: Any = None
        self._warned: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="laserstation-screen-feed", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(2.0)

    @property
    def healthy(self) -> bool:
        """Whether this feeder runs, its last frame was drawn and taken (not the fault
        frame) and its last page could be decided: it stepped within ``FEEDER_ALIVE_S``."""
        alive = self._clock() - self._stepped_at <= FEEDER_ALIVE_S
        return self._drawn_ok and self._decided_ok and alive

    @property
    def beat(self) -> ScreenBeat | None:
        """What the glass was confirmed to show at the last step (M1); None when it did not
        show the page decided, or the step failed. One reference to a frozen object."""
        return self._beat

    def shows_lift(self, since: float, lifted_at: float) -> bool:
        """For the laser loop at the lift (M1): whether LIFT was on the glass, for the hold
        whose RELEASING began at ``since``, when the foot came up at ``lifted_at`` (both on
        the laser loop's clock). The beat must be LIFT, decided from a snapshot at or after
        ``since``, confirmed without a break since no later than ``lifted_at``, and no
        older than ``SCREEN_CONFIRM_S`` by this feeder's own clock, which stamped it. Never
        raises."""
        beat = self._beat
        try:
            return (
                beat is not None
                and beat.page is StationMode.RELEASING
                and beat.seen is not None
                and beat.seen >= since
                and beat.shown_since is not None
                and beat.shown_since <= lifted_at
                and self._clock() - beat.at <= SCREEN_CONFIRM_S
            )
        except Exception:
            return False

    def show_test_pattern(self, seconds: int) -> tuple[bool, str]:
        """For the ``screen_test`` command; returns at once."""
        from laserstation.ui.display import NullDisplay  # noqa: PLC0415

        if isinstance(self._display, NullDisplay):
            return False, "The screen could not be started, so nothing is shown; see the log."
        self._test_until = self._clock() + seconds
        self._drawn_at = -math.inf  # at once, not at the next calm frame
        if not getattr(self._display, "healthy", True):
            return True, (
                f"The test pattern is sent for {seconds} s, but the screen reports a fault; "
                "see the station's log."
            )
        return True, f"The screen shows its test pattern for {seconds} s."

    def _run(self) -> None:
        self.run_until(self._stop)

    def run_until(self, stop: threading.Event) -> None:
        """Step every ``SCREEN_TICK_S`` until ``stop`` is set. Never raises."""
        while not stop.wait(SCREEN_TICK_S):
            self.turn()

    def turn(self) -> None:
        """One step as the thread runs it (M1): a step that raises shows the fault frame, never
        the page left up, and leaves no beat; the feeder is unhealthy until a step works, and
        that step draws afresh. Never raises."""
        try:
            self.step()
        except Exception:
            self._drawn_ok = False  # what it shows may be out of date: not healthy
            self._drawn_mode = None
            self._key = self._headline = None  # the next step that works draws at once
            self._warn_once("step", "The screen could not be fed; it shows its fault frame.")
            frame = self._fault_frame()
            if frame is not None:
                with contextlib.suppress(Exception):
                    self._send(frame, None, self._clock())

    def step(self) -> None:
        """One pass: buttons, page, a new frame if one is due or the last one again on the
        beat, then the beat. Public for tests; the thread runs ``turn``."""
        beat: ScreenBeat | None = None
        try:
            beat = self._step()
        finally:
            self._beat = beat  # replaced whole, once: None after a step that raised

    def _step(self) -> ScreenBeat | None:
        from laserstation.ui.buttons import MAIN_PAGE, takes_over  # noqa: PLC0415
        from laserstation.ui.indicator import Situation, situation_for  # noqa: PLC0415

        now = self._clock()
        self._stepped_at = now
        status = self._status()
        net = self._poll_network(now)
        hotspot_active = net is not None and getattr(net, "mode", None) == "hotspot"
        seen: float | None = None
        try:
            decided = status if self._decide is None or status is None else self._decide(status)
            if isinstance(decided, Decision):
                decided, seen = decided.page, decided.seen
            shown = decided
            self._decided_ok = True
        except Exception:  # a page it cannot decide is WAIT, never the last one left up
            self._warn_once("decide", "The screen could not decide its page; it shows WAIT.")
            shown, self._decided_ok = WAIT, False
        special = isinstance(shown, str)  # WAIT or BEHIND
        guard = _MAIN_ONLY if special else shown
        presses = self._poll()
        rearm_asked = False
        testing = now < self._test_until
        for press in presses:
            was_main = (
                self._pages.page(guard, now, hotspot_active=hotspot_active) == MAIN_PAGE  # type: ignore[arg-type]
            )
            self._pages.press(press, now, guard, hotspot_active=hotspot_active)  # type: ignore[arg-type]
            self._pressed_at[press] = now
            if (
                press == "b"
                and was_main
                and not testing
                and not special
                and isinstance(guard, StationStatus)
                and guard.mode is StationMode.NOT_ARMED
                and guard.laser_connected
                and guard.problem is None
                and guard.last_outcome is not Outcome.INTERRUPTED
                and guard.job is not None
                and guard.job.state is JobState.READY
            ):
                rearm_asked = True
        if presses:
            self._wake()
        if rearm_asked and self._on_rearm is not None:
            try:
                self._on_rearm()
            except Exception:
                self._warn_once("rearm", "Button B re-arm callback failed.")
        page = self._pages.page(guard, now, hotspot_active=hotspot_active)  # type: ignore[arg-type]
        if status is None or guard is None or isinstance(guard, str):
            return None
        self._keep_lit(guard.mode in _LIVE_MODES)
        if takes_over(guard):
            self._test_until = -math.inf  # taken back for good, not only while it lasts
        if shown != BEHIND:
            self._behind_since = None
        testing = now < self._test_until
        net_key = net if page == "wifi" else None
        kind: StationMode | str | None  # the page this step shows, for the beat
        if testing:
            lit = frozenset(b for b, t in self._pressed_at.items() if now - t < PRESS_LIT_S)
            key: object = ("test pattern", lit)
            draw: Callable[[], Any] = lambda: self._test_pattern(lit)  # noqa: E731
            mode: object = None
            kind = None
        elif shown == BEHIND and self._keep(now):
            self._again(now)  # the frame a moment ago stays, while the supervisor catches up
            return None
        elif isinstance(shown, str):
            key, draw, mode = (WAIT,), self._wait, WAIT
            kind = WAIT
        else:
            holding = situation_for(shown) is Situation.HOLDING
            blink_on = int(now * 2) % 2 == 0 if holding else True
            picture = self._safe_picture(shown) if page == "job" else None
            key = (shown, page, blink_on, id(picture), net_key)
            draw = lambda: self._call_render(shown, page, blink_on, picture, net)  # noqa: E731
            mode = shown.mode
            kind = shown.mode if page == MAIN_PAGE else None
        # A new mode, problem, outcome or page is drawn at once; only what changes within
        # one (a countdown, a number) waits for the next frame.
        if isinstance(shown, str):
            headline: object = (WAIT, page, testing)
            live = True
        else:
            headline = (
                shown.mode,
                shown.problem,
                shown.last_outcome,
                shown.warming_up,
                page,
                testing,
                net_key,
            )
            live = shown.mode in _LIVE_MODES or shown.seconds_left is not None
        gap = SCREEN_FAST_S if live else SCREEN_CALM_S
        if presses or headline != self._headline:
            gap = 0.0
        age = now - self._drawn_at
        if age >= gap and (key != self._key or age >= SCREEN_REFRESH_S):
            self._new_frame(now, key, headline, draw, mode=mode, kind=kind)
        else:
            self._again(now)
        return self._confirmed(kind, seen, now)

    def _new_frame(
        self,
        now: float,
        key: object,
        headline: object,
        draw: Callable[[], Any],
        *,
        mode: object,
        kind: StationMode | str | None,
    ) -> None:
        self._key, self._headline, self._drawn_at = key, headline, now
        try:
            frame = draw()
            drawn = True
        except Exception:
            self._warn_once(
                "draw", "The screen's picture could not be drawn; it says it has a fault."
            )
            drawn = False
            frame = self._fault_frame()
            if frame is None:
                self._drawn_ok, self._drawn_mode = False, None
                return  # no new frame: the panel goes dark by itself (STALE_AFTER_S)
        self._drawn_mode = mode if drawn else None
        sent = self._send(frame, kind if drawn else None, now)
        self._drawn_ok = drawn and sent

    def _send(self, frame: Any, kind: StationMode | str | None, now: float) -> bool:
        """Hand ``frame`` to the display, and remember it with the page it shows."""
        try:
            self._display.show(frame)
        except Exception:
            self._warn_once("show", "The screen did not take a frame; the station goes on.")
            return False
        if not self._sent or self._sent[-1][0] is not frame:
            self._sent.append((frame, kind))
        self._sent_at = now
        return True

    def _again(self, now: float) -> None:
        """While the display is told to stay lit, the frame shown is sent again at least every
        ``SCREEN_BEAT_S`` (M1): the same frame, so nothing is drawn, but a silence of
        ``STALE_LIVE_S`` then means this feeder has stopped."""
        if not self._lit or not self._sent or now - self._sent_at < SCREEN_BEAT_S:
            return
        frame, kind = self._sent[-1]
        if not self._send(frame, kind, now):
            self._drawn_ok = False

    def _confirmed(
        self, kind: StationMode | str | None, seen: float | None, now: float
    ) -> ScreenBeat | None:
        """The beat (M1): the page this step decided, if the frame on the glass shows it, and
        since when it has been confirmed without a break (read after the glass, so never
        earlier than the truth). A step that confirmed nothing, or a pause of the feeder
        longer than ``SCREEN_CONFIRM_S``, is a break."""
        if kind is None or self._glass_kind() != kind:
            return None
        before = self._beat
        unbroken = (
            before is not None
            and before.page == kind
            and before.shown_since is not None
            and now - before.at <= SCREEN_CONFIRM_S
        )
        if unbroken and before is not None:
            shown_since: float | None = before.shown_since
        else:
            shown_since = self._loop_now()
        return ScreenBeat(kind, seen, now, shown_since)

    def _loop_now(self) -> float | None:
        clock = self._loop_clock
        if clock is None:
            return None
        try:
            return clock()
        except Exception:
            self._warn_once("loop clock", "The screen could not read the laser loop's clock.")
            return None

    def _glass_kind(self) -> StationMode | str | None:
        """The page the frame on the glass shows: the display's ``on_glass`` names one of the
        frames last sent; a display without it shows the frame ``show`` last took."""
        try:
            on_glass = getattr(self._display, "on_glass", _NOT_TOLD)
        except Exception:
            self._warn_once("glass", "The screen could not say what it shows.")
            return None
        if on_glass is _NOT_TOLD:
            return self._sent[-1][1] if self._sent else None
        if on_glass is None:
            return None
        for frame, kind in reversed(self._sent):
            if frame is on_glass:
                return kind
        return None

    def _keep(self, now: float) -> bool:
        """BEHIND: whether the frame shown may stay a moment longer. Only a PEDAL LIVE, RED
        BOX ON or ENGRAVING the gate drew, for ``CATCH_UP_S``; never a HOLD or a LIFT."""
        if self._behind_since is None:
            self._behind_since = now
        kept = (StationMode.ARMED, StationMode.PREVIEW, StationMode.MARKING)
        return now - self._behind_since < CATCH_UP_S and self._drawn_mode in kept

    def _fault_frame(self) -> Any:
        """``fault``'s frame, drawn once and kept: it never changes."""
        if self._fault is None:
            return None
        if self._fault_frame_drawn is None:
            try:
                self._fault_frame_drawn = self._fault()
            except Exception:
                self._warn_once("fault", "The screen's fault picture could not be drawn either.")
                return None
        return self._fault_frame_drawn

    def _poll(self) -> list[str]:
        try:
            return list(self._buttons.poll())
        except Exception:
            self._warn_once("buttons", "The screen's buttons could not be read.")
            return []

    def _poll_network(self, now: float) -> NetworkInfo | None:
        reader = self._network_reader
        if reader is None:
            return None
        if now - self._network_at < NETWORK_POLL_S:
            return self._network
        self._network_at = now
        try:
            read = getattr(reader, "read", None)
            self._network = read() if callable(read) else reader()
        except Exception:
            self._warn_once("network", "The network status could not be read.")
        return self._network

    def _call_render(
        self,
        status: StationStatus,
        page: str,
        blink_on: bool,
        picture: Any,
        network: NetworkInfo | None,
    ) -> Any:
        if self._render_network == "kw":
            return self._render(status, page, blink_on, picture, network=network)
        if self._render_network == "pos":
            return self._render(status, page, blink_on, picture, network)
        return self._render(status, page, blink_on, picture)

    def _keep_lit(self, lit: bool) -> None:
        """Tell the display, when it changes, whether its backlight must stay lit."""
        if lit == self._lit:
            return
        stay_lit = getattr(self._display, "stay_lit", None)
        self._lit = lit
        if stay_lit is None:
            return
        try:
            stay_lit(lit)
        except Exception:
            self._lit = None  # told again at the next step
            self._warn_once("lit", "The screen could not be told to stay lit.")

    def _wake(self) -> None:
        wake = getattr(self._display, "wake", None)
        if wake is None:
            return
        try:
            wake()
        except Exception:
            self._warn_once("wake", "The screen's backlight could not be woken.")

    def _safe_picture(self, status: StationStatus) -> Any:
        try:
            return self._picture(status)
        except Exception:
            self._warn_once("picture", "The job's picture could not be drawn.")
            return None

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            _LOG.warning(message, exc_info=True)


class JobPictures:
    """The current job's picture for the screen, drawn once for each prepared plan."""

    def __init__(self, plan: Callable[[], CompiledPlan | None], config: StationConfig) -> None:
        self._plan = plan
        self._config = config
        self._key: object = None
        self._picture: Any = None

    def __call__(self, status: StationStatus) -> Any:
        from laserstation.ui.display import render_engraving_picture  # noqa: PLC0415
        from laserstation.ui.indicator import job_lamp  # noqa: PLC0415

        job, plan = status.job, self._plan()
        if job is None or plan is None or (plan.job_id, plan.attempt) != (job.id, job.attempt):
            return None
        key = (plan.job_id, plan.attempt, plan.digest)
        if key != self._key:
            lamp = job_lamp(status, self._config.materials)
            self._picture = render_engraving_picture(plan, self._config.jig, lamp=lamp)
            self._key = key
        return self._picture


def screen_feeder(
    config: StationConfig,
    display: object,
    buttons: object,
    status: Callable[[], StationStatus | None],
    plan: Callable[[], CompiledPlan | None] = lambda: None,
    *,
    view: StationView | None = None,
    netsetup_status: Path = DEFAULT_NETSETUP_STATUS,
) -> ScreenFeeder | None:
    """The feeder for the configured screen, not yet started; None without a screen, or
    when the screen could not be started (frames drawn for no panel would cost the laser
    loop time for nothing). With ``view`` each page is decided by ``screen_page``, a report
    of the laser loop older than twice ``controller.stall_limit_s`` counting as late (the
    loop polls the board at least that often while it is not stalled: the link would stop
    the red box or the engraving otherwise)."""
    from laserstation.ui import display as ui  # noqa: PLC0415  (loads Pillow)

    if config.display.kind == "none" or isinstance(display, ui.NullDisplay):
        return None
    materials = config.materials
    small = config.display.kind == "st7789"
    size = getattr(display, "size", ui.LANDSCAPE_SIZE if small else (480, 320))
    rotation = getattr(display, "rotation", None)
    about = ui.AboutStation(config.station_id, release_name(), config.mode)
    # The hold's, the lift's and the warm-up's full scale on the small screen.
    hold_s = config.pedal.hold_s if config.pedal is not None else ui.HOLD_SECONDS
    release_s = config.gate.release_window_s
    warmup_s = config.gate.warmup_s

    def render(
        status: StationStatus,
        page: str,
        blink_on: bool,
        picture: Any,
        network: NetworkInfo | None = None,
    ) -> Any:
        if small:
            return ui.render_small_frame(
                status,
                page,
                size=size,
                materials=materials,
                blink_on=blink_on,
                thumbnail=picture,
                about=about,
                network=network,
                hold_s=hold_s,
                release_s=release_s,
                warmup_s=warmup_s,
            )
        return ui.render_frame(status, materials=materials, blink_on=blink_on, thumbnail=picture)

    def pattern(lit: frozenset[str]) -> Any:
        return ui.render_test_pattern(size, rotation=rotation if small else None, pressed=lit)

    decide = None
    if view is not None:
        late_s = 2 * config.stall_limit_s

        def decide(status: StationStatus) -> Decision:
            return view.decide(status, late_s=late_s)

    return ScreenFeeder(
        display=display,
        buttons=buttons,
        status=status,
        render=render,
        test_pattern=pattern,
        picture=JobPictures(plan, config),
        fault=lambda: ui.render_screen_fault(size),
        decide=decide,
        wait=lambda: ui.render_wait_frame(size),
        loop_clock=None if view is None else view.now,
        on_rearm=None if view is None else view.request_button_arm,
        network_reader=NetworkStatusReader(netsetup_status),
    )


class ScreenThread:
    """The screen's own thread. It builds the display and its buttons (``make``: seconds on
    a cold start, with lgpio on a stalling SD card), feeds them (``feeder``, a
    ``ScreenFeeder`` or None) until stopped, and closes them on the way out. The station
    starts it after the laser loop, so the screen never delays it; a fault here is logged
    and the station runs on without its screen.

    ``show_test_pattern`` answers the ``screen_test`` command at once, also while the screen
    is still starting or could not be started. ``go_dark`` is for the watchdog, just before
    the process ends without closing anything."""

    def __init__(
        self,
        *,
        make: Callable[[], tuple[object, object]],
        feeder: Callable[[object, object], Any],
    ) -> None:
        self._make = make
        self._feeder_for = feeder
        self._display: object = None
        self._buttons: object = None
        self._feeder: Any = None
        self._lock = threading.Lock()
        self.built = threading.Event()
        """Set once the screen was built, or could not be."""
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="laserstation-screen-feed", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Stop feeding and close the screen (blanked, backlight off); within about 3 s."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(2.0)
        if self._thread.is_alive():
            _LOG.warning("The screen's thread did not stop in time; it is closed from here.")
            self._close()

    def show_test_pattern(self, seconds: int) -> tuple[bool, str]:
        feeder = self._feeder
        if feeder is not None:
            ok, message = feeder.show_test_pattern(seconds)
            return bool(ok), str(message)
        if not self.built.is_set():
            return False, "The screen is still starting; try again in a few seconds."
        return False, "The screen could not be started, so nothing is shown; see the log."

    def go_dark(self) -> None:
        dark = getattr(self._display, "go_dark", None)
        if dark is not None:
            dark()

    def healthy(self) -> bool:
        """Whether the screen shows what the station says, for ``Station(screen_healthy=)``
        (added 2026-11-18, after review: it is the station's only indicator, so a dead or dark
        screen arms nothing). False while it is not built yet, once its feeder has stopped or
        shows the fault frame, while the panel reports a fault or hangs (``healthy``), and once
        it is dark for a fault or for good (``showing``). A backlight dimmed for want of a
        change is not dark. Never raises."""
        feeder, display = self._feeder, self._display
        if feeder is None or display is None:
            return False
        try:
            return (
                bool(feeder.healthy)
                and getattr(display, "healthy", True) is not False
                and getattr(display, "showing", True) is not False
            )
        except Exception:
            return False

    def shows_lift(self, since: float, lifted_at: float) -> bool:
        """For ``LaserLoop(screen_shows_lift=)`` (added 2026-11-18, M1 of the review of
        1289113): whether LIFT was on the glass, for the hold whose RELEASING began at
        ``since``, when the foot came up at ``lifted_at``, on the laser loop's clock
        (``ScreenFeeder.shows_lift``). False while the screen is not built, could not be
        started or has no feeder. Never raises, never blocks."""
        feeder = self._feeder
        if feeder is None:
            return False
        try:
            return feeder.shows_lift(since, lifted_at) is True
        except Exception:
            return False

    def _run(self) -> None:
        try:
            try:
                display, buttons = self._make()
                with self._lock:
                    self._display, self._buttons = display, buttons
                self._feeder = self._feeder_for(display, buttons)
            except Exception:
                _LOG.exception("The screen could not be started; the station runs without it.")
                return
            finally:
                self.built.set()
            if self._feeder is not None:
                self._feeder.run_until(self._stop)
        finally:
            self._close()

    def _close(self) -> None:
        """Close what is built, once: whichever of this thread and ``stop`` comes first."""
        with self._lock:
            display, buttons = self._display, self._buttons
            self._display = self._buttons = None
        if buttons is not None:
            _close_quietly(buttons)
        if display is not None:
            _close_quietly(display)


def _close_quietly(thing: object) -> None:
    try:
        thing.close()  # type: ignore[attr-defined]
    except Exception:
        _LOG.exception("Closing %s failed.", type(thing).__name__)


# ------------------------------------------------------------------ the laser side


def build_laser(
    config: StationConfig,
    *,
    usb_core: Any = None,
    sysfs_root: str | os.PathLike[str] = SYSFS_USB_DEVICES,
) -> LaserParts:
    """``make_link``, ``present``, the clock and the simulated laser (or None) for the
    configured mode. In hardware mode the commissioning rules are checked again here, on the
    configuration itself (``commissioning_problem``), not only by the file loader: while any
    is not met, nothing can open the controller: it is never seen and ``make_link``
    refuses.

    The clock is the one every link of the mode counts on, which the laser loop insists on
    (it refuses a link on another clock before opening it): the simulated laser's own in
    simulated mode, and in hardware mode ``boot_clock``, ``SafeLink``'s default
    (CLOCK_BOOTTIME on Linux, so that a suspended machine is a stall: the owner's ruling 7).
    It was ``time.monotonic`` until the link moved to ``boot_clock``, and then every open of
    the real controller would have been refused."""
    if config.mode == "simulated":
        laser = SimulatedLaser(
            config.controller, config.field, pedal_check_mask=_pedal_check_mask(config)
        )
        return laser.make_link, laser.present, laser.now, laser
    problem = commissioning_problem(config)
    if problem is not None:
        _LOG.warning("The laser's controller is not opened: %s", problem)
        return _refuse_link, _never_present, boot_clock, None
    present = functools.partial(controller_in_sysfs, sysfs_root)
    return usb_link_maker(config, usb_core=usb_core), present, boot_clock, None


def usb_link_maker(config: StationConfig, *, usb_core: Any = None) -> MakeLink:
    """A SafeLink over a new ``UsbTransport`` for each time the controller appears."""

    mask = _pedal_check_mask(config)
    lock = threading.Lock()
    state = {"field": config.field}

    def set_field(new_field: FieldCalibration) -> None:
        with lock:
            state["field"] = new_field

    def make_link(redeem: Redeem) -> SafeLink:
        with lock:
            active_field = state["field"]
        cor = load_correction(active_field)
        timeout_ms = min(config.controller.usb_timeout_ms, MAX_TIMEOUT_MS)
        transport = UsbTransport(timeout_ms=timeout_ms, usb_core=usb_core)
        return SafeLink(
            transport,
            config.controller,
            active_field,
            cor=cor,
            redeem=redeem,
            pedal_check_mask=mask,
        )

    make_link.set_field = set_field  # type: ignore[attr-defined]
    return make_link


def _pedal_check_mask(config: StationConfig) -> int:
    """The input bits the link holds the start's pedal reading to: the pedal monitor's own
    ``check_mask`` (interlock D4), so that the two believe the same readings. Without a
    learned pedal nothing can be started at all, and every bit is checked."""
    return config.pedal.check_mask if config.pedal is not None else ALL_INPUTS


def _refuse_link(_redeem: Redeem) -> SafeLink:
    raise ConfigError(NOT_COMMISSIONED)


def _never_present() -> bool:
    return False


class SimulatedLaser:
    """Simulated mode's laser: a ``SimLmc`` driven by the wall clock, behind the same
    ``SafeLink`` as the real one. ``laserctl sim power`` switches it on (a new board, as at
    power-on) and off (the board leaves USB); ``sim tap`` and ``sim hold`` work its pedal
    input; ``sim render`` draws what it marked. Thread-safe: the laser thread reaches the
    board through its link, the supervisor through these methods, one at a time."""

    TAP_S = 0.2
    RENDER_PX_PER_MM = 8.0

    def __init__(
        self,
        settings: ControllerSettings,
        field: FieldCalibration,
        *,
        wall: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        pedal_check_mask: int = ALL_INPUTS,
    ) -> None:
        """``pedal_check_mask``: given to every link, as for the real laser (interlock D4)."""
        self._pedal_check_mask = pedal_check_mask
        bit, level, idle = (
            settings.pedal_bit,
            settings.pedal_pressed_level,
            settings.idle_input_word,
        )
        if bit is None or level is None or idle is None:
            raise ConfigError("Simulated mode needs the pedal's bit, pressed level and rest word.")
        self._settings = settings
        self._field = field
        self._bit, self._pressed, self._idle = bit, level, idle
        self._wall = wall
        self._real_sleep = sleep
        self._lock = threading.RLock()
        self._clock: SimClock | None = None
        self._sim: SimLmc | None = None
        self._last: SimLmc | None = None
        self._last_now = -math.inf

    # the clock

    @property
    def wall(self) -> Callable[[], float]:
        """The wall clock ``now`` brings the board up to: the same time, read without the
        simulator's lock, for the supervisor and the watchdog to compare with the laser
        loop's times."""
        return self._wall

    def now(self) -> float:
        """The wall clock, with the simulated board brought up to it."""
        with self._lock:
            return self._catch_up()

    def sleep(self, seconds: float) -> None:
        self._real_sleep(seconds)
        self.now()

    def _catch_up(self) -> float:
        """Run the board up to the wall clock. What it returns never goes back, not even by
        a rounding error across a power cycle: the pedal monitor refuses time that does."""
        now = max(self._wall(), self._last_now)
        clock = self._clock
        if clock is not None:
            behind = now - clock.now()
            if behind > 0:
                clock.sleep(behind)
            now = max(now, clock.now())
        self._last_now = now
        return now

    def transfer(self, sim: SimLmc, action: Callable[[], Any]) -> Any:
        """Run one call on the board, brought up to the wall clock first."""
        with self._lock:
            if sim is self._sim:
                self._catch_up()
            return action()

    # what the laser loop uses

    def present(self) -> bool:
        with self._lock:
            return self._sim is not None

    def set_field(self, field: FieldCalibration) -> None:
        """Swap the active lens field used on the next ``SafeLink.open()``."""
        with self._lock:
            self._field = field

    def make_link(self, redeem: Redeem) -> SafeLink:
        with self._lock:
            sim = self._sim
            active_field = self._field
        if sim is None:
            raise ControllerNotFound("No laser controller is on USB.")
        cor = load_correction(active_field)
        transport = _WallClockTransport(self, sim)
        return SafeLink(
            transport,
            self._settings,
            active_field,
            cor=cor,
            redeem=redeem,
            clock=self.now,
            sleep=self.sleep,
            pedal_check_mask=self._pedal_check_mask,
        )

    # what the local commands use

    def power(self, on: bool) -> tuple[bool, str]:
        with self._lock:
            if on and self._sim is not None:
                return True, "The simulated laser is already on."
            if not on and self._sim is None:
                return True, "The simulated laser is already off."
            if on:
                self._clock = SimClock(self._catch_up())
                options = SimOptions(
                    idle_inputs=self._idle,
                    speed_tick_ms=self._settings.speed_tick_ms,
                    records_limit=SIMULATED_RECORDS_LIMIT,
                )
                self._sim = SimLmc(self._clock, options)
                self._last = self._sim
                return True, "The simulated laser is switched on."
            assert self._sim is not None
            self._catch_up()
            self._sim.vanish()
            self._sim = None
            self._clock = None
            return True, "The simulated laser is switched off."

    def tap(self) -> tuple[bool, str]:
        return self._pedal(self.TAP_S, "The simulated pedal was tapped.")

    def hold(self, seconds: float) -> tuple[bool, str]:
        """The pedal pressed for ``seconds`` and then released: since the owner's decision of
        2026-11-16 the release after a completed hold is what engraves, so 2.5 s engraves
        (with the red dot on) and 8 s, past the release window, does not."""
        return self._pedal(
            seconds, f"The simulated pedal is pressed for {seconds:g} s and then released."
        )

    def render(self, path: Path) -> tuple[bool, str]:
        with self._lock:
            sim = self._last
            if sim is None:
                return False, "The simulated laser has never been on, so it has marked nothing."
            if sim is self._sim:
                self._catch_up()
            image = sim.render(self.RENDER_PX_PER_MM, self._field.field_size_mm)
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        try:
            image.save(temporary, format="PNG")
            replace_file(temporary, path)
        except OSError as error:
            _LOG.error("The picture could not be saved: %s", error)
            return False, f"The picture could not be saved at {path}."
        finally:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
        return True, f"What the simulated laser marked is drawn at {path}."

    def _pedal(self, seconds: float, done: str) -> tuple[bool, str]:
        with self._lock:
            sim = self._sim
            if sim is None:
                return False, "The simulated laser is switched off, so its pedal does nothing."
            now = self._catch_up()
            released = 1 - self._pressed
            sim.script_input(self._bit, [(now, self._pressed), (now + seconds, released)])
        return True, done


class _WallClockTransport:
    """A ``SimLmc`` as a transport, brought up to the wall clock before every transfer and
    used under the simulated laser's lock."""

    def __init__(self, laser: SimulatedLaser, sim: SimLmc) -> None:
        self._laser = laser
        self._sim = sim

    @property
    def is_open(self) -> bool:
        return self._sim.is_open

    def open(self) -> None:
        self._laser.transfer(self._sim, self._sim.open)

    def close(self) -> None:
        self._laser.transfer(self._sim, self._sim.close)

    def write(self, data: bytes) -> None:
        self._laser.transfer(self._sim, lambda: self._sim.write(data))

    def read(self) -> bytes:
        reply: bytes = self._laser.transfer(self._sim, self._sim.read)
        return reply


if __name__ == "__main__":
    sys.exit(main())
