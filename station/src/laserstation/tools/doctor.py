"""The commissioning commands for the real machine: ``laserctl doctor ...``.

The contract is ``docs/superpowers/specs/contracts/station.md`` ("tools/doctor.py") as changed
by ``station-addendum.md`` section 5. The person at the machine follows
``docs/commissioning.md``; each "Claude runs" line there names one of these commands.

What every command that opens the controller does, in order:

1. Refuses, with one sentence, unless the configuration is in hardware mode, names a
   correction file whose SHA-256 still matches (or says ``allow_no_correction = true``), and,
   for a command that moves the mirrors or switches an output, the pedal has been learned.
   It uses only the bits and values in the configuration and never guesses one.
2. Takes the station's lock (``run_dir/stationd.lock``), so it refuses while the station
   service runs, and the service cannot start while it runs.
3. Says in one or two lines what it is about to send.
4. Opens a ``SafeLink`` over a transport wrapped in a ``ByteLog``: every byte in both
   directions goes to ``state_dir/doctor/<time>-<command>.log``. The link is opened before
   the go, because the pedal is read through the controller; opening sends the safe state,
   identify, init with the correction table, and the harmless list.
5. A command that moves the mirrors or switches an output then waits for a tap of the
   pedal, read through the link, as its go; without one it sends nothing more.
6. Sends only through ``SafeLink``'s commissioning helpers and jump-only lists that the
   link itself checks with ``verify_preview``: from IDLE ``red_light``, ``run_jump_list``,
   ``poll``, ``last_mark_time_s`` and ``stop``; and, since 2026-11-20, for a streamed
   trace (``square --stream``, ``run-dry``), ``start_trace``, which puts the link in
   PREVIEW with a job that has no plan, then ``pump``, ``poll``, ``starve_trace`` and
   ``stop``, as the station's laser loop drives a preview. No job is ever prepared here,
   so nothing can be engraved from a trace, and the link's ``redeem`` refuses every
   permit. Nothing here can make the controller emit. A trace (``square``, ``arrow``) is
   the station's own
   preview: a lead-in from the centre, then a loop list that begins and ends on the outline,
   so the dot does not go back to the centre while it traces (since 2026-11-19). The link
   picks which of the two runs; the doctor cannot.
7. Closes the link, which runs the exit sequence.

``usb``, ``cor`` and ``log-summary`` never open the controller.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import itertools
import math
import os
import queue
import statistics
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from laserstation._files import LOCK_NAME, take_lock
from laserstation.config import StationConfig
from laserstation.errors import ConfigError, ControllerError, PlanError, StationError
from laserstation.interlock import PedalConfig, PedalEventKind, PedalMonitor, level_of
from laserstation.jobs.planner import plan_digest
from laserstation.lmc import dialect
from laserstation.lmc import opcodes as op
from laserstation.lmc.compiler import (
    Chunk,
    CompiledJob,
    compile_preview,
    estimate_chunk_seconds,
    job_digest,
)
from laserstation.lmc.corfile import ENTRIES, CorTable, read_cor
from laserstation.lmc.link import LinkMode, SafeLink, Stalled
from laserstation.lmc.packets import (
    COMMAND_BYTES,
    LIST_BYTES,
    REPLY_BYTES,
    STATUS_BUSY,
    STATUS_READY,
    build_packets,
    decode_command,
    decode_reply,
    iter_packet,
)
from laserstation.lmc.transport import PRODUCT_ID, VENDOR_ID, Transport, UsbTransport
from laserstation.lmc.verify import STREAM_CHUNKS, verify_preview
from laserstation.model import (
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    Permit,
    Point,
)
from laserstation.ui.indicator import (
    Blink,
    FourLampIndicator,
    Indicator,
    LampFrame,
    NullIndicator,
    OnboardLampIndicator,
    RgbLampIndicator,
)

LOG_FOLDER = "doctor"
"""The byte logs go to ``state_dir/doctor/``."""
USB_DEVICES = Path("/sys/bus/usb/devices")

SAMPLE_PERIOD_S = 0.05
"""Input reads 20 times a second."""
TAP_POLL_S = 0.01
"""How often the pedal is read while a command waits for its go."""
TAP_TIMEOUT_S = 120.0
WAIT_STEP_S = 0.02
PHASE_EDGE_S = 0.75
"""pedal-learn does not count the first and last 0.75 s of each phase."""

SQUARE_MM = 20.0
ARROW_HEIGHT_MM = 30.0
TRACE_LIST_S = 1.0
"""Each square or arrow list traces its shape for about this long; then the next runs."""
TRACE_POLL_S = 0.01
"""How often a trace reads the status while its list runs. Between two lists the dot waits
on the outline's first point until the next read sees the list ended, so a slow read shows
as a brighter corner (2026-11-19: at the 50 ms of ``SAMPLE_PERIOD_S`` a 5 mm square waited
there 37 ms in every 0.41 s on the simulator; at 10 ms, a few milliseconds)."""
TIMING_SPAN_MM = 40.0
TIMING_SPEED_MM_S = 200.0
TIMING_ROUND_TRIPS = 8
TIMING_JUMP_DELAY = 1000
STOP_LIST_SPEED_MM_S = 400.0
STOP_LIST_LOOPS = 60
STOP_AFTER_S = 1.0
STOP_WAIT_S = 2.0

_F_OUTLINE: tuple[Point, ...] = (
    (-9.0, -15.0),
    (-5.0, -15.0),
    (-5.0, -1.0),
    (5.0, -1.0),
    (5.0, 3.0),
    (-5.0, 3.0),
    (-5.0, 11.0),
    (9.0, 11.0),
    (9.0, 15.0),
    (-9.0, 15.0),
)
"""A capital F, 30 mm tall, centred on the field, in FIELD mm (y away from the operator):
the stem on the left with its foot toward the operator, the arms pointing to his right."""

_CLOSING = "Closing with the exit sequence: stop, oscillator off, outputs off, the harmless list."
_NOT_LEARNED = (
    "This command waits for a tap of the pedal before it sends anything, and the pedal has not "
    'been learned yet (controller.pedal_bit says "unknown"); run laserctl doctor pedal-learn '
    "and put its lines in the configuration first."
)
_SIMULATED = (
    "The configuration says simulated mode, and the doctor commands are for the real laser, so "
    "nothing was opened; commissioning step B2 switches the station to hardware mode."
)

_PRODUCTS = {
    0x9899: "the laser controller, running: the one the station talks to.",
    0x9980: (
        "a controller waiting for its firmware to be loaded; the station has no command for "
        "that and will not open it."
    ),
}
_OTHER_PRODUCT = "a device from the same maker that the station does not know; it will not open it."


class StationLockHeld(StationError):
    """The station service holds its lock."""


class _Done(Exception):
    """A command has printed why it ended; ``run`` returns ``code``. Not an error."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


# -------------------------------------------------------------------------- the outside


def usb_transport(settings: ControllerSettings) -> Transport:
    """The real controller, with the configured USB timeout."""
    try:
        return UsbTransport(timeout_ms=settings.usb_timeout_ms)
    except ValueError as exc:
        raise ConfigError(
            f"The setting controller.usb_timeout_ms of {settings.usb_timeout_ms} ms is more than "
            "the USB layer takes; use at most 5000."
        ) from exc


def make_indicator(config: StationConfig) -> Indicator:
    """The indicator the configuration names. ``ConfigError`` if it cannot be used."""
    settings = config.indicator
    if settings.kind == "onboard":
        return OnboardLampIndicator(**asdict(settings.onboard), keep_in=config.run_dir)
    if settings.kind == "four_lamps":
        return FourLampIndicator(**asdict(settings.four_lamps))
    if settings.kind == "rgb":
        return RgbLampIndicator(**asdict(settings.rgb))
    return NullIndicator()


def _print(line: str) -> None:
    print(line, flush=True)


def _utc_now() -> datetime:
    return datetime.now(UTC)


ASK_TIMEOUT_S = 120.0
"""How long the doctor waits for an answer typed at the machine. No answer is "not seen"."""


def _stdin_is_a_terminal() -> bool:
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (OSError, ValueError):
        return False


def ask_at_terminal(
    question: str,
    *,
    timeout_s: float = ASK_TIMEOUT_S,
    read: Callable[[str], str] = input,
    is_terminal: Callable[[], bool] = _stdin_is_a_terminal,
) -> str:
    """Ask the person at the machine and return what they typed, or "" when nobody can
    answer: there is no terminal (a script, ``ssh`` without one), the input has ended, or
    nothing was typed within ``timeout_s``. It never raises and never waits longer. The
    question is read on a thread of its own, which is left behind if nobody answers."""
    if not is_terminal():
        return ""
    answers: queue.SimpleQueue[str] = queue.SimpleQueue()

    def wait() -> None:
        try:
            answers.put(read(question))
        except (EOFError, OSError, ValueError):
            answers.put("")

    threading.Thread(target=wait, name="doctor-question", daemon=True).start()
    try:
        return answers.get(timeout=timeout_s)
    except queue.Empty:
        return ""


