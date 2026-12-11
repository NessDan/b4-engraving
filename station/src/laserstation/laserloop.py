"""The laser thread: the only thread of the station that touches the laser's controller.

The contract is ``docs/superpowers/specs/contracts/station.md``, section "laserloop.py", with
``station-addendum.md`` section 2 (is the controller there?). ``LaserLoop`` owns a
``SafeLink``, a ``PedalMonitor`` and a ``Gate``. One iteration (``step``), every 10 ms:

1. **Link closed.** At most once a second ask ``present()`` (sysfs, never libusb) and keep
   track of how long the controller has been seen absent. When it appears, ``link.open()``.
   On success the gate gets ``Attached(fresh=...)``: fresh only if this service saw the
   controller absent for at least 5 s first. On failure, try again after 5 s. A link that
   does not count on this loop's clock is refused before it is opened, and the configured
   stall limit (``stall_limit_s``) is given to it first.
2. **Link open.** ``poll()``; then every reading the link has taken since the last turn
   (``drain_samples()``, its own poll last), in order, becomes a pedal level for the pedal
   monitor, whose events go to the gate. Readings taken before the monitor last started
   again are dropped. Then ``Tick``, then ``pump()``: ``PreviewStatus`` while it previews,
   ``EngraveFinished`` once the job ends. The Tick comes before the pump so that after a
   stall the gate stops the link before another chunk can start (changed after review:
   interlock D1 and D5, the designer's rulings 1 and 4). Readings that come more than
   ``debounce_s`` apart are counted; a few in a row, and the loop says the pedal cannot be
   read reliably (``PEDAL_READ_SLOWLY``).
   **A stall the link catches** by its own guard (longer than its ``stall_limit_s``,
   shorter than the gate's ``max_tick_gap_s``) the gate hears of at once, by a Tick marked
   ``stalled`` (changed for the owner's ruling 7 of 2026-11-16; the Tick used to be held
   back until the gate could see the gap itself): after the turn's poll and before its
   pedal readings, when the link has seen a stall since the last turn; before the Tick, the
   same; and when ``pump()`` or ``start_engrave()`` raises ``Stalled``. The gate then ends
   the engraving as its row 33b says (SPENT, "interrupted", "The station stalled while
   engraving.") or the red dot as row 33 says, before a pedal reading of that turn could
   say the pedal was lost. Nothing resumes.
   **The clock** is ``boot_clock`` unless given: ``CLOCK_BOOTTIME`` on Linux, so that a
   suspended machine is a stall (the owner's ruling 7).
3. **Messages from the supervisor:** an offer (``prepare`` verifies the bytes, then the gate's
   ``Offer``), a withdrawal (the gate's ``Withdraw``, then ``forget``), a journal answer.
   Each journal request is numbered (``request_journal(job, number)``) and its answer names
   the number (``journal_result(digest, ok, number)``): only the answer to the request of the
   hold in progress counts, so a late answer to an earlier hold can never start a later one.
4. **The gate's actions**, carried out in order. ``StartEngrave``'s permit goes straight to
   ``SafeLink.start_engrave``; nothing happens between the gate's decision and that call
   but one read-only check that can only refuse (below). Since the owner's decision of
   2026-11-16 that decision is the release after a completed hold (the gate's RELEASING
   state): the journal request of the hold counts until the release, and a journal answer
   that comes after the hold completed still counts.
   **The lift fires only under LIFT** (2026-11-18, M1 of the review of 1289113): the
   screen is the station's only indicator, and a screen whose feeder stalled during a
   hold left HOLD lit while the lift fired. So with a screen configured the loop first
   asks ``screen_shows_lift(since, lifted_at)`` whether LIFT was on the glass for this
   hold when the foot came up: ``since`` is the start of the turn in which the gate
   entered RELEASING (the heartbeat of the first snapshot that says so), ``lifted_at``
   the release's own time (the permit's ``issued_at``, the first reading of the pedal
   up). An answer that is not True, or a question that raises,
   gives the gate ``EngraveRefused`` (``SCREEN_DID_NOT_SHOW_LIFT``) before the link is
   asked: nothing is sent, and the gate's row 24 drops the permit on its way to ARMED.
5. **Errors.** A ``ControllerError`` (or an ``InterlockError``, logged at the highest level,
   or any bug) is a link fault: the gate gets ``LinkFault``, the link is closed, and if the
   controller is gone the gate gets ``Detached``. A link that failed is not opened again
   until the controller has been seen gone: a link fault clears only by switching the laser
   off and on.
   **A failed transfer** (after review, 2026-11-18) closes the transport, so the closed link
   could send no exit sequence. If it says its oscillator-on may still be in force
   (``oscillator_may_be_open``) and the controller is still there, the loop makes one
   bounded, best-effort attempt to put the controller in its safe state through
   ``safeoff``'s own routine (``make_safe``: a new link from ``make_link``, opened and
   closed, waited for at most ``SAFE_OFF_LIMIT_S``). The gate stays in FAULT and the wait
   for the controller to be seen gone stands, whatever the attempt gives.
6. **Heartbeat.** Each iteration stamps the time in ``snapshot``; one longer than 100 ms is
   logged.

The pedal monitor is started again when a job is armed (ARMED entered from IDLE or SPENT),
when the gate leaves FAULT, and when the link opens, so a press begun before a job was armed
can never complete in it. A return to ARMED from PREVIEW, HOLDING, RELEASING or STARTING does
not start it again: the press of a hold cannot end as a TAP, LOST already forgets a press, and
the TAP that ends a preview has ended its press; started again with the foot down, the monitor would
not believe the pedal for the rest of the session (interlock D3, the designer's ruling 4). A
pedal that reads pressed when the monitor starts is reported (``PEDAL_HELD_AT_START``).

This loop never makes a ``Permit`` and never calls a transport: only ``SafeLink`` writes to the
controller. What it tells the supervisor goes on ``reports`` as ``LoopReport``; the supervisor
writes the audit records, so that no database write ever stalls this thread.
"""