@dataclass
class DoctorEnv:
    """Everything the doctor takes from the world, so that tests can give it a simulator."""

    open_transport: Callable[[ControllerSettings], Transport] = usb_transport
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = _utc_now
    usb_root: Path = USB_DEVICES
    make_indicator: Callable[[StationConfig], Indicator] = make_indicator
    out: Callable[[str], None] = _print
    tap_timeout_s: float = TAP_TIMEOUT_S
    ask: Callable[[str], str] = ask_at_terminal
    """Asks the person at the machine a question and returns what they typed, or "" when
    nobody can answer (``run-dry`` asks what the red dot did; the controller's status
    cannot tell). The default gives up after ``ASK_TIMEOUT_S`` and without a terminal."""


# ----------------------------------------------------------------------- the station lock


@contextlib.contextmanager
def hold_station_lock(run_dir: str | os.PathLike[str]) -> Iterator[None]:
    """Hold the station's lock for the block; ``StationLockHeld`` if someone else holds it."""
    path = Path(run_dir) / LOCK_NAME
    try:
        lock = take_lock(run_dir)
    except OSError as exc:
        raise StationError(
            f"The lock file {path} cannot be opened, so it is not known whether the station "
            "service is running."
        ) from exc
    if lock is None:
        raise StationLockHeld(
            "The station service is running and holds its lock, so nothing was opened; stop "
            "it first with: sudo systemctl stop laser-station"
        )
    try:
        yield
    finally:
        lock.release()


def station_lock_held(run_dir: str | os.PathLike[str]) -> bool:
    """Whether the station service holds its lock. False when ``run_dir`` does not exist."""
    if not Path(run_dir).is_dir():
        return False
    try:
        with hold_station_lock(run_dir):
            return False
    except StationLockHeld:
        return True


# ------------------------------------------------------------------------------ byte log


class ByteLog:
    """Every byte to and from the controller, one transfer a line, flushed as it goes.

    ``0.012345 OUT <hex>`` and ``0.012400 IN <hex>``: seconds since the log began, the
    direction, the bytes. Lines starting with ``#`` are notes, with ``!`` problems.
    ``doctor log-summary`` decodes a log.
    """

    MAX_RECORDS = 16_384

    def __init__(self, path: Path, handle: IO[str], clock: Callable[[], float]) -> None:
        self.path = path
        self._handle = handle
        self._clock = clock
        self._start = clock()
        self.records: list[tuple[str, bytes]] = []
        self._dropped = 0

    @classmethod
    def create(
        cls,
        folder: str | os.PathLike[str],
        command: str,
        *,
        now: datetime,
        clock: Callable[[], float],
        title: str,
    ) -> ByteLog:
        folder = Path(folder)
        try:
            folder.mkdir(mode=0o750, exist_ok=True)
            stem = f"{now:%Y%m%d-%H%M%S}-{command}"
            for number in range(1, 100):
                path = folder / (f"{stem}.log" if number == 1 else f"{stem}-{number}.log")
                try:
                    handle = open(path, "x", encoding="ascii", newline="\n")  # noqa: SIM115
                except FileExistsError:
                    continue
                break
            else:
                raise FileExistsError(stem)
        except OSError as exc:
            raise StationError(
                f"The byte log cannot be written in {folder}, so nothing was opened."
            ) from exc
        log = cls(path, handle, clock)
        log.note(f"laserctl doctor {title}, started {now:%Y-%m-%dT%H:%M:%SZ}")
        return log

    def note(self, text: str) -> None:
        self._line(f"# {text}")

    def problem(self, text: str) -> None:
        self._line(f"! {text}")

    def mark(self) -> int:
        return self._dropped + len(self.records)

    def dropped_since(self, mark: int) -> int:
        return max(0, self._dropped - mark)

    def records_since(self, mark: int) -> list[tuple[str, bytes]]:
        return self.records[max(0, mark - self._dropped) :]

    def transfer(self, direction: str, data: bytes) -> None:
        self.records.append((direction, data))
        if len(self.records) > self.MAX_RECORDS:
            drop = len(self.records) - self.MAX_RECORDS // 2
            del self.records[:drop]
            self._dropped += drop
        self._line(f"{self._clock() - self._start:.6f} {direction} {data.hex()}")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._handle.flush()
            os.fsync(self._handle.fileno())
        self._handle.close()

    def _line(self, text: str) -> None:
        self._handle.write(text + "\n")
        self._handle.flush()


class LoggedTransport:
    """A transport that writes every byte to a ``ByteLog`` and passes it on unchanged.

    Only the ``SafeLink`` it is given to ever calls it.
    """

    def __init__(self, inner: Transport, log: ByteLog) -> None:
        self._inner = inner
        self._log = log

    @property
    def is_open(self) -> bool:
        return self._inner.is_open

    def open(self) -> None:
        self._log.note("open the USB device")
        try:
            self._inner.open()
        except Exception as exc:
            self._log.problem(f"opening failed: {exc}")
            raise

    def close(self) -> None:
        self._inner.close()
        self._log.note("closed the USB device")

    def write(self, data: bytes) -> None:
        self._log.transfer("OUT", data)
        try:
            self._inner.write(data)
        except Exception as exc:
            self._log.problem(f"the write above failed: {exc}")
            raise

    def read(self) -> bytes:
        try:
            data = self._inner.read()
        except Exception as exc:
            self._log.problem(f"a read failed: {exc}")
            raise
        self._log.transfer("IN", data)
        return data


def _no_permit(_permit: Permit, _job_digest: str, _now: float) -> bool:
    """The doctor never engraves: its link refuses every permit."""
    return False


# --------------------------------------------------------------------------- the parser


def _number(low: float, high: float) -> Callable[[str], float]:
    def read(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            value = math.nan
        if not (math.isfinite(value) and low <= value <= high):
            raise argparse.ArgumentTypeError(f"must be a number from {low:g} to {high:g}")
        return value

    return read


def _place(text: str) -> Point:
    """``X,Y`` in field millimetres, for ``square --at``."""
    parts = text.split(",")
    try:
        x, y = (float(part) for part in parts)
    except ValueError:
        x = y = math.nan
    if len(parts) != 2 or not (math.isfinite(x) and math.isfinite(y)):
        raise argparse.ArgumentTypeError(
            "must be two numbers of field millimetres with a comma between them, like 0,0 "
            "or -31.5,16 (written --at=-31.5,16 when the first is negative)"
        )
    return (x, y)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the doctor's commands to ``parser`` (``laserctl doctor``)."""
    sub = parser.add_subparsers(dest="doctor_command", metavar="COMMAND", required=True)
    sub.add_parser("usb", help="list the maker's USB devices; opens nothing")
    sub.add_parser("connect", help="open the controller, print what it says, close it")
    inputs = sub.add_parser("inputs", help="print the input word 20 times a second")
    inputs.add_argument("--seconds", type=_number(1, 600), default=10.0)
    inputs.add_argument("--watch-attach", action="store_true", help="wait for the laser first")
    inputs.add_argument("--wait-seconds", type=_number(1, 600), default=120.0)
    learn = sub.add_parser("pedal-learn", help="find the pedal's input bit")
    learn.add_argument("--phase-seconds", type=_number(2, 30), default=4.0)
    light = sub.add_parser("redlight", help="switch the red pointer, after a tap")
    light.add_argument("state", choices=("on", "off"))
    light.add_argument("--seconds", type=_number(1, 300), default=30.0)
    square = sub.add_parser("square", help="trace a square with the red dot, after a tap")
    square.add_argument("--mm", type=_number(5, 100), default=SQUARE_MM)
    square.add_argument(
        "--at",
        type=_place,
        default=(0.0, 0.0),
        metavar="X,Y",
        help="the square's centre in field millimetres (default 0,0, the centre of the "
        "field); write --at=-31.5,16 when X is negative",
    )
    square.add_argument("--seconds", type=_number(1, 300), default=20.0)
    square.add_argument(
        "--stream",
        action="store_true",
        help="trace it as one list that is fed while it runs, with no pauses (red only)",
    )
    dry = sub.add_parser(
        "run-dry",
        help="stream a red square, stop feeding it on purpose, and report what the "
        "controller does (red only; after a fresh power cycle, nothing marked since)",
    )
    dry.add_argument("--mm", type=_number(5, 100), default=SQUARE_MM)
    dry.add_argument("--at", type=_place, default=(0.0, 0.0), metavar="X,Y")
    dry.add_argument("--feed-seconds", type=_number(1, 300), default=10.0)
    dry.add_argument(
        "--dot",
        choices=sorted(_DRY_ANSWERS),
        default=None,
        help="what the red dot did once the feed ran dry, for a run with nobody to ask: "
        "s (stopped and stayed still), k (kept tracing the square), m (left the square or "
        "drew anything else), n (not seen). Without it the command asks",
    )
    arrow = sub.add_parser("arrow", help="trace a capital F with the red dot, after a tap")
    arrow.add_argument("--seconds", type=_number(1, 300), default=20.0)
    sub.add_parser("timing", help="measure the speed unit and the jump-delay unit")
    sub.add_parser("stop-test", help="stop a running list and time the stop")
    remark = sub.add_parser("remark-test", help="does the controller replay a list by itself?")
    remark.add_argument("--seconds", type=_number(10, 600), default=120.0)
    cor = sub.add_parser("cor", help="show the correction file as the station reads it")
    cor.add_argument("file", nargs="?", default=None)
    summary = sub.add_parser("log-summary", help="decode a doctor byte log")
    summary.add_argument("file")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="laserctl doctor")
    add_arguments(parser)
    return parser


# ------------------------------------------------------------------------------- running


@dataclass(frozen=True)
class _Command:
    function: Callable[[_Context], int]
    needs_pedal: bool


def run(args: argparse.Namespace, load_config: Callable[[], StationConfig], env: DoctorEnv) -> int:
    """Run one doctor command. Returns the exit code; every outcome has been printed."""
    name = args.doctor_command
    try:
        if name == "log-summary":
            return _log_summary(Path(args.file), env)
        if name == "usb":
            return _usb(env)
        config = load_config()
        if name == "cor":
            return _cor(config, args.file, env)
        command = _COMMANDS[name]
        cor = _check_before_opening(config, needs_pedal=command.needs_pedal)
        with hold_station_lock(config.run_dir):
            return command.function(_Context(config, env, args, cor))
    except _Done as done:
        return done.code
    except StationError as exc:
        env.out(str(exc))
        return 1


def _check_before_opening(config: StationConfig, *, needs_pedal: bool) -> CorTable | None:
    if config.mode != "hardware":
        raise StationError(_SIMULATED)
    if needs_pedal and config.pedal is None:
        raise StationError(_NOT_LEARNED)
    cor_file = config.field.cor_file
    if cor_file is None:
        if config.allow_no_correction:
            return None
        raise StationError(
            "The configuration names no correction file (field.cor_file), and the doctor does "
            "not open the controller without one; put the machine's file in the configuration "
            "first (commissioning step B3), or set allow_no_correction = true if it has none."
        )
    table = read_cor(cor_file)
    if table.sha256 != config.field.cor_sha256:
        raise StationError(
            f"The correction file {cor_file} no longer has the SHA-256 the configuration names "
            "(field.cor_sha256), so nothing was opened."
        )
    return table


class _Context:
    """One run of a command that opens the controller."""

    def __init__(
        self,
        config: StationConfig,
        env: DoctorEnv,
        args: argparse.Namespace,
        cor: CorTable | None,
    ) -> None:
        self.config = config
        self.env = env
        self.args = args
        self.cor = cor
        self.log: ByteLog | None = None
        self.serial_words: tuple[int, int, int, int] = (0, 0, 0, 0)
        self.version_words: tuple[int, int, int, int] = (0, 0, 0, 0)

    def say(self, line: str) -> None:
        self.env.out(line)

    def clock(self) -> float:
        return self.env.clock()

    def sleep_until(self, moment: float) -> None:
        self.env.sleep(max(0.0, moment - self.env.clock()))

    @contextlib.contextmanager
    def link(self, *, closing_line: bool = True) -> Iterator[SafeLink]:
        """Open the controller through a logged ``SafeLink``; close it with the exit sequence
        however the block ends. A ``StationError`` inside is printed and ends the command."""
        transport = self.env.open_transport(self.config.controller)
        log = ByteLog.create(
            self.config.state_dir / LOG_FOLDER,
            self.args.doctor_command,
            now=self.env.now(),
            clock=self.env.clock,
            title=_title(self.args),
        )
        self.log = log
        self.say(f"Every byte sent and received goes to {log.path}.")
        try:
            link = SafeLink(
                LoggedTransport(transport, log),
                self.config.controller,
                self.config.field,
                cor=self.cor,
                redeem=_no_permit,
                clock=self.env.clock,
                sleep=self.env.sleep,
            )
        except BaseException:
            log.close()
            raise
        try:
            info = link.open()
            self.serial_words = info.serial_words
            self.version_words = info.version_words
            yield link
        except StationError as exc:
            log.problem(str(exc))
            self.say(str(exc))
            raise _Done(1) from exc
        finally:
            if closing_line and link.mode is not LinkMode.CLOSED:
                self.say(_CLOSING)
            link.close()
            log.close()

    def last_reply(self) -> tuple[int, int, int, int]:
        """The four words of the last reply that came back."""
        assert self.log is not None
        for direction, data in reversed(self.log.records):
            if direction == "IN":
                return decode_reply(data)
        return (0, 0, 0, 0)

    def last_status(self) -> int:
        """The status word of the last reply that came back."""
        return self.last_reply()[3]

    def say_reply(self, what: str) -> None:
        """``what``, then the last reply's raw words and its status in plain words."""
        words = self.last_reply()
        self.say(
            f"{what}; the controller answered {_fmt_words(words)} ({describe_status(words[3])})."
        )

    def wait_for_tap(self, link: SafeLink) -> None:
        """The go: a tap of the pedal, read through the link. Raises if none comes."""
        cfg = self.config.pedal
        if cfg is None:
            raise StationError(_NOT_LEARNED)
        timeout = self.env.tap_timeout_s
        self.say(f"Waiting for your tap on the pedal (up to {timeout:g} s); nothing more is sent.")
        monitor = PedalMonitor(cfg)
        start = self.clock()
        monitor.reset(start)
        while True:
            sample = link.poll()
            for event in monitor.sample(level_of(sample.inputs, cfg), sample.at):
                if event.kind is PedalEventKind.TAP:
                    self.say("Tap seen.")
                    return
                if event.kind in (PedalEventKind.STUCK, PedalEventKind.UNSTABLE):
                    raise StationError(
                        "The pedal reads held down or unsteady, so nothing more was sent."
                    )
            if self.clock() - start >= timeout:
                raise StationError(f"No tap came within {timeout:g} s, so nothing more was sent.")
            self.env.sleep(TAP_POLL_S)

    def wait_until_idle(self, link: SafeLink, limit_s: float) -> float:
        """Read the status until the controller is not busy; how long that took."""
        start = self.clock()
        while link.poll().busy:
            if self.clock() - start > limit_s:
                raise StationError(
                    f"The controller still showed busy {limit_s:.1f} s after the list should "
                    "have ended, so the command stopped."
                )
            self.env.sleep(WAIT_STEP_S)
        return self.clock() - start

    def countdown(self, link: SafeLink, seconds: float, what: str) -> None:
        """Keep the link open for ``seconds``, reading the status twice a second, and say how
        long is left every ten seconds and in the last five."""
        deadline = self.clock() + seconds
        said: set[int] = set()
        while (left := deadline - self.clock()) > 0:
            whole = math.ceil(left - 1e-9)
            if whole not in said and (whole % 10 == 0 or whole <= 5 or not said):
                said.add(whole)
                self.say(f"{whole} s left {what}.")
            link.poll()
            self.env.sleep(min(0.5, left))

    def trace_for(self, link: SafeLink, job: CompiledJob, seconds: float) -> None:
        """Run a jump-only job again and again for ``seconds``. For a trace of two lists
        the link runs the lead-in first and then, each time the list before has ended, the
        loop list, so the dot stays on the outline (``SafeLink.run_jump_list``)."""
        start = self.clock()
        deadline = start + seconds
        said: set[int] = set()
        first = True
        while self.clock() < deadline:
            link.run_jump_list(job)
            if first:
                self.say_reply("The list was started")
                first = False
            while self.clock() < deadline and link.poll().busy:
                self.env.sleep(TRACE_POLL_S)
            whole = math.ceil(deadline - self.clock() - 1e-9)
            if whole > 0 and whole not in said and (whole % 10 == 0 or whole <= 5):
                said.add(whole)
                self.say(f"{whole} s left of the trace.")