from __future__ import annotations

import logging
import math
import os
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from laserstation.errors import ConfigError, InterlockError, PlanError, StationError
from laserstation.interlock import (
    Attached,
    Detached,
    EngraveFinished,
    EngraveRefused,
    EngraveStarted,
    Event,
    Gate,
    GateConfig,
    GateState,
    JournalFailed,
    JournalReady,
    LinkFault,
    Offer,
    Pedal,
    PedalConfig,
    PedalEvent,
    PedalEventKind,
    PedalMonitor,
    PreviewStatus,
    Report,
    RequestJournal,
    Shutdown,
    StartEngrave,
    StartPreview,
    StopLink,
    Tick,
    Withdraw,
    level_of,
)
from laserstation.lmc.corfile import CorTable, read_cor
from laserstation.lmc.link import (
    LinkMode,
    SafeLink,
    Stalled,
    StartRefused,
    boot_clock,
    check_stall_limit,
)
from laserstation.model import Activity, FieldCalibration, Job, MarkLimits, Permit, PortSample

if TYPE_CHECKING:
    from laserstation.jobs.worker import Prepared

STEP_S = 0.01
"""One iteration every 10 ms."""
PRESENCE_EVERY_S = 1.0
ABSENCE_POLL_S = 0.05
"""While waiting for a disconnected controller to vanish from sysfs, poll faster than 1 s so a
normal switch-off does not linger in link-fault for a full second."""
FRESH_ABSENCE_S = 5.0
"""A controller is fresh only after this service saw it absent for at least this long."""
OPEN_RETRY_S = 5.0
SAFE_OFF_LIMIT_S = 2.0
"""How long the loop waits for its one attempt to put the controller in its safe state after
a failed transfer (step 5). An open and a close take well under a second on a board that
answers; this, with the failed transfer's own USB timeout, stays inside the watchdog's 5 s."""
SLOW_STEP_S = 0.1
"""An iteration longer than this is logged."""
SLOW_READS_IN_A_ROW = 3
"""This many gaps of more than ``debounce_s`` between two readings of the pedal, in a row,
and the pedal cannot be read reliably (interlock D5). "In a row" means with no stretch
between them long enough for a gesture: ``up_before_s + hold_s`` without such a gap. A press
with such a gap inside it can be neither a tap nor a hold (pedal rule 2), so a link that
makes them that often makes every gesture fail. After such a stretch the pedal reads well
again."""

SYSFS_USB_DEVICES = "/sys/bus/usb/devices"
CONTROLLER_VENDOR = "9588"
CONTROLLER_PRODUCT = "9899"

# The loop's own report kinds. Every other kind is the gate's ``Report`` kind.
TAP = "tap"
HOLD = "hold"
OPEN_FAILED = "open_failed"
"""The controller is on USB but could not be opened. Tried again after 5 s."""
OFFER_FAILED = "offer_failed"
"""``SafeLink.prepare`` refused the job's bytes: it must not be offered again."""
OFFER_NOT_POSSIBLE = "offer_not_possible"
"""The job could not be offered now (laser off, another job loaded). It stays waiting."""
INTERLOCK_ERROR = "interlock_error"
STOPPED = "stopped"
PEDAL_READ_SLOWLY = "pedal_read_slowly"
"""The pedal's readings come too far apart for a gesture to be recognised (interlock D5)."""
PEDAL_HELD_AT_START = "pedal_held_at_start"
"""The pedal read pressed when the monitor started, so it is not believed until the monitor
starts again: at the next arming, the next power-on, or on leaving a fault (interlock D3)."""

PEDAL_READ_SLOWLY_TEXT = (
    "The pedal cannot be read reliably: its readings come too far apart, so taps and holds "
    "may be missed."
)
PEDAL_HELD_AT_START_TEXT = "The pedal was held down when the job was armed, so it is ignored."
SCREEN_DID_NOT_SHOW_LIFT = (
    "The screen was not showing LIFT when your foot came up, so nothing was engraved: tap, "
    "then hold again."
)
"""Why the loop refused a start itself (2026-11-18, M1): the screen did not confirm that LIFT
was on the glass for this hold. Nothing was sent; the gate's row 24 takes it to ARMED."""

Redeem = Callable[[Permit, str, float], bool]
MakeLink = Callable[[Redeem], SafeLink]

_LOG = logging.getLogger(__name__)

_JOBLESS = frozenset({GateState.OFFLINE, GateState.IDLE, GateState.SPENT, GateState.FAULT})
_OPEN_MODES = frozenset({LinkMode.IDLE, LinkMode.PREVIEW, LinkMode.ENGRAVING})
_IN_A_HOLD = frozenset({GateState.HOLDING, GateState.RELEASING})
"""One hold, from the press to the release (the owner's decision of 2026-11-16): its journal
request is answered for as long as the gate is in one of these."""

DIFFERENT_CLOCKS = (
    "The laser link does not count time on the laser loop's clock, so it was not opened."
)
"""Why a link is refused before it is opened: the gate takes the pedal's times from the
link's clock and its Ticks from the loop's, and a permit's age is judged on the link's."""
STALL_LIMIT_TOO_SHORT = (
    "The laser link's stall limit is not above the pedal's debounce time, so it was not opened."
)
"""Why a link is refused before it is opened (``lmc.md``: once the configured limit reaches
the link, a limit not above ``debounce_s`` must be refused). Such a limit calls an ordinary
gap between two pedal readings a stall; the stall confirmation of 2026-11-16 found it could
stop the red dot while the hold still completed."""


# ------------------------------------------------------------------ is it there?