def _title(args: argparse.Namespace) -> str:
    def shown(value: object) -> str:
        if isinstance(value, tuple):  # square --at: X,Y
            return ",".join(f"{part:g}" for part in value)
        return str(value)

    extras = [
        f"{key}={shown(value)}"
        for key, value in sorted(vars(args).items())
        if key not in ("doctor_command", "config", "command") and value is not None
    ]
    return " ".join([args.doctor_command, *extras])


def _fmt_words(words: Sequence[int]) -> str:
    return " ".join(f"0x{word:04X}" for word in words)


def describe_status(word: int) -> str:
    ready = "ready" if word & STATUS_READY else "not ready"
    busy = "busy" if word & STATUS_BUSY else "not busy"
    return f"{ready}, {busy}"


def _bits(word: int) -> list[int]:
    return [bit for bit in range(16) if (word >> bit) & 1]


def _times(count: int) -> str:
    return "once" if count == 1 else f"{count} times"


def _and_list(items: Sequence[object]) -> str:
    texts = [str(item) for item in items]
    if len(texts) <= 1:
        return "".join(texts)
    return ", ".join(texts[:-1]) + " and " + texts[-1]


def _bit_changes(old: int, new: int, pedal: PedalConfig | None) -> str:
    notes = []
    for bit in _bits(old ^ new):
        text = f"bit {bit}: {(old >> bit) & 1} -> {(new >> bit) & 1}"
        if pedal is not None and bit == pedal.bit:
            pressed = (new >> bit) & 1 == pedal.pressed_level
            text += f" (the pedal: {'pressed' if pressed else 'released'})"
        notes.append(text)
    return "; ".join(notes)


# ------------------------------------------------------------------ the jump-only lists


def _outline_plan(points: Sequence[Point]) -> CompiledPlan:
    """A plan with nothing to mark and ``points`` as its outline, for ``compile_preview``."""
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    closed = [*points[1:], points[0]]
    return CompiledPlan(
        job_id="doctor",
        attempt=1,
        material="none",
        passes=(),
        preview=tuple(points),
        bounds_mm=(min(xs), min(ys), max(xs), max(ys)),
        mark_length_mm=0.0,
        jump_length_mm=sum(math.dist(a, b) for a, b in zip(points, closed, strict=True)),
        est_seconds=0.0,
        digest=plan_digest((), tuple(points)),
    )


def _square_points(mm: float, at: Point = (0.0, 0.0)) -> tuple[Point, ...]:
    """The corners of a square of ``mm`` with its centre at ``at``, in field millimetres."""
    half = mm / 2.0
    x, y = at
    return ((x - half, y - half), (x + half, y - half), (x + half, y + half), (x - half, y + half))


def trace_job(
    points: Sequence[Point],
    settings: ControllerSettings,
    field: FieldCalibration,
    *,
    seconds: float = TRACE_LIST_S,
    stream: bool = False,
) -> CompiledJob:
    """The red dot tracing a closed outline, as the station's own preview traces a job:
    two lists, a lead-in from the centre and a loop list that begins and ends on the
    outline's first point, each with as many whole loops as fit in ``seconds``, at least
    one. With ``stream`` the job is compiled as for ``preview_mode = "stream"``, whatever
    the configuration says: it then also holds the two packets of a stream, if the outline
    can be streamed at all (four chunks; two if it cannot)."""
    if stream:
        settings = replace(settings, preview_mode="stream")
    return compile_preview(_outline_plan(points), field, settings, seconds=seconds)


def jump_job(
    points: Sequence[Point],
    settings: ControllerSettings,
    field: FieldCalibration,
    *,
    speed_mm_s: float,
    jump_delay: int,
) -> CompiledJob:
    """One list of jumps only: from the centre of the field through ``points`` in order and
    back to the centre, at ``speed_mm_s``, with ``jump_delay`` counts after each jump. Every
    list begins and ends at the centre, as ``lmc.verify`` requires of every list."""
    speed = dialect.speed_count(
        speed_mm_s, dialect.units_per_mm(field), dialect.speed_tick_ms(settings)
    )
    commands: list[tuple[int, ...]] = [
        (op.listReadyMark,),
        (op.listJumpSpeed, speed),
        (op.listJumpDelay, dialect.jump_delay_word(jump_delay)),
    ]
    centre = (dialect.CENTRE, dialect.CENTRE)
    position = centre
    for point in points:
        word = dialect.to_galvo(point, field)
        commands.append(dialect.jump(word, position))
        position = word
    commands.append(dialect.jump(centre, position))
    packets = build_packets(commands)
    if len(packets) != 1:
        raise PlanError("A doctor list does not fit in one list packet.")
    chunk = Chunk(packets=packets, est_seconds=estimate_chunk_seconds(commands, settings), marks=0)
    return CompiledJob(
        kind="preview",
        dialect=settings.dialect,
        chunks=(chunk,),
        digest=job_digest("preview", settings.dialect, (chunk,)),
        plan_digest=hashlib.sha256(repr(commands).encode("ascii")).hexdigest(),
        commands=len(commands),
        marks=0,
        est_seconds=chunk.est_seconds,
    )


@dataclass(frozen=True)
class _TimingLists:
    plain: CompiledJob
    delayed: CompiledJob
    speed_word: int
    distance_units: float
    """The galvo distance list ``plain`` travels, in total, to and from the centre included."""
    jumps: int
    """Jumps in each timed list, the first (from the centre) and the last (back) included."""
    trips: int
    """The jumps back and forth between the two points."""


def _timing_lists(settings: ControllerSettings, field: FieldCalibration) -> _TimingLists:
    left: Point = (-TIMING_SPAN_MM / 2, 0.0)
    right: Point = (TIMING_SPAN_MM / 2, 0.0)
    trips = [right, left] * TIMING_ROUND_TRIPS
    a, b = dialect.to_galvo(left, field), dialect.to_galvo(right, field)
    centre = (dialect.CENTRE, dialect.CENTRE)

    def timed(delay: int) -> CompiledJob:
        return jump_job(
            [left, *trips], settings, field, speed_mm_s=TIMING_SPEED_MM_S, jump_delay=delay
        )

    return _TimingLists(
        plain=timed(0),
        delayed=timed(TIMING_JUMP_DELAY),
        speed_word=dialect.speed_count(
            TIMING_SPEED_MM_S, dialect.units_per_mm(field), dialect.speed_tick_ms(settings)
        ),
        distance_units=2 * math.dist(centre, a) + len(trips) * math.dist(a, b),
        jumps=len(trips) + 2,
        trips=len(trips),
    )


def _stop_list(settings: ControllerSettings, field: FieldCalibration) -> CompiledJob:
    corners = _square_points(SQUARE_MM)
    loop = [*corners[1:], corners[0]]
    return jump_job(
        [corners[0], *(loop * STOP_LIST_LOOPS)],
        settings,
        field,
        speed_mm_s=STOP_LIST_SPEED_MM_S,
        jump_delay=0,
    )


def doctor_lists(settings: ControllerSettings, field: FieldCalibration) -> tuple[CompiledJob, ...]:
    """Every list the doctor sends besides the link's own, for checking them all at once."""
    timing = _timing_lists(settings, field)
    return (
        trace_job(_square_points(SQUARE_MM), settings, field),
        trace_job(_F_OUTLINE, settings, field),
        timing.plain,
        timing.delayed,
        _stop_list(settings, field),
    )


# ------------------------------------------------------------- commands that open nothing


def usb_devices(root: Path) -> list[tuple[str, int, int, str]]:
    """(folder name, vendor id, product id, maker and product names) for each USB device in
    the sysfs folder ``root``. Reads files only; claims nothing."""
    if not root.is_dir():
        raise StationError(
            f"This computer has no folder {root}, so its USB devices cannot be listed here."
        )
    found = []
    for entry in sorted(root.iterdir()):
        try:
            vendor = int((entry / "idVendor").read_text(encoding="ascii").strip(), 16)
            product = int((entry / "idProduct").read_text(encoding="ascii").strip(), 16)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        names = []
        for name in ("manufacturer", "product"):
            with contextlib.suppress(OSError, UnicodeDecodeError):
                names.append((entry / name).read_text(encoding="ascii").strip())
        found.append((entry.name, vendor, product, " ".join(n for n in names if n)))
    return found


def _usb(env: DoctorEnv) -> int:
    env.out(
        f"Looking for USB devices from vendor {VENDOR_ID:04x} in {env.usb_root}; nothing is sent."
    )
    ours = [device for device in usb_devices(env.usb_root) if device[1] == VENDOR_ID]
    if not ours:
        env.out(
            f"No device from vendor {VENDOR_ID:04x} is on USB: the laser is off, or not plugged "
            "into this computer."
        )
        return 0
    for name, vendor, product, names in ours:
        label = f" ({names})" if names else ""
        meaning = _PRODUCTS.get(product, _OTHER_PRODUCT)
        env.out(f"{name}: {vendor:04x}:{product:04x}{label}: {meaning}")
    return 0


def _controller_on_usb(root: Path) -> bool:
    return any(d[1] == VENDOR_ID and d[2] == PRODUCT_ID for d in usb_devices(root))


def _signed(word: int) -> int:
    return -(word & 0x7FFF) if word & 0x8000 else word


def _cor(config: StationConfig, file: str | None, env: DoctorEnv) -> int:
    path = file or config.field.cor_file
    if path is None:
        raise StationError(
            "No correction file was named, and the configuration names none (field.cor_file)."
        )
    table = read_cor(path)
    size = os.path.getsize(path)
    env.out(f"Correction file: {path}")
    env.out(f"Layout: {table.layout} ({size} bytes, {ENTRIES} entries of 65 x 65).")
    env.out(
        f"Scale: {table.units_per_mm:g} units per mm, so the field it was made for is "
        f"{65536 / table.units_per_mm:.3f} mm wide."
    )
    env.out(f"SHA-256: {table.sha256}")
    if config.field.cor_sha256 is not None:
        same = table.sha256 == config.field.cor_sha256
        verdict = "matches" if same else "does not match"
        env.out(f"That {verdict} field.cor_sha256 in the configuration.")
    env.out("Table entries as our reader decodes them, offsets in controller units:")
    places = (
        ("the first entry", 0, 0),
        ("the end of the first row", 0, 64),
        ("the start of the last row", 64, 0),
        ("the last entry", 64, 64),
        ("the centre", 32, 32),
    )
    for what, row, column in places:
        dx, dy = table.entries[row * 65 + column]
        env.out(
            f"  row {row}, column {column} ({what}): dx {_signed(dx)}, dy {_signed(dy)} "
            f"(words 0x{dx:04X} 0x{dy:04X})"
        )
    env.out("Which corner of the field each row and column is has not been checked on the machine.")
    return 0


def describe_command(opcode: int, params: Sequence[int]) -> str:
    words = list(params)
    while words and words[-1] == 0:
        words.pop()
    return " ".join([op.opcode_name(opcode), *(f"0x{word:04X}" for word in words)])


def _log_summary(path: Path, env: DoctorEnv) -> int:
    try:
        lines = path.read_text(encoding="ascii", errors="replace").splitlines()
    except OSError as exc:
        raise StationError(f"The log file {path} cannot be read.") from exc
    bad = 0
    for number, line in enumerate(lines, start=1):
        if line.startswith(("#", "!")) or not line.strip():
            env.out(line)
            continue
        parts = line.split()
        try:
            when, direction, text = parts
            float(when)
            data = bytes.fromhex(text)
        except ValueError:
            env.out(
                f"Could not read line {number} of the log: it is not a time, a direction and bytes."
            )
            bad += 1
            continue
        if direction == "OUT" and len(data) == COMMAND_BYTES:
            env.out(f"{when} OUT {describe_command(*decode_command(data))}")
        elif direction == "OUT" and len(data) == LIST_BYTES:
            commands = list(iter_packet(data))
            padding = 0
            while commands and commands[-1] == (op.listEndOfList, (0, 0, 0, 0, 0)):
                commands.pop()
                padding += 1
            env.out(
                f"{when} OUT list packet: {len(commands)} commands, then {padding} end-of-list "
                "padding"
            )
            for opcode, params in commands:
                env.out(f"{' ' * len(when)}     {describe_command(opcode, params)}")
        elif direction == "IN" and len(data) == REPLY_BYTES:
            words = decode_reply(data)
            env.out(f"{when} IN  {_fmt_words(words)} ({describe_status(words[3])})")
        else:
            env.out(
                f"Could not read line {number} of the log: {len(data)} bytes {direction} is "
                "neither a command, a list packet nor a reply."
            )
            bad += 1
    return 1 if bad else 0


# --------------------------------------------------------------- commands that only read


def _connect(ctx: _Context) -> int:
    lines = len(ctx.cor.entries) if ctx.cor is not None else 0
    table = f"the correction table ({lines} lines)" if ctx.cor else "no correction table"
    ctx.say(
        "About to connect: the safe state (stop, oscillator off, outputs off), identify, "
        f"initialise with {table}, and the harmless list, which moves the mirrors to the centre."
    )
    ctx.say("Nothing that can emit is sent.")
    with ctx.link() as link:
        sample = link.poll()
        status = ctx.last_status()
        ctx.say(f"Serial number words: {_fmt_words(ctx.serial_words)}.")
        ctx.say(f"Version words: {_fmt_words(ctx.version_words)}.")
        ctx.say(f"Status word: 0x{status:04X} ({describe_status(status)}).")
        ctx.say(f"Input word: 0x{sample.inputs:04X}.")
    return 0


def _wait_for_attach(ctx: _Context) -> None:
    root = ctx.env.usb_root
    if _controller_on_usb(root):
        raise StationError(
            "The controller is already on USB; switch the laser off first to watch it attach."
        )
    limit = ctx.args.wait_seconds
    ctx.say(f"Waiting up to {limit:g} s for the controller to appear on USB: switch the laser on.")
    start = ctx.clock()
    while not _controller_on_usb(root):
        if ctx.clock() - start >= limit:
            raise StationError(
                f"The controller did not appear on USB within {limit:g} s, so nothing was opened."
            )
        ctx.env.sleep(0.1)
    ctx.say(f"The controller appeared on USB after {ctx.clock() - start:.1f} s; opening it now.")


def _inputs(ctx: _Context) -> int:
    seconds = ctx.args.seconds
    ctx.say(
        "About to connect as doctor connect does, then read the input word 20 times a second "
        f"for {seconds:g} s. Nothing else is sent."
    )
    if ctx.args.watch_attach:
        _wait_for_attach(ctx)
    pedal = ctx.config.pedal
    with ctx.link() as link:
        reads: list[float] = []
        times: list[float] = []
        changed: dict[int, int] = {}
        start = ctx.clock()
        first = previous = None
        slot = 0
        while (began := ctx.clock()) < start + seconds:
            sample = link.poll()
            took = ctx.clock() - began
            reads.append(took)
            times.append(began)
            word = sample.inputs
            line = f"{began - start:8.3f} s  read {took * 1000:.1f} ms  0x{word:04X}"
            if previous is not None and word != previous:
                line += "  " + _bit_changes(previous, word, pedal)
                for bit in _bits(previous ^ word):
                    changed[bit] = changed.get(bit, 0) + 1
            ctx.say(line)
            first = word if first is None else first
            previous = word
            slot += 1
            ctx.sleep_until(start + slot * SAMPLE_PERIOD_S)
        ctx.say(f"The input word at the start was 0x{first or 0:04X}.")
        for bit, count in sorted(changed.items()):
            pedal_note = " (the pedal)" if pedal is not None and bit == pedal.bit else ""
            ctx.say(f"Input bit {bit}{pedal_note} changed {_times(count)}.")
        if not changed:
            ctx.say("No input bit changed.")
        ms = [read * 1000 for read in reads]
        ctx.say(
            f"Reads took {min(ms):.1f} ms at the shortest, {statistics.median(ms):.1f} ms at the "
            f"median and {max(ms):.1f} ms at the longest."
        )
        gaps = [b - a for a, b in itertools.pairwise(times)]
        longest_gap = max(gaps, default=0.0)
        ctx.say(f"The longest gap between two samples was {longest_gap * 1000:.1f} ms.")
    return 0


_RELEASE = LampFrame(beep="short")
_HOLD = LampFrame(gold=Blink.ON, black=Blink.ON, ok=Blink.ON, beep="short")


def _pedal_learn(ctx: _Context) -> int:
    phase = ctx.args.phase_seconds
    ctx.say(
        "About to connect as doctor connect does, then read the input word 20 times a second "
        f"through three phases of {phase:g} s: foot off, pedal held, foot off."
    )
    ctx.say(
        f"The first and last {PHASE_EDGE_S:g} s of each phase are not counted. The lamps are "
        "dark for foot off and lit for hold, with a beep at each change. Nothing else is sent."
    )
    try:
        indicator = ctx.env.make_indicator(ctx.config)
    except (StationError, ImportError):
        ctx.say("The lamps cannot be used, so the phases are shown here only.")
        indicator = NullIndicator()
    phases = (
        (f"Phase 1 of 3: keep your foot OFF the pedal for {phase:g} s.", _RELEASE),
        (f"Phase 2 of 3: press and HOLD the pedal now, for {phase:g} s.", _HOLD),
        (f"Phase 3 of 3: LET GO and keep your foot off for {phase:g} s.", _RELEASE),
    )
    counted: list[list[int]] = [[], [], []]
    try:
        with ctx.link() as link:
            for index, (text, frame) in enumerate(phases):
                indicator.show(frame)
                ctx.say(text)
                begin = ctx.clock()
                slot = 0
                while (now := ctx.clock()) < begin + phase:
                    sample = link.poll()
                    if begin + PHASE_EDGE_S <= now <= begin + phase - PHASE_EDGE_S:
                        counted[index].append(sample.inputs)
                    slot += 1
                    ctx.sleep_until(begin + slot * SAMPLE_PERIOD_S)
            indicator.show(LampFrame())
    finally:
        indicator.close()
    return _learned(ctx, counted)