def controller_in_sysfs(root: str | os.PathLike[str] = SYSFS_USB_DEVICES) -> bool:
    """Whether the running controller (USB ``9588:9899``) is listed under ``root``.

    Reads sysfs only, never libusb. Another product of the same vendor is not the running
    controller and does not count. A folder that cannot be read counts as nothing there.
    """
    try:
        entries = list(os.scandir(root))
    except OSError:
        return False
    for entry in entries:
        folder = Path(entry.path)
        if _sysfs_word(folder / "idVendor") != CONTROLLER_VENDOR:
            continue
        if _sysfs_word(folder / "idProduct") == CONTROLLER_PRODUCT:
            return True
    return False


def _sysfs_word(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii")[:16].strip().lower()
    except (OSError, UnicodeDecodeError):
        return None


def load_correction(field: FieldCalibration) -> CorTable | None:
    """The lens correction table the configuration names, checked again against its
    SHA-256. ``ConfigError`` if it cannot be read or has changed."""
    if field.cor_file is None:
        return None
    table = read_cor(field.cor_file)
    if table.sha256 != field.cor_sha256:
        raise ConfigError("The lens correction file has changed since it was configured.")
    return table


# ------------------------------------------------------------------- the types


@dataclass(frozen=True)
class ArmedJob:
    """A job the supervisor offers to the gate: its bytes, verified again by ``prepare``."""

    job: Job
    prepared: Prepared
    limits: MarkLimits

    @property
    def digest(self) -> str:
        """The mark job's digest: what the gate arms and the permit names."""
        return self.prepared.mark.digest


@dataclass(frozen=True)
class LoopReport:
    """One thing the laser loop tells the supervisor. Also an audit record."""

    kind: str
    """The gate's ``Report`` kind, or one of this module's own (``TAP``, ``OPEN_FAILED``...)."""
    detail: str = ""
    at: float = 0.0
    """The loop's clock when it happened."""
    job_digest: str | None = None
    """The job the gate held before or after the event, or the job an offer was about."""
    from_state: GateState = GateState.OFFLINE
    gate_state: GateState = GateState.OFFLINE
    """The gate's state before and after the event that caused this report."""
    fresh: bool | None = None
    """For ``attached``: whether the controller had been seen absent for 5 s first."""


@dataclass(frozen=True)
class LoopSnapshot:
    """What the laser loop looks like after its last iteration. Replaced whole, never changed."""

    heartbeat: float | None
    """The loop's clock at the start of its last iteration; None before the first."""
    gate_state: GateState
    fault_kind: str | None
    job_digest: str | None
    deadline: float | None
    """When the gate's current state times out or completes (the gate's ``deadline()``)."""
    seconds_left: float | None
    link_mode: LinkMode
    progress: float | None
    """0..1 while engraving."""
    warmup_left_s: float | None
    """Seconds of warm-up left since the controller appeared; None while it is not there."""
    stopped: bool
    pedal_trusted: bool | None = None
    """False while the pedal is not believed because it read pressed when the monitor last
    started (interlock D3); None before the first reading since then, or with no pedal."""
    pedal_reads_slow: bool = False
    """True while the pedal's readings come too far apart for a gesture (interlock D5)."""

    @property
    def laser_connected(self) -> bool:
        return self.link_mode in _OPEN_MODES


@dataclass(frozen=True)
class _OfferMessage:
    armed: ArmedJob
    origin: Literal["power_on", "local"]


@dataclass(frozen=True)
class _WithdrawMessage:
    reason: str


@dataclass(frozen=True)
class _JournalMessage:
    job_digest: str
    ok: bool
    request: int


@dataclass(frozen=True)
class _ResetLinkMessage:
    reason: str


_Message = _OfferMessage | _WithdrawMessage | _JournalMessage | _ResetLinkMessage


class _ActionFailed(Exception):
    """A link action failed while the gate's actions were carried out. Carries the cause."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.cause = cause


class _PrepareAborted(Exception):
    """``request_stop`` was set while ``SafeLink.prepare`` was verifying chunks."""


# ---------------------------------------------------------------------- the loop


class LaserLoop:
    """The laser thread. ``offer``, ``withdraw``, ``journal_result`` and ``request_stop`` may
    be called from any thread; ``run`` and ``step`` only from the laser thread."""

    def __init__(
        self,
        *,
        make_link: MakeLink,
        present: Callable[[], bool],
        pedal: PedalConfig | None,
        gate: GateConfig,
        request_journal: Callable[[Job, int], None],
        reports: queue.Queue[object],
        clock: Callable[[], float] = boot_clock,
        sleep: Callable[[float], None] = time.sleep,
        stall_limit_s: float | None = None,
        screen_shows_lift: Callable[[float, float], bool] | None = None,
    ) -> None:
        """``clock``: ``boot_clock`` unless given (``time.monotonic`` until the owner's
        ruling 7 of 2026-11-16). Every link must count on this same clock (compared with
        ``==``), or it is refused before it is opened.

        ``stall_limit_s``: the station's ``controller.stall_limit_s``, given to every link
        before it is opened (``SafeLink.set_stall_limit``); None leaves the link's own. It is
        held to the link's check and must be above the pedal's ``debounce_s`` (ConfigError);
        a link whose limit is not above it is refused before it is opened.

        ``screen_shows_lift`` (2026-11-18, M1): the screen's own answer to "was LIFT on the
        glass, for the hold whose RELEASING began at ``since``, when the foot came up at
        ``lifted_at``?" (both on the loop's clock), asked at the lift before the link
        (step 4). It must return at once and never block. None: no screen is configured,
        and nothing is asked."""
        self._make_link = make_link
        self._present = present
        self._pedal = pedal
        self._gate_config = gate
        if pedal is None:
            self._gate = Gate(gate)
        else:  # the release window must end before a foot kept down reads as stuck
            self._gate = Gate(gate, hold_s=pedal.hold_s, stuck_s=pedal.stuck_s)
        if stall_limit_s is not None:
            stall_limit_s = check_stall_limit(stall_limit_s)
            if pedal is not None and not stall_limit_s > pedal.debounce_s:
                raise ConfigError(
                    "The laser link's stall limit must be above the pedal's debounce time."
                )
        self._stall_limit_s = stall_limit_s
        self._monitor = PedalMonitor(pedal) if pedal is not None else None
        self._request_journal = request_journal
        self._screen_shows_lift = screen_shows_lift
        self._reports = reports
        self._clock = clock
        self._sleep = sleep
        self._inbox: queue.SimpleQueue[_Message] = queue.SimpleQueue()
        self._stop_asked = threading.Event()
        self._stopped = False
        self._link: SafeLink | None = None
        self._armed: ArmedJob | None = None
        """The job prepared on the link and offered to the gate."""
        self._absent_first: float | None = None
        self._absent_last: float | None = None
        self._next_presence_at = -math.inf
        self._next_open_at = -math.inf
        self._wait_for_absence = False
        self._attached_at: float | None = None
        self._progress: float | None = None
        self._journal_asked = 0
        """How many journal requests this loop has made; each is numbered by this count."""
        self._journal_waiting: int | None = None
        """The number of the request the current hold waits on; None outside a hold."""
        self._turn_at: float | None = None
        """The start of the turn under way: the heartbeat its snapshot will carry."""
        self._releasing_since: float | None = None
        """The start of the turn in which the gate entered RELEASING; None outside it. The
        screen must show LIFT decided from a snapshot of that turn or a later one (M1)."""
        self._reset_at = -math.inf
        """When the monitor last started again. A reading the link took before then (during
        ``open()``, or earlier in the turn of an arming) is dropped, never fed late. A reading
        older than the one before it is not dropped: time going back is the monitor's
        ``ValueError``, a fault, as it always was."""
        self._last_reading_at: float | None = None
        """The time of the monitor's last reading since its last reset."""
        self._slow_run = 0
        """Readings in a row, each more than debounce_s after the one before."""
        self._slow_seen_at: float | None = None
        """When the last such reading came."""
        self._reads_slow = False
        self._untrusted_reported = False
        self._last_tick_at: float | None = None
        """When the gate was last given a Tick."""
        self._snapshot = LoopSnapshot(
            heartbeat=None,
            gate_state=GateState.OFFLINE,
            fault_kind=None,
            job_digest=None,
            deadline=None,
            seconds_left=None,
            link_mode=LinkMode.CLOSED,
            progress=None,
            warmup_left_s=None,
            stopped=False,
        )

    # ------------------------------------------------------------ any thread

    def offer(self, armed: ArmedJob, origin: Literal["power_on", "local"]) -> None:
        self._inbox.put(_OfferMessage(armed, origin))

    def withdraw(self, reason: str) -> None:
        self._inbox.put(_WithdrawMessage(reason))

    def reset_link(self, reason: str) -> None:
        """Close any idle/armed/previewing link so the next open reloads field and .cor."""
        self._inbox.put(_ResetLinkMessage(reason))

    def journal_result(self, job_digest: str, ok: bool, request: int) -> None:
        """The supervisor's answer to journal request number ``request``. Only the answer to
        the request of the hold in progress counts; any other is dropped."""
        self._inbox.put(_JournalMessage(job_digest, ok, request))

    def request_stop(self) -> None:
        self._stop_asked.set()

    @property
    def snapshot(self) -> LoopSnapshot:
        return self._snapshot

    # --------------------------------------------------------- the laser thread

    def run(self) -> None:
        """Iterate every 10 ms until asked to stop; then the exit sequence."""
        _LOG.info("The laser loop started.")
        try:
            while not self._stopped:
                started = self._clock()
                self.step()
                if self._stopped:
                    break
                self._sleep(max(0.0, STEP_S - (self._clock() - started)))
        finally:
            if not self._stopped:
                self._shut_down()
        _LOG.info("The laser loop stopped.")

    def step(self) -> None:
        """One iteration. Tests call this directly."""
        now = self._clock()
        self._turn_at = now
        if self._stopped:
            self._publish(now)
            return
        if self._stop_asked.is_set():
            self._shut_down()
            return
        try:
            if self._link is None:
                self._while_closed(now)
            else:
                self._while_open()
            self._take_messages()
        except _ActionFailed as failed:
            self._link_failed(failed.cause)
        except Exception as error:
            self._link_failed(error)
        self._publish(self._turn_at)
        took = self._clock() - now
        if took > SLOW_STEP_S:
            _LOG.warning("One turn of the laser loop took %.0f ms.", took * 1000)

    # ------------------------------------------------------------ step 1

    def _while_closed(self, now: float) -> None:
        if now >= self._next_presence_at:
            interval = ABSENCE_POLL_S if self._wait_for_absence else PRESENCE_EVERY_S
            self._next_presence_at = now + interval
            if not self._is_present():
                self._note_absent(now)
                self._wait_for_absence = False
                if self._gate.state is not GateState.OFFLINE:
                    self._feed(Detached(now))
            elif not self._wait_for_absence and now >= self._next_open_at:
                self._open(now)
        self._tick()

    def _is_present(self) -> bool:
        try:
            return bool(self._present())
        except Exception:
            _LOG.exception("Could not tell whether the laser's controller is there.")
            return False

    def _note_absent(self, now: float) -> None:
        if self._absent_first is None:
            self._absent_first = now
        self._absent_last = now

    def _absent_long_enough(self) -> bool:
        first, last = self._absent_first, self._absent_last
        return first is not None and last is not None and last - first >= FRESH_ABSENCE_S

    def _open(self, now: float) -> None:
        if self._monitor is None:
            return  # the pedal has not been learned: nothing may be opened
        fresh = self._absent_long_enough()
        link: SafeLink | None = None
        try:
            link = self._make_link(self._gate.redeem)
            self._fit(link)
            link.open()
        except Exception as error:
            if link is not None:
                _close_quietly(link)
            self._next_open_at = now + OPEN_RETRY_S
            sentence = _sentence(error, "The laser's controller could not be opened.")
            _LOG.error("The laser's controller could not be opened: %s", sentence)
            self._report(OPEN_FAILED, sentence)
            return
        self._link = link
        self._absent_first = self._absent_last = None
        at = self._clock()
        self._slow_run, self._slow_seen_at, self._reads_slow = 0, None, False  # a new link
        self._reset_monitor(at)
        _LOG.info("The laser's controller is connected (fresh: %s).", fresh)
        self._feed(Attached(at, fresh))

    def _fit(self, link: SafeLink) -> None:
        """Before ``open()``: refuse a link that does not count on this loop's clock, give
        it the configured stall limit, and refuse one whose limit is not above the pedal's
        debounce time. ``ConfigError`` with a plain sentence; the link is then not opened
        (``_open`` reports it and tries again later)."""
        if link.clock != self._clock:
            raise ConfigError(DIFFERENT_CLOCKS)
        if self._stall_limit_s is not None:
            link.set_stall_limit(self._stall_limit_s)
        pedal = self._pedal
        if pedal is not None and not link.stall_limit_s > pedal.debounce_s:
            raise ConfigError(STALL_LIMIT_TOO_SHORT)
        if pedal is not None:
            # The start's own gap limit (the verifiers' start attack D1 of 2026-11-17): the
            # pedal monitor calls a silence over max_sample_gap_s LOST, which ends any job
            # (ruling 9). A start across such a gap is refused, not started and cut off.
            link.set_start_gap_limit(pedal.max_sample_gap_s)

    def _reset_monitor(self, now: float) -> None:
        """Start the pedal monitor again. Readings the link took before ``now`` (during
        ``open()``, or earlier in this turn) are then dropped, never fed late."""
        monitor = self._monitor
        if monitor is None:
            return
        monitor.reset(now)
        self._reset_at = now
        self._last_reading_at = None  # the silence across a reset is not a slow reading
        self._untrusted_reported = False

    # ------------------------------------------------------------ step 2

    def _while_open(self) -> None:
        link = self._require_link()
        link.poll()
        # A stall since the last turn that the link's guard has seen (its poll is the first
        # transfer after it): the gate hears of it before any pedal reading of this turn, so
        # the work ends as a stall and not as a pedal that could not be read (the owner's
        # ruling 7 of 2026-11-16).
        if link.stalled:
            self._tick(stalled=True)
        # Every reading the link took since the last turn, in order, its own poll() last
        # (interlock D5): readings taken inside pump, stop and the starts included, so the
        # monitor sees no gap longer than a few USB transfers, whatever the link was doing.
        self._feed_readings(link.drain_samples())
        # The Tick before the pump (interlock D1, the designer's ruling 1): after a stall the
        # gate stops the link before the pump can start another chunk. A stall that begins
        # after the Tick is the link's to catch: it starts nothing more and raises Stalled.
        self._tick(stalled=link.stalled)
        if link.mode in (LinkMode.PREVIEW, LinkMode.ENGRAVING):
            try:
                result = link.pump()
            except Stalled as stalled:
                self._link_stalled(stalled)
                return
            if result.activity is Activity.PREVIEWING:
                self._feed(PreviewStatus(self._clock(), result.loops))
            elif result.activity is Activity.MARKING:
                self._progress = result.progress
            if result.finished:
                self._progress = None
                self._feed(EngraveFinished(self._clock()))

    def _require_link(self) -> SafeLink:
        link = self._link
        if link is None:
            raise _ActionFailed(StationError("The laser's controller is not connected."))
        return link

    def _tick(self, *, stalled: bool = False) -> None:
        """Give the gate its Tick. ``stalled``: the link's guard has caught a stall the gate
        may not see by the Ticks' times (longer than the link's ``stall_limit_s``, shorter
        than the gate's ``max_tick_gap_s``); the gate then ends the work by its stall rows at
        once: 33b for an engraving (SPENT, "interrupted", "The station stalled while
        engraving."), 33 for the red dot (ARMED, "preview_off"). Changed for the owner's
        ruling 7 of 2026-11-16: the Tick was held back until the gate saw the gap itself, and
        meanwhile a pedal reading lost in the stall would have ended the job as a pedal that
        could not be read (row 31b)."""
        self._feed(self._next_tick(stalled=stalled))

    def _next_tick(self, *, stalled: bool) -> Tick:
        now = self._clock()
        self._last_tick_at = now
        return Tick(now, stalled=stalled)

    def _link_stalled(self, stalled: Stalled) -> None:
        """The link stopped the engraving or the red dot because the station stalled: inside
        this turn after the gate's Tick, or earlier for longer than the link's stall limit
        but not the gate's (interlock D1, the confirmation of 2026-11-16). It has made the
        board safe by its stop path, dropped the job and is IDLE: nothing can resume. It is
        the gate that ends a job, so it is told at once by a Tick marked ``stalled``."""
        self._progress = None
        _LOG.warning("The laser link stopped: %s", _sentence(stalled, "The station stalled."))
        self._tick(stalled=True)

    def _feed_readings(self, samples: tuple[PortSample, ...]) -> None:
        """Give the monitor each reading in order, and the gate each event it completes. A
        reading taken before the monitor last started again is dropped."""
        monitor, cfg = self._monitor, self._pedal
        assert monitor is not None
        assert cfg is not None
        for sample in samples:
            if sample.at < self._reset_at:
                continue
            self._note_gap(sample.at, cfg)
            for event in monitor.sample(level_of(sample.inputs, cfg), sample.at):
                if event.kind in (PedalEventKind.TAP, PedalEventKind.HOLD):
                    self._report_pedal(event)
                self._feed(Pedal(event))
        if monitor.trusted is False and not self._untrusted_reported:
            self._untrusted_reported = True
            _LOG.warning("The pedal read pressed when its monitor started; it is ignored.")
            self._report(PEDAL_HELD_AT_START, PEDAL_HELD_AT_START_TEXT)

    def _note_gap(self, at: float, cfg: PedalConfig) -> None:
        """Count readings that come more than debounce_s apart (interlock D5). A few in a row
        mean the pedal cannot be read reliably: no gesture can be recognised, and the operator
        is told so, in place of a fault that would blame the pedal."""
        previous, self._last_reading_at = self._last_reading_at, at
        if previous is None:
            return
        gap = at - previous
        stretch = cfg.up_before_s + cfg.hold_s  # room for a whole gesture
        seen = self._slow_seen_at
        if gap <= cfg.debounce_s:
            if seen is not None and at - seen > stretch:
                self._slow_run = 0
                if self._reads_slow:
                    self._reads_slow = False
                    _LOG.info("The pedal is read often enough again.")
            return
        self._slow_run = 1 if seen is None or at - seen > stretch else self._slow_run + 1
        self._slow_seen_at = at
        if not self._reads_slow:
            _LOG.info("Two readings of the pedal came %.0f ms apart.", gap * 1000)
        if self._slow_run >= SLOW_READS_IN_A_ROW and not self._reads_slow:
            self._reads_slow = True
            _LOG.warning(
                "The pedal cannot be read reliably: %d readings in a row came more than "
                "%.0f ms apart, the last %.0f ms.",
                self._slow_run,
                cfg.debounce_s * 1000,
                gap * 1000,
            )
            self._report(PEDAL_READ_SLOWLY, PEDAL_READ_SLOWLY_TEXT)

    # ------------------------------------------------------------ step 3

    def _take_messages(self) -> None:
        while True:
            try:
                message = self._inbox.get_nowait()
            except queue.Empty:
                return
            if isinstance(message, _OfferMessage):
                self._take_offer(message.armed, message.origin)
            elif isinstance(message, _WithdrawMessage):
                self._feed(Withdraw(self._clock(), message.reason))
            elif isinstance(message, _ResetLinkMessage):
                self._take_reset_link(message.reason)
            else:
                self._take_journal_answer(message)

    def _take_reset_link(self, reason: str) -> None:
        """Disconnect an idle/armed/previewing link so the next open reloads field and .cor."""
        if self._gate.state in (
            GateState.HOLDING,
            GateState.RELEASING,
            GateState.STARTING,
            GateState.ENGRAVING,
        ):
            return
        if self._link is None:
            return
        _LOG.info("Resetting laser link: %s", reason)
        now = self._clock()
        self._feed(Detached(now))
        _close_quietly(self._link)
        self._link = None
        self._armed = None
        self._absent_first = None
        self._absent_last = None
        self._next_open_at = now + 0.5

    def _take_journal_answer(self, message: _JournalMessage) -> None:
        """A journal answer counts only for the hold whose request it answers. An answer to
        an earlier hold (a slow disk) must never let a later hold engrave unrecorded."""
        waiting = self._journal_waiting
        if waiting is None or message.request != waiting:
            _LOG.warning("An answer from the job database was for an earlier hold; it was ignored.")
            return
        self._journal_waiting = None
        if message.ok:
            self._feed(JournalReady(self._clock(), message.job_digest))
        else:
            self._feed(JournalFailed(self._clock()))

    def _take_offer(self, armed: ArmedJob, origin: Literal["power_on", "local"]) -> None:
        link = self._link
        why = None
        if link is None:
            why = "The laser is switched off, so the job could not be armed."
        elif self._armed is not None or self._gate.state not in (GateState.IDLE, GateState.SPENT):
            why = "Another job is loaded or the laser is busy, so the job could not be armed."
        elif link.mode is not LinkMode.IDLE:
            why = "The laser is busy, so the job could not be armed."
        if link is None or why is not None:
            self._report(OFFER_NOT_POSSIBLE, why or "", job_digest=armed.digest)
            return
        last_beat = self._clock()

        def keep_alive() -> None:
            nonlocal last_beat
            if self._stop_asked.is_set():
                raise _PrepareAborted
            at = self._clock()
            if at - last_beat >= 0.05:
                last_beat = at
                self._turn_at = at
                self._publish(at)

        try:
            prepared = armed.prepared
            link.prepare(
                prepared.mark,
                prepared.preview,
                prepared.plan,
                armed.limits,
                on_progress=keep_alive,
            )
        except _PrepareAborted:
            return
        except PlanError as error:
            sentence = _sentence(error, "The job's bytes were refused.")
            _LOG.error("The laser link refused a job's bytes: %s", sentence)
            self._report(OFFER_FAILED, sentence, job_digest=armed.digest)
            return
        # link.prepare() verifies every compiled byte in pure Python and can take multiple seconds
        # on a Pi for large jobs. Refresh the turn heartbeat and gate tick clock while still in
        # IDLE/SPENT so neither the watchdog nor the auto-preview stall guard trips.
        self._turn_at = self._clock()
        self._tick()
        self._armed = armed
        self._feed(Offer(self._clock(), armed.digest, origin))

    # ------------------------------------------------------------ step 4

    def _feed(self, first: Event) -> None:
        """Give the gate an event and carry out its actions in order, and the same for the
        events those actions lead to. A link action that fails stops the other link actions
        of that turn; the reports still go out, then the failure is raised."""
        pending: deque[Event] = deque([first])
        failure: BaseException | None = None
        while pending:
            event = pending.popleft()
            before = self._gate.state
            digest = self._gate.job_digest
            if isinstance(event, Offer):
                digest = event.job_digest
            actions = self._gate.handle(event)
            after = self._gate.state
            digest = self._gate.job_digest or digest
            for action in actions:
                if isinstance(action, Report):
                    self._report_gate(action, event, before, after, digest)
                    continue
                if failure is not None:
                    continue
                try:
                    follow = self._carry_out(action)
                except _ActionFailed as failed:
                    failure = failed.cause
                    continue
                except Exception as error:
                    failure = error
                    continue
                if follow is not None:
                    pending.append(follow)
            self._after_gate_moved(event, before, after)
        if failure is not None:
            raise _ActionFailed(failure)

    def _carry_out(self, action: object) -> Event | None:
        if isinstance(action, StartEngrave):
            return self._start_engrave(action.permit)
        if isinstance(action, StartPreview):
            self._require_link().start_preview()
            return None
        if isinstance(action, StopLink):
            self._stop_link(action.reason)
            return None
        if isinstance(action, RequestJournal):
            return self._ask_journal(action.job_digest)
        _LOG.error("The gate asked for something the laser loop does not know: %r", action)
        return None

    def _start_engrave(self, permit: Permit) -> Event:
        """Hand the permit to the link, straight from the gate's StartEngrave: nothing comes
        in between. Its answer goes back to the gate: started, refused (nothing that can
        emit was sent; a refusal for a stall says to tap and hold again), or stalled."""
        link = self._link
        if link is None:
            return EngraveRefused(self._clock(), "The laser's controller is not connected.")
        if not self._lift_on_screen(permit.issued_at):
            # The one check before the link (M1): read-only, and it can only refuse. The
            # permit never reaches the link; row 24 drops it.
            _LOG.warning("The start was refused: the screen did not confirm LIFT.")
            return EngraveRefused(self._clock(), SCREEN_DID_NOT_SHOW_LIFT)
        try:
            link.start_engrave(permit)
        except StartRefused as refused:
            return EngraveRefused(self._clock(), _sentence(refused, "The start was refused."))
        except Stalled as stalled:
            # A stall inside the first list's ExecuteList, after the board took it (the
            # owner's ruling 7 of 2026-11-16): the link has stopped the list at once and is
            # IDLE. The permit was redeemed, so the stalled Tick ends the job by row 33b
            # (SPENT, "interrupted"); it is not a link fault and needs no power cycle.
            self._progress = None
            _LOG.warning("The laser link stopped: %s", _sentence(stalled, "The station stalled."))
            return self._next_tick(stalled=True)
        return EngraveStarted(self._clock())

    def _lift_on_screen(self, lifted_at: float) -> bool:
        """Whether the screen confirms that LIFT was on the glass for this hold when the foot
        came up at ``lifted_at`` (2026-11-18, M1). True with no screen configured. Only an
        answer that is True counts; a question that raises is a no, never a link fault."""
        ask = self._screen_shows_lift
        if ask is None:
            return True
        since = self._releasing_since
        if since is None:
            return False
        try:
            return ask(since, lifted_at) is True
        except Exception:
            _LOG.exception("The screen could not say whether it shows LIFT.")
            return False

    def _stop_link(self, reason: str) -> None:
        link = self._link
        self._progress = None
        if link is None or link.mode not in _OPEN_MODES:
            return  # a closed link or one in fault has already run its exit sequence
        link.stop(reason)

    def _ask_journal(self, job_digest: str) -> Event | None:
        armed = self._armed
        if armed is None or armed.digest != job_digest:
            _LOG.error("The gate asked to record a job that is not the one loaded.")
            return JournalFailed(self._clock())
        self._journal_asked += 1
        self._journal_waiting = self._journal_asked
        # The snapshot says HOLDING before the supervisor can see the request (the verifiers'
        # start attack D2 of 2026-11-17): the supervisor shows the hold on the lamps and the
        # screen before it answers, and it reads the state from this snapshot, which was
        # otherwise published only at the end of the turn.
        self._publish(self._snapshot.heartbeat or self._clock())
        try:
            self._request_journal(armed.job, self._journal_asked)
        except Exception:
            _LOG.exception("The request to record the job could not be passed on.")
            self._journal_waiting = None
            return JournalFailed(self._clock())
        return None

    def _after_gate_moved(self, event: Event, before: GateState, after: GateState) -> None:
        """What follows a change of the gate's state: the pedal monitor starts again on
        entering ARMED or leaving FAULT; a job the gate no longer holds is forgotten."""
        # Only an arming (ARMED from IDLE or SPENT) and leaving FAULT start the monitor again,
        # besides the link opening (interlock D3, the designer's ruling 4). A return to ARMED
        # from PREVIEW, HOLDING, RELEASING or STARTING needs none: the press of a hold can
        # never end as a TAP, LOST already forgets a press, and the TAP that ends a preview has
        # ended its press. Starting again with the foot down would distrust the pedal for the
        # session.
        armed_now = after in (GateState.ARMED, GateState.PREVIEW) and before in (
            GateState.IDLE,
            GateState.SPENT,
        )
        left_fault = before is GateState.FAULT and after is not GateState.FAULT
        if armed_now or left_fault:
            self._reset_monitor(self._clock())
        # One hold runs from the press to the release (HOLDING, then RELEASING since the
        # owner's decision of 2026-11-16): the gate judges the journal at the release, so an
        # answer that comes after the hold completed still counts. Only once the hold is over
        # is an answer that comes for an earlier one.
        if before in _IN_A_HOLD and after not in _IN_A_HOLD:
            self._journal_waiting = None
        # M1: the turn in which RELEASING began. Its snapshot is the first to say RELEASING,
        # so a LIFT the screen decided from it or a later one belongs to this hold. The
        # start is judged before this runs for the release's own event.
        if after is GateState.RELEASING and before is not GateState.RELEASING:
            self._releasing_since = self._turn_at if self._turn_at is not None else self._clock()
        elif after is not GateState.RELEASING:
            self._releasing_since = None
        if after is GateState.OFFLINE:
            self._attached_at = None
        elif isinstance(event, Attached):
            self._attached_at = event.at
        if self._armed is not None and self._gate.job_digest is None:
            self._armed = None
            link = self._link
            if link is not None and link.mode is LinkMode.IDLE:
                link.forget()

    # ------------------------------------------------------------ step 5

    def _link_failed(self, error: BaseException) -> None:
        sentence = _sentence(error, "The laser link failed.")
        if isinstance(error, InterlockError):
            _LOG.critical("The laser link refused to send something: %s", sentence)
            self._report(INTERLOCK_ERROR, sentence)
        elif isinstance(error, StationError):
            _LOG.error("The laser link failed: %s", sentence)
        else:
            _LOG.critical("The laser loop hit an error it did not expect.", exc_info=error)
        link, self._link = self._link, None
        self._progress = None
        try:
            if self._gate.state is not GateState.OFFLINE:
                self._feed(LinkFault(self._clock(), sentence))
        except _ActionFailed as failed:  # with no link there is nothing left to fail
            _LOG.error("Handling the link fault failed: %s", failed)
        finally:
            if link is not None:
                _close_quietly(link)
        self._armed = None
        now = self._clock()
        if self._is_present():
            self._wait_for_absence = True
            self._next_presence_at = now + ABSENCE_POLL_S
            if link is not None and link.oscillator_may_be_open:
                self._make_safe_once()
            return
        self._note_absent(now)
        try:
            self._feed(Detached(now))
        except _ActionFailed as failed:
            _LOG.error("Handling the controller's going failed: %s", failed)

    def _make_safe_once(self) -> None:
        """Added after review (2026-11-18). The failed link could send no exit sequence (a
        failed transfer closes the transport) and says its oscillator-on may still be in
        force, with the controller still on USB. So: one bounded attempt to put the
        controller in its safe state, through ``safeoff``'s own routine: a new link from
        ``make_link``, with a permit check that refuses everything, opened (the safe state,
        the oscillator-off first) and closed (the exit sequence) on a thread of its own,
        waited for at most ``SAFE_OFF_LIMIT_S``. That link is never kept.

        Best effort: a new connection after a timed-out transfer has never been tried on the
        board. Whatever it gives, the gate stays in FAULT and the loop still waits for the
        controller to be seen gone before it opens anything; it is logged, not reported."""
        from laserstation.safeoff import make_safe  # noqa: PLC0415  (safeoff imports this module)

        _LOG.warning(
            "The laser link failed with the oscillator possibly on and the controller still "
            "on USB: one attempt to put the controller in its safe state."
        )
        try:
            code = make_safe(self._make_link, limit_s=SAFE_OFF_LIMIT_S)
        except Exception:
            _LOG.exception("The attempt to put the laser's controller in its safe state failed.")
            return
        if code != 0:
            _LOG.error(
                "The attempt to put the laser's controller in its safe state did not work: "
                "the oscillator may still be on. Switch the laser off."
            )
            return
        _LOG.warning(
            "The attempt to put the laser's controller in its safe state ended without an "
            "error. The laser must still be switched off and on."
        )

    # ------------------------------------------------------------ stopping

    def _shut_down(self) -> None:
        """The exit sequence: the gate's ``Shutdown``, then close the link."""
        self._stopped = True
        try:
            self._feed(Shutdown(self._clock()))
        except _ActionFailed as failed:
            _LOG.error("Stopping the laser failed: %s", failed)
        except Exception:
            _LOG.exception("Stopping the laser hit an error it did not expect.")
        finally:
            link, self._link = self._link, None
            if link is not None:
                _close_quietly(link)
            self._armed = None
            self._progress = None
            self._report(STOPPED, "The laser loop has stopped.")
            self._publish(self._clock())

    # ------------------------------------------------------------ reporting

    def _report_gate(
        self,
        action: Report,
        event: Event,
        before: GateState,
        after: GateState,
        digest: str | None,
    ) -> None:
        fresh = event.fresh if isinstance(event, Attached) else None
        self._put(
            LoopReport(
                kind=action.kind,
                detail=action.detail,
                at=self._clock(),
                job_digest=digest,
                from_state=before,
                gate_state=after,
                fresh=fresh,
            )
        )

    def _report_pedal(self, event: PedalEvent) -> None:
        kind = TAP if event.kind is PedalEventKind.TAP else HOLD
        state = self._gate.state
        self._put(
            LoopReport(
                kind=kind,
                detail=f"{event.held_s:.2f} s",
                at=event.at,
                job_digest=self._gate.job_digest,
                from_state=state,
                gate_state=state,
            )
        )

    def _report(self, kind: str, detail: str, *, job_digest: str | None = None) -> None:
        state = self._gate.state
        self._put(
            LoopReport(
                kind=kind,
                detail=detail,
                at=self._clock(),
                job_digest=job_digest,
                from_state=state,
                gate_state=state,
            )
        )

    def _put(self, report: LoopReport) -> None:
        level = logging.WARNING if report.kind in ("interrupted", "fault") else logging.INFO
        _LOG.log(level, "Laser loop: %s. %s", report.kind, report.detail)
        self._reports.put(report)

    def _publish(self, heartbeat: float) -> None:
        gate = self._gate
        now = self._clock()
        deadline = gate.deadline()
        link = self._link
        warmup_left = None
        if self._attached_at is not None:
            warmup_left = max(0.0, self._attached_at + self._gate_config.warmup_s - now)
        self._snapshot = LoopSnapshot(
            heartbeat=heartbeat,
            gate_state=gate.state,
            fault_kind=gate.fault_kind,
            job_digest=gate.job_digest,
            deadline=deadline,
            seconds_left=None if deadline is None else max(0.0, deadline - now),
            link_mode=LinkMode.CLOSED if link is None else link.mode,
            progress=self._progress,
            warmup_left_s=warmup_left,
            stopped=self._stopped,
            pedal_trusted=None if self._monitor is None or link is None else self._monitor.trusted,
            pedal_reads_slow=self._reads_slow and link is not None,
        )


# --------------------------------------------------------------------- helpers


def _close_quietly(link: SafeLink) -> None:
    """``close()`` runs the exit sequence as far as it goes. It must never take the loop
    down with it."""
    try:
        link.close()
    except Exception:
        _LOG.exception("Closing the laser link failed.")


def _sentence(error: BaseException, fallback: str) -> str:
    """An error's message as one line, or ``fallback`` when it has none."""
    text = " ".join(str(error).split())
    if not text or not isinstance(error, StationError):
        return fallback if not text else f"{fallback} ({type(error).__name__})"
    return text[:500]