def _learned(ctx: _Context, counted: list[list[int]]) -> int:
    names = ("Foot off before", "Pedal held", "Foot off after")
    steady: list[int] = []
    for name, words in zip(names, counted, strict=True):
        seen = sorted(set(words))
        if len(seen) != 1:
            listed = ", ".join(f"0x{word:04X}" for word in seen) or "nothing"
            ctx.say(f"{name}: the input word was not steady; it read {listed}.")
            ctx.say("Nothing was learned. Try again, keeping to the phases.")
            return 1
        ctx.say(f"{name}: the input word read 0x{seen[0]:04X} in all {len(words)} counted reads.")
        steady.append(seen[0])
    rest, held, after = steady
    if rest != after:
        ctx.say(
            f"The word at rest was not the same before and after the press (0x{rest:04X} and "
            f"0x{after:04X}), so nothing was learned."
        )
        return 1
    moved = _bits(rest ^ held)
    if not moved:
        ctx.say("No input bit changed while the pedal was held, so nothing was learned.")
        return 1
    if len(moved) > 1:
        ctx.say(
            f"More than one input bit changed while the pedal was held: bits {_and_list(moved)}; "
            "exactly one may, so nothing was learned."
        )
        return 1
    if rest == 0xFFFF:
        ctx.say(
            "The word at rest reads all ones, which cannot be told apart from a failed read, so "
            "nothing was learned."
        )
        return 1
    bit = moved[0]
    level = (held >> bit) & 1
    serial = ctx.serial_words
    ctx.say(
        f"Learned: the pedal is input bit {bit}, which reads {level} while pressed. Put these "
        "four lines in [controller] of the configuration:"
    )
    ctx.say(f"pedal_bit = {bit}")
    ctx.say(f"pedal_pressed_level = {level}")
    ctx.say(f"idle_input_word = 0x{rest:04X}")
    ctx.say(f"board_serial = [{', '.join(str(word) for word in serial)}]")
    ctx.say(
        "The board serial is the four words of the controller's answer to GetSerialNo; the "
        "station compares the first three."
    )
    settings = ctx.config.controller
    if settings.pedal_bit is not None:
        same = (settings.pedal_bit, settings.pedal_pressed_level, settings.idle_input_word) == (
            bit,
            level,
            rest,
        )
        ctx.say(
            "These agree with the configuration."
            if same
            else "These differ from what the configuration says now."
        )
    return 0


# ---------------------------------------------------- commands that move or switch something


def _redlight(ctx: _Context) -> int:
    settings = ctx.config.controller
    light = dialect.light_word(settings)
    seconds = ctx.args.seconds
    if ctx.args.state == "on":
        ctx.say(
            f"About to switch the red pointer on (WritePort 0x{light:04X}, output bit "
            f"{settings.red_light_bit}) and keep it on for {seconds:g} s; then the exit sequence "
            "switches it off."
        )
    else:
        ctx.say("About to switch the red pointer off (WritePort 0x0000).")
    with ctx.link() as link:
        ctx.wait_for_tap(link)
        if ctx.args.state == "on":
            link.red_light(True)
            ctx.say_reply("The red pointer was switched on")
            ctx.countdown(link, seconds, "before the red pointer goes off")
        else:
            link.red_light(False)
            ctx.say_reply("The red pointer was switched off")
    return 0


def _check_inside_window(points: Sequence[Point], field: FieldCalibration, what: str) -> None:
    min_x, min_y, max_x, max_y = field.window_mm
    for point in points:
        x, y = dialect.red_trim(point, field)
        if not (min_x <= x <= max_x and min_y <= y <= max_y):
            raise StationError(
                f"{what} does not fit inside the field window {field.window_mm} mm, so nothing "
                "was opened."
            )


def _trace(ctx: _Context, points: Sequence[Point], about: str) -> int:
    seconds = ctx.args.seconds
    job = trace_job(points, ctx.config.controller, ctx.config.field)
    ctx.say(
        f"About to switch the red pointer on and trace {about}, again and again for {seconds:g} "
        f"s; each list traces it for about {job.chunks[-1].est_seconds:.1f} s, and the dot "
        "stays on the outline from one list to the next."
    )
    ctx.say("Jumps only: nothing that can emit is sent. Then the exit sequence.")
    with ctx.link() as link:
        ctx.wait_for_tap(link)
        link.red_light(True)
        ctx.trace_for(link, job, seconds)
    return 0


def _square(ctx: _Context) -> int:
    mm = ctx.args.mm
    at: Point = ctx.args.at
    points = _square_points(mm, at)
    if at == (0.0, 0.0):
        where = "around the centre of the field"
        what = f"A square of {mm:g} mm"
    else:
        where = f"with its centre at ({at[0]:g}, {at[1]:g}) mm in the field"
        what = f"A square of {mm:g} mm at ({at[0]:g}, {at[1]:g}) mm"
    # After the red trim, as the trace itself is trimmed.
    _check_inside_window(points, ctx.config.field, what)
    if ctx.args.stream:
        return _stream_trace(ctx, points, f"a {mm:g} mm square {where}")
    return _trace(ctx, points, f"a {mm:g} mm square {where}")


STREAM_NOT_POSSIBLE = (
    "This square cannot be traced as a stream at the configured red-dot speed: one packet of "
    "it (64 times round) must last from 0.7 to 20 s. Nothing was opened."
)


def _stream_job(ctx: _Context, points: Sequence[Point]) -> CompiledJob | None:
    """The trace of ``points`` with the two packets of a stream, or None (said) when this
    outline cannot be streamed with the configured settings."""
    if ctx.config.controller.dialect != "ezcad":
        ctx.say("A stream is the ezcad dialect's only. Nothing was opened.")
        return None
    job = trace_job(points, ctx.config.controller, ctx.config.field, stream=True)
    if len(job.chunks) != STREAM_CHUNKS:
        ctx.say(STREAM_NOT_POSSIBLE)
        return None
    return job


def _feed(ctx: _Context, link: SafeLink, seconds: float) -> int:
    """Drive the running stream as the station's laser loop does, a ``pump()`` every
    ``TRACE_POLL_S``, for ``seconds``. Returns how many packets were committed. A stall of
    this program stops the trace through the link (``Stalled``), which is said."""
    deadline = ctx.clock() + seconds
    fed = 0
    said: set[int] = set()
    try:
        while ctx.clock() < deadline:
            link.pump()
            state = link.stream_fed
            if state is not None:
                fed = state[0]
            whole = math.ceil(deadline - ctx.clock() - 1e-9)
            if whole > 0 and whole not in said and (whole % 10 == 0 or whole <= 5):
                said.add(whole)
                ctx.say(f"{whole} s left of the trace; {fed} packets fed so far.")
            ctx.env.sleep(TRACE_POLL_S)
    except Stalled as exc:
        ctx.say(f"{exc} The trace was stopped and the beam brought home.")
        raise _Done(1) from exc
    return fed


def _stream_trace(ctx: _Context, points: Sequence[Point], about: str) -> int:
    seconds = ctx.args.seconds
    job = _stream_job(ctx, points)
    if job is None:
        return 1
    lead_in_s, packet_s = (chunk.est_seconds for chunk in job.chunks[2:])
    ctx.say(
        f"About to switch the red pointer on and trace {about} as ONE list that is fed while "
        f"it runs, for {seconds:g} s: a first packet of {lead_in_s:.2f} s, then one of "
        f"{packet_s:.2f} s each time one has been traced, never more than two waiting."
    )
    ctx.say(
        "Jumps only: nothing that can emit is sent. If this program dies, the dot keeps "
        f"tracing for up to about {3 * packet_s:.0f} s. Then the exit sequence."
    )
    with ctx.link() as link:
        ctx.wait_for_tap(link)
        link.red_light(True)
        link.start_trace(job, stream=True)
        fed = _feed(ctx, link, seconds)
        still_stream = link.stream_fed is not None
        link.stop("doctor square --stream")
        ctx.say(f"{fed} packets were fed in {seconds:g} s.")
        if not still_stream:
            ctx.say(
                "The controller was seen not busy while it was being fed, so the trace went "
                "on as two lists. Say so in the log."
            )
            return 1
        ctx.say("The list was fed to the end and never seen to stop. Was the box drawn with")
        ctx.say("no pause at all? Say so in the log.")
    return 0


DRY_WATCH_EXTRA_S = 10.0
"""How long ``run-dry`` goes on watching after the station's count says the feed ran out."""
DRY_LEFT_THE_SQUARE = "THE DOT LEFT THE SQUARE"
DRY_MUST_NOT = "STREAM MODE MUST NOT BE USED ON THIS MACHINE"
_DRY_ANSWERS = {
    "s": "the dot stopped and stayed still",
    "k": "the dot kept tracing",
    "m": DRY_LEFT_THE_SQUARE,
    "n": "what the dot did was not seen",
}
DRY_LOOPS = 60
"""The timed list of ``run-dry`` goes this many times round the square (a continuation
goes 64 times; one list packet with its way out and home holds 60)."""


def _dry_finding(ctx: _Context, *, ended: bool) -> str:
    """What the red dot did once the feed ran dry: from ``--dot``, or asked at the machine
    after the stop. No terminal, no answer in ``ASK_TIMEOUT_S`` and anything that is not
    one of the letters all count as "not seen". Returns the letter."""
    given = ctx.args.dot
    if given is not None:
        ctx.say(f"What the dot did was given on the command line: --dot {given}.")
        return given
    stopped = (
        "s (it stopped on the square and stayed still)"
        if ended
        else "s (it stopped and stayed still), k (it kept tracing the square)"
    )
    try:
        typed = ctx.env.ask(
            f"What did the red dot do once the feed ran out, before the stop? Type {stopped}, "
            "m (it left the square, or drew anything else) or n (not seen), then Enter "
            f"(within {ASK_TIMEOUT_S:g} s): "
        )
    except (EOFError, OSError):
        typed = ""
    letter = typed.strip().lower()[:1]
    if letter not in _DRY_ANSWERS or (ended and letter == "k"):
        if not typed.strip():
            ctx.say("Nobody answered, so what the dot did counts as not seen.")
        letter = "n"
    return letter


def _run_dry(ctx: _Context) -> int:
    """Stream a red square, stop feeding it on purpose, and report what the controller
    does when a fed list runs out, which no recording shows. Red only, after a tap."""
    mm = ctx.args.mm
    at: Point = ctx.args.at
    feed_s = ctx.args.feed_seconds
    points = _square_points(mm, at)
    _check_inside_window(points, ctx.config.field, f"A square of {mm:g} mm")
    job = _stream_job(ctx, points)
    if job is None:
        return 1
    settings, field = ctx.config.controller, ctx.config.field
    corners = [dialect.red_trim(point, field) for point in points]
    timed = jump_job(
        [corners[0], *([*corners[1:], corners[0]] * DRY_LOOPS)],
        settings,
        field,
        speed_mm_s=settings.preview_speed_mm_s,
        jump_delay=0,
    )
    expected_s = verify_preview(timed, field, settings).est_seconds
    lead_in_s, packet_s = (chunk.est_seconds for chunk in job.chunks[2:])
    ctx.say(
        "RUN THIS ONLY AFTER A FRESH POWER CYCLE OF THE LASER, WITH NOTHING MARKED SINCE. If "
        "that is not so, do not tap: let the command time out."
    )
    ctx.say(
        f"About to switch the red pointer on and (1) run one list, {DRY_LOOPS} times round a "
        f"{mm:g} mm square, timed by the controller's own clock; (2) trace the square as one "
        f"fed list for {feed_s:g} s; (3) stop feeding it on purpose and watch the status for "
        f"up to {3 * packet_s + DRY_WATCH_EXTRA_S:.0f} s; (4) stop it and bring the beam home."
    )
    ctx.say("Jumps only: nothing that can emit is sent. Watch the red dot from step 3 on.")
    ctx.say("The command ends with the exit sequence, and its last line is its finding.")
    with ctx.link(closing_line=False) as link:
        ctx.wait_for_tap(link)
        link.red_light(True)
        # (1) How fast the board runs against the station's count, with a list that ends
        # by itself, as ``timing`` measures.
        took_s = _run_and_time(ctx, link, timed, "The timed list")
        if took_s > 0:
            slower = (took_s / expected_s - 1.0) * 100
            ctx.say(
                f"The station counted {expected_s:.4f} s for it: the controller runs "
                f"{abs(slower):.2f} % {'slower' if slower >= 0 else 'faster'} than the station "
                "counts."
            )
            if abs(slower) > 1e-6:
                packets = 100 / abs(slower)
                ctx.say(
                    f"At that rate the count of waiting packets is off by one after about "
                    f"{packets:.0f} packets ({packets * packet_s / 60:.0f} minutes of this "
                    f"square): the controller ends up holding "
                    f"{'one more' if slower >= 0 else 'one fewer'}."
                )
        else:
            ctx.say("The controller reported no time for the list, so the rate is not known.")
        # (2) The stream.
        link.start_trace(job, stream=True)
        _feed(ctx, link, feed_s)
        state = link.stream_fed
        if state is None:
            ctx.say(
                "The controller was seen not busy while it was still being fed, so the trace "
                "had already gone on as two lists. Nothing was learned about a feed that "
                "runs dry."
            )
            link.stop("doctor run-dry")
            ctx.say("When the feed ran dry the list: NOT KNOWN")
            return 1
        # (3) Starve it.
        link.starve_trace()
        starved_at = ctx.clock()
        fed, started_at, _, _ = state
        runs_out_at = started_at + lead_in_s + (fed - 1) * packet_s
        ctx.say(
            f"{fed} packets were fed. No more are sent from now. By the station's count the "
            f"controller runs out in {max(0.0, runs_out_at - starved_at):.1f} s. WATCH THE DOT."
        )
        statuses: dict[int, int] = {}
        ended_at: float | None = None
        while ctx.clock() < runs_out_at + DRY_WATCH_EXTRA_S:
            sample = link.poll()
            word = ctx.last_status()
            statuses[word] = statuses.get(word, 0) + 1
            if not sample.busy:
                ended_at = ctx.clock()
                break
            ctx.env.sleep(WAIT_STEP_S)
        seen = ", ".join(
            f"0x{word:04X} ({describe_status(word)}) {_times(count)}"
            for word, count in sorted(statuses.items())
        )
        ctx.say(f"Status words read since the feed was stopped: {seen}.")
        if ended_at is not None:
            late = ended_at - runs_out_at
            ctx.say(
                f"The controller stopped being busy {ended_at - starved_at:.2f} s after the "
                f"feed was stopped, {abs(late):.2f} s {'after' if late >= 0 else 'before'} "
                "the station's count said it would run out."
            )
        else:
            ctx.say(
                f"The controller still showed busy {DRY_WATCH_EXTRA_S:g} s after the station's "
                "count said it had run out. Its status cannot tell what the dot did."
            )
        # (4) The ordinary stop: StopExecute, ResetList, the harmless list. It comes before
        # the question (changed after review, 2026-11-20): nothing is left tracing, and the
        # link is not left in PREVIEW, while somebody types or nobody does.
        link.stop("doctor run-dry")
        busy = link.poll().busy
        ctx.say_reply("The stop was sent and the harmless list run")
        if busy:
            ctx.say("The controller still shows busy after the stop.")
        else:
            ctx.say("The stop was taken: the controller is not busy and the beam is home.")
        letter = _dry_finding(ctx, ended=ended_at is not None)
        told = _DRY_ANSWERS[letter]
        ctx.say(f"What the dot did: {told}.")
        verdict = f"{'ENDED' if ended_at is not None else 'STAYED BUSY'} ({told})"
        if letter == "m":
            # The one sight that breaks "red pointer and mirrors only": the board ran past
            # what it was fed, into whatever its memory held before.
            ctx.say(
                "THE CONTROLLER RAN PAST WHAT IT WAS FED, INTO OLDER MEMORY. A fed list that "
                "runs dry on this controller does not stay on the outline, and after a job "
                "the older memory could hold marks."
            )
            ctx.say(
                'DO NOT SET controller.preview_mode = "stream" ON THIS MACHINE. Write this '
                "run into the log."
            )
            ctx.say(f"When the feed ran dry the list: {verdict}. {DRY_MUST_NOT}.")
            return 1
        ctx.say(f"When the feed ran dry the list: {verdict}")
    return 0


def _arrow(ctx: _Context) -> int:
    _check_inside_window(_F_OUTLINE, ctx.config.field, "The letter F")
    ctx.say(
        "Seen from where you stand at the machine, a capital F that reads normally has the foot "
        "of its stem toward you and its two arms pointing to your right."
    )
    return _trace(ctx, _F_OUTLINE, f"a capital F, {ARROW_HEIGHT_MM:g} mm tall, at the centre")


def _run_and_time(ctx: _Context, link: SafeLink, job: CompiledJob, name: str) -> float:
    link.run_jump_list(job)
    ctx.wait_until_idle(link, 3 * job.est_seconds + 2.0)
    seconds = link.last_mark_time_s()
    words = _fmt_words(ctx.last_reply())
    ctx.say(f"{name} ran for {seconds:.3f} s (GetMarkTime answered {words}).")
    return seconds


def _timing(ctx: _Context) -> int:
    settings = ctx.config.controller
    lists = _timing_lists(settings, ctx.config.field)
    ctx.say(
        "About to switch the red pointer on and run two jump-only lists. Each moves the dot "
        f"{TIMING_SPAN_MM / 2:g} mm left of the centre, makes {lists.trips} jumps of "
        f"{TIMING_SPAN_MM:g} mm back and forth, and returns to the centre; the second has a "
        f"jump delay of {TIMING_JUMP_DELAY} counts after each jump."
    )
    ctx.say("Each list is timed by the controller's own clock (GetMarkTime). Nothing can emit.")
    with ctx.link() as link:
        ctx.wait_for_tap(link)
        link.red_light(True)
        plain = _run_and_time(ctx, link, lists.plain, "List 1")
        delayed = _run_and_time(ctx, link, lists.delayed, "List 2")
    if plain <= 0 or delayed <= plain:
        ctx.say("The controller reported times that cannot be used, so nothing was measured.")
        return 1
    tick = plain * 1000 * lists.speed_word / lists.distance_units
    unit_us = (delayed - plain) / (lists.jumps * TIMING_JUMP_DELAY) * 1e6
    ctx.say(
        f"List 1: {lists.jumps} jumps at speed count {lists.speed_word}, no jump delay: "
        f"{plain:.3f} s by the controller's own clock."
    )
    ctx.say(f"List 2: the same with a jump delay of {TIMING_JUMP_DELAY} counts: {delayed:.3f} s.")
    ctx.say(f"The dot moved for about {plain + delayed:.1f} s in all.")
    ctx.say(
        f"Speed unit: {tick:.3f} ms per count (the configuration says speed_tick_ms = "
        f"{settings.speed_tick_ms:g})."
    )
    ctx.say(f"Jump-delay unit: {unit_us:.1f} microseconds per count.")
    expected = [lists.distance_units * t / lists.speed_word / 1000 for t in (1.28, 1.0)]
    ctx.say(
        f"For comparison, list 1 would take {expected[0]:.2f} s at 1.28 ms per count and "
        f"{expected[1]:.2f} s at 1.00 ms per count."
    )
    return 0


def _stop_test(ctx: _Context) -> int:
    job = _stop_list(ctx.config.controller, ctx.config.field)
    ctx.say(
        "About to switch the red pointer on and start a long jump-only list (a 20 mm square, "
        f"about {job.est_seconds:.0f} s), then after {STOP_AFTER_S:g} s send the stop "
        "(StopExecute, oscillator off, outputs off) and read the status until it is not busy."
    )
    ctx.say("The rest of the exit sequence follows when the command closes. Nothing can emit.")
    statuses: list[tuple[float, int]] = []
    with ctx.link() as link:
        ctx.wait_for_tap(link)
        link.red_light(True)
        link.run_jump_list(job)
        start = ctx.clock()
        while ctx.clock() - start < STOP_AFTER_S:
            link.poll()
            statuses.append((ctx.clock() - start, ctx.last_status()))
            ctx.env.sleep(SAMPLE_PERIOD_S)
        stop_at = ctx.clock() - start
        link.stop("doctor stop-test")
        idle_at = None
        while ctx.clock() - start < stop_at + STOP_WAIT_S:
            sample = link.poll()
            statuses.append((ctx.clock() - start, ctx.last_status()))
            if not sample.busy:
                idle_at = ctx.clock() - start
                break
            ctx.env.sleep(WAIT_STEP_S)
    ctx.say(f"The list started at 0 ms; the stop was sent at {stop_at * 1000:.0f} ms.")
    if idle_at is None:
        ctx.say(f"The controller was still busy {STOP_WAIT_S * 1000:.0f} ms after the stop.")
        code = 1
    else:
        ctx.say(
            f"The controller stopped being busy at {idle_at * 1000:.0f} ms, "
            f"{(idle_at - stop_at) * 1000:.0f} ms after the stop was sent."
        )
        code = 0
    ctx.say("The status words read, in ms from the start of the list:")
    for at, word in statuses:
        ctx.say(f"{at * 1000:8.0f} ms  0x{word:04X} ({describe_status(word)})")
    return code


def _remark_test(ctx: _Context) -> int:
    seconds = ctx.args.seconds
    # A list of about a second, so that a replay shows as busy across many reads. Run once
    # from the centre, it is the trace's first list, which ends on a corner of the square.
    job = trace_job(_square_points(SQUARE_MM), ctx.config.controller, ctx.config.field)
    list_s = job.chunks[0].est_seconds
    ctx.say(
        f"About to switch the red pointer on and run, once, a list that traces a {SQUARE_MM:g} mm "
        f"square for about {list_s:.1f} s, leaving that list and the light in the "
        f"controller; then for {seconds:g} s nothing is sent but status and input reads."
    )
    pedal = ctx.config.pedal
    with ctx.link(closing_line=False) as link:
        ctx.wait_for_tap(link)
        link.red_light(True)
        link.run_jump_list(job)
        ctx.wait_until_idle(link, 3 * list_s + 2.0)
        assert ctx.log is not None
        traced = ctx.log.mark()
        ctx.say(
            "The square has been traced. The list and the red light are left in the controller."
        )
        ctx.say(
            "Now press the pedal for one second, wait five seconds, then press the Mark button on "
            "the head for one second, reaching from the side."
        )
        ctx.say(f"Watching for {seconds:g} s.")
        start = ctx.clock()
        previous: int | None = None
        busy = False
        replays = 0
        slot = 0
        try:
            while (now := ctx.clock()) < start + seconds:
                sample = link.poll()
                if previous is not None and sample.inputs != previous:
                    changes = _bit_changes(previous, sample.inputs, pedal)
                    ctx.say(f"{now - start:8.3f} s  {changes}")
                if sample.busy and not busy:
                    replays += 1
                    ctx.say(
                        f"{now - start:8.3f} s  the controller went busy by itself: it is "
                        "running a list again."
                    )
                busy = sample.busy
                previous = sample.inputs
                slot += 1
                ctx.sleep_until(start + slot * SAMPLE_PERIOD_S)
        except ControllerError as exc:
            sent_after = [
                data for direction, data in ctx.log.records_since(traced) if direction == "OUT"
            ]
            only_reads = ctx.log.dropped_since(traced) == 0 and all(
                len(data) == COMMAND_BYTES and decode_command(data)[0] == op.ReadPort
                for data in sent_after
            )
            ctx.say(
                f"The connection to the controller was lost after {ctx.clock() - start:.1f} s "
                f"of watching ({exc})."
            )
            if only_reads:
                ctx.say(
                    "Since the trace, nothing was sent but status reads: the list and the red "
                    "light were left in the controller."
                )
            else:
                ctx.say(
                    "Something other than status reads was sent after the trace; read the byte log."
                )
            ctx.say(f"Every byte is in {ctx.log.path}.")
            ctx.say(
                "The controller replayed the list by itself: NOT KNOWN, because the connection "
                "was lost."
            )
            return 1
        if replays:
            ctx.say(f"The controller went busy by itself {_times(replays)} while it was watched.")
        ctx.say(f"The controller replayed the list by itself: {'YES' if replays else 'NO'}")
    return 1 if replays else 0


_COMMANDS: dict[str, _Command] = {
    "connect": _Command(_connect, needs_pedal=False),
    "inputs": _Command(_inputs, needs_pedal=False),
    "pedal-learn": _Command(_pedal_learn, needs_pedal=False),
    "redlight": _Command(_redlight, needs_pedal=True),
    "square": _Command(_square, needs_pedal=True),
    "run-dry": _Command(_run_dry, needs_pedal=True),
    "arrow": _Command(_arrow, needs_pedal=True),
    "timing": _Command(_timing, needs_pedal=True),
    "stop-test": _Command(_stop_test, needs_pedal=True),
    "remark-test": _Command(_remark_test, needs_pedal=True),
}
"""The commands that open the controller. Only the first three exist before pedal-learn."""
