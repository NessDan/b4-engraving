"""The supervisor: the job lifecycle, the spool, the journal and the status. No USB, no pedal.

The contract is ``docs/superpowers/specs/contracts/station.md``, section "station.py", with
``station-addendum.md`` sections 3 (lamps), 4 (the plan checked here), 8 (warm-up) and 9 (the
spool and the journal as built). Each ``tick``:

1. **Journal requests first.** The laser loop's ``RequestJournal`` arrives on the same queue
   as its reports, in order. ``PREVIEWING -> MARKING`` is written, then
   ``loop.journal_result(digest, True, request)``, naming the loop's request; on any error
   ``False``, and since 2026-11-18 (M1) ``False`` with nothing written while the screen is
   not working. It must happen before the release that engraves (the laser fires on the
   release after a completed 2 s hold: the owner's decision of 2026-11-16), so nothing slow
   runs on this thread: preparing a job and checking a new job's artwork run on threads of
   their own, and every step that handles many entries (spool files, commands) takes a few
   per pass and serves the inbox between them.
2. **Reports** move the job in the journal as the gate moves, and are written to the audit.
   HOLDING and RELEASING are one hold: the job stays MARKING from the press to the release,
   and goes back to PREVIEWING only when the hold ends without the laser starting. The
   status has its own mode for RELEASING ("Lift your foot to engrave."); the backend, whose
   device API has no such mode, is sent "holding" (``API_MODES``).
3. **Spool in:** jobs (checked: the artwork's hash, the profile and the engrave window, a
   known material), rejects, cancels and acknowledgements. Every entry is discarded once dealt
   with, good or bad. A cancel for a job that is MARKING is kept until the job waits again
   (carried out) or has started (answered by ``started``).
4. **Local commands** from ``laserctl``, each answered in ``run_dir/answers``.
5. **The current job:** the oldest QUEUED job whose material exists and, for any job from
   the backend (whatever kind it calls itself), is calibrated. It is prepared in the child
   process, then checked here (``check_prepared``: ``check_plan``, the material's own
   settings, every mark inside the red outline, then the byte verifier) before it becomes
   READY.
6. **Arming needs a physical act:** the READY job is offered with origin ``power_on`` only in
   answer to a fresh ``attached`` report, and only if it was READY before the controller
   appeared; ``laserctl arm`` offers it with origin ``local``. Lamps that may lie arm nothing
   and withdraw a job that is armed or previewing, and since 2026-11-18 so does a screen that
   is not working (``screen_healthy``). So does a journal that has failed, until
   a restart, and every hold after its failure is refused (added 2026-11-18, after review).
   While an interrupted engraving is shown (JOB_INTERRUPTED, also one a restart found)
   nothing is offered until the laser has been switched off.
7. **Spool out:** every unacknowledged event, and the status for the fetcher.
8. **Show:** the lamps, the screen and ``run_dir/status.json``.

The supervisor talks to the laser loop only through ``offer``, ``withdraw`` and
``journal_result``. A pass waits on the journal for another writer at most ``JOURNAL_WAIT_S``
(3 s) in all, inside the 5 s that ``stationd``'s watchdog allows it.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import math
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from laserstation import __version__
from laserstation._files import write_atomic
from laserstation.commands import (
    NOT_SIMULATED,
    Arm,
    CancelAllWaiting,
    CancelJob,
    CommandAnswer,
    CommandError,
    ScreenTest,
    SimHold,
    SimPower,
    SimRender,
    SimTap,
    decode_command,
    is_simulated_only,
    prune_answers,
    take_commands,
    write_answer,
)
from laserstation.config import commissioning_problem
from laserstation.errors import ArtworkError, ConfigError, PlanError, StationError, StoreError
from laserstation.geometry.profile import ProfileLimits
from laserstation.interlock import (
    HELD_TOO_LONG,
    HOLD_BROKEN,
    LIFT_TO_ENGRAVE,
    PEDAL_SLOW_IN_HOLD,
    STALLED_DURING_HOLD,
    GateState,
)
from laserstation.interlock.machine import STOPPED_WITH_PEDAL
from laserstation.jobs.planner import (
    PlanLimits,
    check_calibration,
    check_pass,
    check_plan,
    measured_pass_dose,
    measured_pass_spacing,
    pass_dose,
)
from laserstation.jobs.testgrid import (
    CROSS_PASS_SUFFIX,
    GridSpec,
    check_grid_job,
    dark_trial_of,
    grid_spec_from_json,
    make_test_grid,
)
from laserstation.jobs.worker import check_artwork as check_artwork_in_child
from laserstation.laserloop import (
    OFFER_FAILED,
    OFFER_NOT_POSSIBLE,
    OPEN_FAILED,
    SCREEN_DID_NOT_SHOW_LIFT,
    ArmedJob,
    LoopReport,
    LoopSnapshot,
    load_correction,
)
from laserstation.laserloop import PEDAL_READ_SLOWLY as PEDAL_READ_SLOWLY_REPORT
from laserstation.lmc.link import PEDAL_STILL_PRESSED, STALLED_BEFORE_START, check_stop_time
from laserstation.lmc.verify import verify_mark, verify_preview
from laserstation.model import (
    TERMINAL_JOB_STATES,
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    JigCalibration,
    Job,
    JobState,
    LaserParams,
    MaterialProfile,
    Outcome,
    PassSpec,
    Point,
    Problem,
    StationMode,
    StationStatus,
)
from laserstation.spool import (
    Spool,
    SpoolEvent,
    SpoolJob,
    SpoolStatus,
    check_passes,
    check_preview_settings,
)
from laserstation.ui.indicator import HELD_TOO_LONG_NOTICE, frame_for
from laserstation.ui.problems import PROBLEMS

if TYPE_CHECKING:
    from laserstation.config import StationConfig
    from laserstation.jobs.store import JobStore
    from laserstation.jobs.worker import Prepared

STATUS_EVERY_S = 5.0
EVENTS_EVERY_S = 5.0
SCREEN_EVERY_S = 0.5
PRUNE_EVERY_S = 60.0
LAMPS_GRACE_S = 2.0
"""Lamps that are not healthy this soon after start are still starting: nothing arms, but no
problem is shown yet."""
SCREEN_GRACE_S = 15.0
"""The same for the screen (added 2026-11-18, after review), which is built on a thread of its
own after the laser loop has started, and on a cold start can take seconds (lgpio)."""
INBOX_PER_TICK = 500
COMMANDS_PER_TICK = 10
"""Local commands answered in one pass; each costs two synced writes. The rest wait."""
MAX_COMMAND_AGE_S = 10.0
"""The oldest ``arm`` or simulated pedal/power command the station will carry out: one that
waited longer in the journal is refused instead of acting after the person walked away."""
COMMAND_TOO_OLD = (
    "That command waited too long in the job database to be carried out safely; run it again "
    "if you still want it."
)
SPOOL_ENTRIES_PER_TICK = 20
"""Cancels, rejects and acknowledgements handled in one pass, of each kind. The rest wait in
the spool, which removes nothing until the station discards it."""
ARTWORK_PASS_S = 0.2
"""How long one pass waits on new jobs' artwork checks (they run on a thread of their own).
Small artwork takes milliseconds and is stored in the same pass; the lamps and the screen
are brought up to date at the end of every pass, so the wait is kept short."""
ARTWORK_WAIT_STEP_S = 0.05
"""While it waits, the laser loop's inbox is served this often."""
JOURNAL_WAIT_S = 3.0
"""The longest one pass waits on the journal for another writer (``laserctl``), in all
(``JobStore.writes_wait_at_most``). Added 2026-11-18: each write used to wait up to SQLite's
5 s busy timeout, and a pass makes several, while ``stationd``'s watchdog stops the laser and
the service when a pass takes over 5 s. So a ``laserctl`` commit held up by the SD card could
stop an engraving under way. A write still waiting at the end gives up with ``StoreError``,
as a failed write always has: a hold then engraves nothing."""
MAX_HAVE = 200
MAX_MESSAGE_CHARS = 200
PREPARE_TIMEOUT_S = 120.0

LAMPS_BROKEN = "The lamps are not working."
SCREEN_BROKEN = "The screen is not working."
SCREEN_STARTING = "The screen is still starting."
SPOOL_BROKEN = "The station could not use the spool folder."
JOURNAL_BROKEN = "The job database could not be read or written."
JOURNAL_FAILED = "The job database failed, so nothing is armed until the station is restarted."
"""Why nothing is offered while the journal's failure is latched (``_journal_latched``)."""
STATUS_BROKEN = "The station could not write its status file."
CANCELLED_BY_OWNER = "Cancelled by the owner."
CANCELLED_HERE = "Cancelled at the station."
WITHDRAWN_FOR_CANCEL = "The job was cancelled."
NEVER_RECEIVED = "The station never received this job."
STOPPED_AS_IT_BEGAN = "The engraving was stopped as it began. Check the blank."
STOPPING = "The station is stopping."
INTERRUPTED_FIRST = (
    "An engraving did not finish: switch the laser off and look at the blank before another "
    "job is armed."
)

_LOG = logging.getLogger(__name__)

S = GateState
_IN_A_HOLD = frozenset({S.HOLDING, S.RELEASING})
"""One hold, from the press to the release that engraves (the owner's decision of 2026-11-16:
the laser fires on the release after a completed two-second hold)."""
_HOLDS_JOB = frozenset({S.ARMED, S.PREVIEW, *_IN_A_HOLD, S.STARTING, S.ENGRAVING})
_RED_DOT_OR_LATER = frozenset({S.PREVIEW, *_IN_A_HOLD, S.STARTING, S.ENGRAVING})
_UNFINISHED = (JobState.QUEUED, JobState.READY, JobState.PREVIEWING, JobState.MARKING)
_NOT_STARTED = (JobState.QUEUED, JobState.READY, JobState.PREVIEWING)
_MODES: Mapping[GateState, StationMode] = {
    S.OFFLINE: StationMode.LASER_OFF,
    S.IDLE: StationMode.NOT_ARMED,
    S.SPENT: StationMode.NOT_ARMED,
    S.ARMED: StationMode.ARMED,
    S.PREVIEW: StationMode.PREVIEW,
    S.HOLDING: StationMode.HOLDING,
    S.RELEASING: StationMode.RELEASING,
    S.STARTING: StationMode.MARKING,
    S.ENGRAVING: StationMode.MARKING,
    S.FAULT: StationMode.FAULT,
}
_FIRING = frozenset({StationMode.HOLDING, StationMode.RELEASING, StationMode.MARKING})
"""The modes whose own sentence wins over any problem's: the laser may fire soon or fires."""
KEEP_HOLDING = "Keep holding: {seconds} s"
"""While the pedal is held, counting down in whole seconds to the completed hold."""
ENGRAVING_NOW = "Engraving: press the pedal only to stop it."
"""Changed for the owner's decision of 2026-11-16. It used to tell him to lift his foot once
the laser had started; the laser now starts only once the foot has lifted."""
API_MODES: Mapping[StationMode, str] = {StationMode.RELEASING: StationMode.HOLDING.value}
"""The device API (``docs/device-api.md``) has no "releasing": the backend is sent
"holding", with the station's own message ("Lift your foot to engrave."). Every other mode
is sent as it is. ``status.json`` keeps the real mode."""

NOTICE_S = 5.0
"""How long the reason a hold did not engrave stays in the status message (interlock D6)."""
_WARMUP_NOTICE = "Not yet: the laser is warming up, so let go and hold again after the wait."
PEDAL_HELD_AT_ARMING = (
    "The pedal was held down when the job was armed: take your foot off the pedal, then "
    "switch the laser off and on."
)
PEDAL_READ_SLOWLY = (
    "The pedal cannot be read reliably right now: switch the laser off and on, and if this "
    "comes back, the station needs checking."
)
PEDAL_READ_SLOWLY_FAULT = (
    "The pedal could not be read reliably, so the station stopped: take your foot off the "
    "pedal, then switch the laser off and on."
)
PEDAL_STILL_PRESSED_NOTICE = (
    "The pedal still read pressed when the laser was to start, so nothing was engraved: lift "
    "your foot, tap, then hold again."
)
"""Why the link refused the start (``lmc.link.PEDAL_STILL_PRESSED``), as the operator is told:
the laser starts only once the foot has lifted (the owner's decision of 2026-11-16)."""
_HOLD_ENDED = (STALLED_DURING_HOLD, PEDAL_SLOW_IN_HOLD)
"""The gate's ``preview_off`` details that end a hold: each says what happened and what to do,
and is shown as the notice (the owner's ruling 7; the verifiers' defect D2 of 2026-11-17)."""
SLOW_FAULT_WINDOW_S = 5.0
"""A pedal fault within ``stuck_s`` plus this long of the pedal being read too slowly is
shown as the slow reading it came from, not as a stuck pedal (interlock D5)."""
_STUCK = "The pedal is stuck down."
_PEDAL_TROUBLE_WHILE_EMITTING = "The pedal is stuck down or unstable."
_JOB_FILE = re.compile(r"([A-Za-z0-9_-]{1,64})\.([1-9][0-9]{0,3})\.job\.json")
_COMMAND_NAME = re.compile(r"[ -~]{1,64}")
_ISO_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_NEEDS_FRESH_COMMAND = (Arm, SimPower, SimTap, SimHold)


# ------------------------------------------------------------------- the types


@dataclass(frozen=True)
class JournalRequest:
    """The laser loop asks for the durable record that this job may now be marked."""

    job: Job
    request: int = 0
    """The laser loop's number for this request; the answer carries it back."""


@dataclass(frozen=True)
class HoldAnswer:
    """The supervisor's answer to a hold's journal request, for the screen (added 2026-11-18,
    after review): the request it answered, the job's bytes it was for, whether the hold may
    engrave, and when the answer had been handed to the laser loop, on the loop's clock. The
    loop takes it at its next turn, and only if it answers the hold in progress."""

    request: int
    job_digest: str
    ok: bool
    at: float


class JournalRequests:
    """The laser loop's ``request_journal``. It puts each request on the supervisor's inbox,
    the same queue the reports go on, so the two can never be taken out of order. Since
    2026-11-18 (after review) it also keeps ``latest``, the number of the last request, set
    on the laser thread before the request is queued: only an answer to that request lets the
    hold in progress engrave, which is how the screen tells a hold that is recorded from an
    earlier one of the same job."""

    def __init__(self, inbox: queue.Queue[object]) -> None:
        self._inbox = inbox
        self.latest: int | None = None

    def __call__(self, job: Job, request: int) -> None:
        self.latest = request
        self._inbox.put(JournalRequest(job, request))


def journal_requester(inbox: queue.Queue[object]) -> JournalRequests:
    """The laser loop's ``request_journal`` (``JournalRequests``)."""
    return JournalRequests(inbox)


class LaserLoopLike(Protocol):
    """What the supervisor needs of the laser loop."""

    @property
    def snapshot(self) -> LoopSnapshot: ...

    def offer(self, armed: ArmedJob, origin: Literal["power_on", "local"]) -> None: ...

    def withdraw(self, reason: str) -> None: ...

    def journal_result(self, job_digest: str, ok: bool, request: int) -> None: ...


class SimulatorLike(Protocol):
    """The simulated laser of simulated mode, as the local commands work it."""

    def power(self, on: bool) -> tuple[bool, str]: ...

    def tap(self) -> tuple[bool, str]: ...

    def hold(self, seconds: float) -> tuple[bool, str]: ...

    def render(self, path: Path) -> tuple[bool, str]: ...


@dataclass
class _Offer:
    pair: tuple[str, int]
    digest: str


@dataclass(frozen=True)
class _Withdrawal:
    cancel: bool
    detail: str


class _Background:
    """Slow work on a thread of its own, so the supervisor never waits on it."""

    def __init__(self, work: Callable[[], Any], name: str) -> None:
        self.result: Any = None
        self.error: BaseException | None = None
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(work,), name=name, daemon=True)
        self._thread.start()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout_s: float) -> bool:
        return self._done.wait(timeout_s)

    def _run(self, work: Callable[[], Any]) -> None:
        try:
            self.result = work()
        except BaseException as error:
            self.error = error
        finally:
            self._done.set()


class _Preparation(_Background):
    """One job being prepared in the child process; ``result`` is its ``Prepared``."""

    def __init__(self, job: Job, work: Callable[[], Prepared]) -> None:
        self.job = job
        super().__init__(work, "laserstation-prepare")


class _ArtworkCheck(_Background):
    """A new job's artwork being checked; ``result`` is why it is refused, or None."""

    def __init__(self, spool_job: SpoolJob, path: Path, work: Callable[[], str | None]) -> None:
        self.spool_job = spool_job
        self.path = path
        super().__init__(work, "laserstation-artwork")


# -------------------------------------------------------------- the supervisor


class Station:
    """The supervisor. Call ``tick`` several times a second from one thread."""

    def __init__(
        self,
        config: StationConfig,
        *,
        store: JobStore,
        spool: Spool,
        loop: LaserLoopLike,
        prepare: Callable[..., Prepared],
        indicator: object,
        display: object | None,
        inbox: queue.Queue[object],
        simulator: SimulatorLike | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] | None = None,
        render: Callable[..., object] | None = None,
        prepare_timeout_s: float = PREPARE_TIMEOUT_S,
        recovered: Sequence[Job] = (),
        check_artwork: Callable[[bytes, ProfileLimits], None] = check_artwork_in_child,
        screen_test: Callable[[int], tuple[bool, str]] | None = None,
        screen_healthy: Callable[[], bool] | None = None,
        screen_grace_s: float = SCREEN_GRACE_S,
        loop_clock: Callable[[], float] | None = None,
        set_laser_field: Callable[[FieldCalibration], None] | None = None,
    ) -> None:
        """``display``: where this pass draws the screen, or None when the screen is fed from
        a thread of its own (``stationd.ScreenFeeder``, which reads ``status``); then nothing
        is drawn here.

        ``screen_test``: shows the screen's test pattern for some seconds, for the
        ``screen_test`` command; it must return at once. None: the station has no screen.

        ``screen_healthy`` (added 2026-11-18, after review): whether the screen, the station's
        only indicator, shows what the station says. While it is False nothing arms and a job
        that is armed or previewing is withdrawn, as for lamps that may lie; after
        ``screen_grace_s`` it is shown as STATION_ERROR. A check that raises counts as False.
        None: no screen is configured, and nothing is checked.

        ``loop_clock``: the laser loop's own clock, for the time in ``hold_answer``; the
        station's ``clock`` unless given.

        ``check_artwork``: checks a new job's artwork against the engraving profile, raising
        ``ArtworkError`` with the reason. By default in the worker's child process, so hostile
        artwork costs this process neither memory nor time; tests may check it here.

        ``recovered``: the jobs ``recover_after_restart`` changed when the service started.
        One it made INTERRUPTED is shown as ``JOB_INTERRUPTED`` once the laser is on, until it
        is switched off, as an engraving interrupted in this run would be; until that
        switch-off nothing is armed."""
        self._base_config = config
        self._config = config
        self._set_laser_field = set_laser_field
        self._store = store
        self._spool = spool
        self._loop = loop
        self._prepare = prepare
        self._indicator = indicator
        self._display = display
        self._inbox = inbox
        self._simulator = simulator
        self._clock = clock
        self._wall = wall or _utc_now
        self._render = render
        self._prepare_timeout_s = prepare_timeout_s
        self._check_profile = check_artwork
        self._screen_test = screen_test
        self._screen_healthy = screen_healthy
        self._screen_grace_s = screen_grace_s
        self._loop_clock = loop_clock or clock
        self._hold_answer: HoldAnswer | None = None
        jig = config.jig
        self._profile_limits = ProfileLimits(
            face_width_mm=jig.face_width_mm,
            face_height_mm=jig.face_height_mm,
            engrave_window_mm=jig.engrave_window_mm,
        )
        self._not_commissioned = (
            commissioning_problem(config) if config.mode == "hardware" else None
        )
        self._started_at = clock()
        self._heartbeat = self._started_at
        self._held: list[object] = []
        self._current: tuple[str, int] | None = None
        self._prepared: Prepared | None = None
        self._ready_since: float | None = None
        self._preparation: _Preparation | None = None
        self._checking: _ArtworkCheck | None = None
        self._spool_jobs: deque[tuple[SpoolJob | None, str, Path]] = deque()
        """Job files read from the spool and not yet dealt with; their files are still there."""
        self._offer: _Offer | None = None
        self._digests: dict[str, tuple[str, int]] = {}
        self._withdrawals: dict[str, _Withdrawal] = {}
        self._late_cancels: dict[tuple[str, int], str] = {}
        """Cancels that came while the job was MARKING, by pair, with their detail."""
        self._outcome: Outcome | None = None
        if any(job.state is JobState.INTERRUPTED for job in recovered):
            self._outcome = Outcome.INTERRUPTED
        self._open_problem: str | None = None
        self._fault_detail = ""
        self._notice: tuple[str, float] | None = None
        """Why the last hold did not engrave, and until when it is shown (interlock D6)."""
        self._slow_seen_at: float | None = None
        """When the pedal was last seen read too slowly (interlock D5)."""
        self._pedal_stop_while_emitting = False
        """The laser was stopped by a stuck or unstable pedal while it ran (interlock D9)."""
        self._errors: dict[str, str] = {}
        self._waiting: list[Job] = []
        self._status = StationStatus(mode=StationMode.STARTING, message="The station is starting.")
        self._shown_key: object = None
        self._status_at = -math.inf
        self._screen_at = -math.inf
        self._events_at = -math.inf
        self._events_dirty = True
        self._pruned_at = self._started_at
        self._button_arm = threading.Event()
        self._auto_arm_after = -math.inf
        """Monotonic time before which automatic arming waits (after a job ends or refusal)."""
        self._preview_override: dict[str, object] | None = self._read_preview_override()
        """Live non-emitting red-preview settings from spool/state/preview.json."""
        self._lens_override: dict[str, object] | None = None
        """Active lens/galvo settings from spool/state/lens.json."""
        self._reprepare_current = False
        """True when red-preview or lens settings changed and the current job should rebuild."""
        self._sync_lens_settings(initial=True)

    # ------------------------------------------------------------------ public

    def request_button_arm(self) -> None:
        """Called by the Pi's physical Button B while on the main screen to offer a ready job
        without cycling laser power. Never fires: the foot pedal still frames and fires."""
        self._button_arm.set()

    @property
    def status(self) -> StationStatus:
        return self._status

    @property
    def heartbeat(self) -> float:
        """The clock at the start of the last ``tick``."""
        return self._heartbeat

    @property
    def ready_plan(self) -> CompiledPlan | None:
        """The current job's prepared plan, for the screen's picture of it; None while there
        is none. Read from other threads: one reference to a frozen object."""
        prepared = self._prepared
        return None if prepared is None else prepared.plan

    @property
    def loop_snapshot(self) -> LoopSnapshot:
        """The laser loop's own snapshot, for the screen: the gate as it is now, not as this
        pass last saw it (added 2026-11-18, after review). One reference to a frozen object."""
        return self._loop.snapshot

    @property
    def hold_answer(self) -> HoldAnswer | None:
        """The last answer this supervisor gave to a hold's journal request, for the screen;
        None before the first. One reference to a frozen object."""
        return self._hold_answer

    def wait(self, timeout_s: float) -> None:
        """Wait up to ``timeout_s`` for something from the laser loop. What arrives is dealt
        with first in the next ``tick``."""
        try:
            self._held.append(self._inbox.get(timeout=timeout_s))
        except queue.Empty:
            return

    def tick(self) -> None:
        """One pass. It waits on the journal for another writer at most ``JOURNAL_WAIT_S``
        in all."""
        self._heartbeat = self._clock()
        with self._store.writes_wait_at_most(JOURNAL_WAIT_S):
            self._take_inbox()
            self._spool_in()
            self._local_commands()
            self._choose_job()
            self._handle_button_arm()
            self._auto_arm_if_ready()
            self._watch_lamps()
            self._watch_journal()
            due = self._spool_out_due()
            if due:
                self._write_events()
            status = self._refresh_status()
            if due:
                self._write_spool_status(status)
            self._show(status)

    def finish(self) -> None:
        """The last pass on the way out: what the laser loop said last goes into the journal
        and the spool."""
        with self._store.writes_wait_at_most(JOURNAL_WAIT_S):
            self._take_inbox()
            self._write_events()
            self._write_spool_status(self._refresh_status())

    # ------------------------------------------------------------ steps 1 and 2

    def _take_inbox(self) -> None:
        items, self._held = self._held, []
        while len(items) < INBOX_PER_TICK:
            try:
                items.append(self._inbox.get_nowait())
            except queue.Empty:
                break
        for item in items:
            try:
                if isinstance(item, JournalRequest):
                    self._record_hold(item.job, item.request)
                elif isinstance(item, LoopReport):
                    self._on_report(item)
            except StoreError as error:
                self._journal_failed(error)

    def _record_hold(self, job: Job, request: int) -> None:
        """The durable record that the blank may now be marked: ``MARKING``, on disk. The
        answer names the laser loop's request, so it counts only for the hold that asked."""
        pair = (job.id, job.attempt)
        offer = self._offer
        digest = offer.digest if offer is not None and offer.pair == pair else ""
        ok = False
        if not digest:
            _LOG.error("A hold began for job %s attempt %d, which was not offered.", *pair)
        elif self._journal_latched():
            # Fail safe (the review of 2026-11-18): after a failed write the journal may be
            # behind the gate. A MARKING left by a failed move back to PREVIEWING would answer
            # this hold "recorded" with no write, past a cancel kept for later.
            _LOG.error(
                "A hold began for job %s attempt %d after the job database failed; refused.",
                *pair,
            )
        elif not self._screen_ok():
            # The screen is the only indicator (M1 of the review of 1289113): a hold that
            # begins while it is not working is answered "no", so its lift engraves nothing
            # (gate row 18). One that stops during a hold is the laser loop's to catch, at
            # the lift, where it refuses a start the screen did not show LIFT for.
            _LOG.error(
                "A hold began for job %s attempt %d while the screen was not working; refused.",
                *pair,
            )
        else:
            try:
                current = self._store.get_job(*pair)
                if current is not None and current.state is JobState.READY:
                    current = self._store.transition(*pair, JobState.PREVIEWING)
                if current is not None and current.state is JobState.PREVIEWING:
                    current = self._store.transition(*pair, JobState.MARKING)
                ok = current is not None and current.state is JobState.MARKING
            except StoreError as error:
                self._journal_failed(error)
            self._events_dirty = True
        # Show the hold before answering, the lamps first (the verifiers' start attack D2 of
        # 2026-11-17). The answer lets the release engrave; the lamps, the screen and the
        # status file used to be refreshed only at the end of the pass, so a pass that blocked
        # after the answer (a slow SD card) let the laser mark while everything still said
        # PREVIEW. The laser loop publishes its HOLDING before it asks for this record.
        self._show(self._refresh_status())
        self._loop.journal_result(digest, ok, request)
        # For the screen, which shows LIFT only for a hold whose record the laser loop has
        # taken: the time is read after the answer was handed over, on the loop's clock, so a
        # turn of the loop that began later has taken it.
        self._hold_answer = HoldAnswer(request, digest, ok, self._loop_clock())
        _LOG.info("Job %s attempt %d may be marked: %s.", pair[0], pair[1], "yes" if ok else "no")

    def _on_report(self, report: LoopReport) -> None:
        self._audit(report)
        kind = report.kind
        if kind == "attached":
            self._open_problem = None
            self._pedal_stop_while_emitting = False
            self._auto_arm_after = -math.inf
            if report.fresh is True:
                self._offer_on_power_on(report.at)
        elif kind == "detached":
            self._outcome = None
            self._notice = self._slow_seen_at = None
            self._pedal_stop_while_emitting = False
            self._auto_arm_after = -math.inf
        elif kind == OPEN_FAILED:
            self._open_problem = report.detail or "The laser's controller could not be opened."
        elif kind == "fault":
            self._fault_detail = report.detail
        elif kind == "done":
            self._outcome = Outcome.DONE
            self._auto_arm_after = self._clock() + self._config.gate.local_rearm_s + 0.1
        elif kind == "interrupted":
            # Only a stop with the pedal is STOPPED. A stall also ends in SPENT (interlock
            # D1), and that is an interruption: someone must look at the blank.
            by_pedal = report.gate_state is S.SPENT and report.detail == STOPPED_WITH_PEDAL
            self._outcome = Outcome.STOPPED if by_pedal else Outcome.INTERRUPTED
            self._pedal_stop_while_emitting = (
                report.gate_state is S.FAULT and report.detail == _PEDAL_TROUBLE_WHILE_EMITTING
            )
            self._auto_arm_after = self._clock() + self._config.gate.local_rearm_s + 0.1
        elif kind == "withdrawn":
            if self._config.gate.auto_arm:
                self._auto_arm_after = self._clock() + self._config.gate.local_rearm_s + 0.1
        elif kind in ("offer_refused", OFFER_NOT_POSSIBLE):
            if self._config.gate.auto_arm:
                self._auto_arm_after = self._clock() + 1.0
        elif kind in ("hold_ignored", "hold_cancelled", "start_refused") or (
            kind == "preview_off" and report.detail in _HOLD_ENDED
        ):
            # A stall during the hold ends the red dot (preview_off), and the operator must be
            # told that nothing was engraved and what to do (the owner's ruling 7). So does a
            # pedal read too slowly during the hold (the verifiers' defect D2 of 2026-11-17).
            text = self._hold_notice(kind, report.detail)
            now = self._clock()
            until = now + NOTICE_S
            if kind == "hold_ignored" and report.detail == "The laser is still warming up.":
                warm_left = self._loop.snapshot.warmup_left_s
                if warm_left is not None:
                    until = min(until, now + max(0.0, warm_left))
            self._notice = (text, until)
        elif kind == PEDAL_READ_SLOWLY_REPORT:
            self._slow_seen_at = self._clock()
        self._follow_gate(report)

    def _hold_notice(self, kind: str, detail: str) -> str:
        """What the operator is told when a hold did not engrave: what happened and what to
        do, in one plain sentence (interlock D6)."""
        pedal, gate = self._config.pedal, self._config.gate
        hold = f"{pedal.hold_s if pedal is not None else 2.0:g} s"
        reason = _lower_first(" ".join(detail.split())).rstrip(".")[:100]
        # Since the owner's decision of 2026-11-16 the laser fires on the release after a
        # completed hold. These have sentences of their own: each already says what
        # happened and what to do, and would read badly inside another sentence.
        if detail == HELD_TOO_LONG:
            return HELD_TOO_LONG_NOTICE
        if detail in (*_HOLD_ENDED, STALLED_BEFORE_START, HOLD_BROKEN, SCREEN_DID_NOT_SHOW_LIFT):
            return detail
        if detail == PEDAL_STILL_PRESSED:
            return PEDAL_STILL_PRESSED_NOTICE
        if kind == "start_refused":
            reason = reason or "the start was refused"
            return f"The laser did not start ({reason}): tap to show the outline, then hold again."
        if detail == "The laser is still warming up.":
            return _WARMUP_NOTICE
        if detail == "The preview has only just started.":
            wait = f"{gate.min_preview_s:g} s"
            return f"Too soon: let go, wait {wait} with the red outline on, then hold again."
        if detail == "The red outline has not been traced yet.":
            return "Too soon: let go, wait until the red outline shows, then hold again."
        if detail == "released early":
            return (
                f"Let go before {hold}, so nothing was engraved: hold the pedal for {hold}, "
                "then lift your foot."
            )
        if kind == "hold_cancelled":
            reason = reason or "the hold was cancelled"
            return f"Nothing was engraved ({reason}): lift your foot, then hold again."
        reason = reason or "no reason was given"
        return f"The hold was not accepted ({reason}): let go, then hold again."

    def _follow_gate(self, report: LoopReport) -> None:
        """Move the offered job in the journal as the gate moved."""
        digest = report.job_digest
        pair = self._digests.get(digest) if digest else None
        if pair is None:
            return
        job = self._store.get_job(*pair)
        if job is not None:
            self._move_job(job, report)
        offer = self._offer
        if offer is not None and offer.digest == digest:
            if report.kind == OFFER_FAILED:
                self._fail_job(pair, report.detail or "The laser link refused the job's bytes.")
                self._offer_ended()
            elif report.kind == OFFER_NOT_POSSIBLE or report.gate_state not in _HOLDS_JOB:
                self._offer_ended()
        self._carry_out_late_cancel(pair)

    def _carry_out_late_cancel(self, pair: tuple[str, int]) -> None:
        """A cancel that came while the job was MARKING is carried out once the job waits
        again (the hold let go, the start refused), and dropped once the job has ended."""
        detail = self._late_cancels.get(pair)
        if detail is None:
            return
        job = self._store.get_job(*pair)
        if job is not None and job.state is JobState.MARKING:
            return
        del self._late_cancels[pair]
        if job is None or job.state in TERMINAL_JOB_STATES:
            return
        _ok, message = self._cancel(job, detail)
        _LOG.info("A cancel kept from the hold of job %s attempt %d: %s", *pair, message)

    def _move_job(self, job: Job, report: LoopReport) -> None:
        pair = (job.id, job.attempt)
        state, kind = job.state, report.kind
        was, now = report.from_state, report.gate_state
        if kind == "engrave_started":
            if state is JobState.MARKING:
                self._store.mark_started(*pair)
                self._events_dirty = True
            if self._late_cancels.pop(pair, None) is not None:
                _LOG.info("A cancel for job %s attempt %d came too late: it started.", *pair)
            return
        if kind in ("done", "interrupted"):
            if state is JobState.MARKING:
                target = JobState.DONE if kind == "done" else JobState.INTERRUPTED
                detail = "" if kind == "done" else report.detail or "The engraving did not finish."
                self._move(pair, target, detail)
            return
        if kind == "withdrawn" and was is S.STARTING and state is JobState.MARKING:
            self._move(pair, JobState.INTERRUPTED, STOPPED_AS_IT_BEGAN)
            return
        # HOLDING and RELEASING are one hold (the owner's decision of 2026-11-16): the hold
        # completing (HOLDING -> RELEASING) is not its end. It ends when it leaves both
        # without starting the laser.
        hold_ended = was in _IN_A_HOLD and now not in (*_IN_A_HOLD, S.STARTING, S.ENGRAVING)
        start_refused = was is S.STARTING and now is S.ARMED
        if state is JobState.MARKING and (hold_ended or start_refused):
            self._move(pair, JobState.PREVIEWING)
            state = JobState.PREVIEWING
        if state is JobState.READY and now in (S.PREVIEW, *_IN_A_HOLD):
            self._move(pair, JobState.PREVIEWING)
        elif state is JobState.PREVIEWING and now not in _RED_DOT_OR_LATER:
            self._move(pair, JobState.READY)

    def _move(self, pair: tuple[str, int], target: JobState, detail: str = "") -> None:
        self._store.transition(*pair, target, detail)
        self._events_dirty = True
        _LOG.info("Job %s attempt %d is %s.", pair[0], pair[1], target.value)
        if target in TERMINAL_JOB_STATES and pair == self._current:
            self._drop_current()

    def _offer_ended(self) -> None:
        """The gate no longer holds the offered job. A cancel that waited for that happens."""
        offer, self._offer = self._offer, None
        if offer is None:
            return
        withdrawal = self._withdrawals.pop(offer.digest, None)
        if withdrawal is None or not withdrawal.cancel:
            return
        job = self._store.get_job(*offer.pair)
        if job is not None and job.state in _NOT_STARTED:
            self._move(offer.pair, JobState.CANCELLED, withdrawal.detail)

    def _fail_job(self, pair: tuple[str, int], reason: str) -> None:
        job = self._store.get_job(*pair)
        if job is not None and job.state in _NOT_STARTED:
            self._move(pair, JobState.FAILED, reason)
        if pair == self._current:
            self._drop_current()

    def _audit(self, report: LoopReport) -> None:
        pair = self._digests.get(report.job_digest) if report.job_digest else None
        self._store.audit(
            report.kind,
            detail=report.detail,
            job=None if pair is None else f"{pair[0]}.{pair[1]}",
            gate=report.gate_state.value,
            fresh=report.fresh,
        )

    def _journal_failed(self, error: BaseException) -> None:
        _LOG.error("The job database failed: %s", error)
        self._errors["journal"] = JOURNAL_BROKEN

    def _journal_latched(self) -> bool:
        """The journal has failed since the service started: STATION_ERROR until a restart,
        and until then every hold is refused, nothing is offered and a job that is armed or
        previewing is withdrawn (station.md, "A failed journal leaves the pedal dead")."""
        return "journal" in self._errors

    # ----------------------------------------------------------------- step 3

    def _spool_in(self) -> None:
        try:
            self._sync_lens_settings()
            self._take_jobs()
            self._take_rejects()
            self._take_cancels()
            self._take_acks()
            self._sync_preview_settings()
        except StoreError as error:
            self._journal_failed(error)
        except OSError as error:
            _LOG.error("The spool folder could not be read: %s", error)
            self._errors["spool_in"] = SPOOL_BROKEN
        else:
            self._errors.pop("spool_in", None)

    def _take_jobs(self) -> None:
        """New jobs from the fetcher, oldest first. Checking an artwork can take seconds
        (``parse_profile_svg`` on a big file), so it runs on a thread of its own, one job at
        a time. This pass waits for it at most ``ARTWORK_PASS_S`` of real time, serving the
        laser loop's inbox meanwhile; a check still running then is collected by a later
        pass. A job's file stays in the spool until its job is stored or rejected."""
        give_up_at = time.monotonic() + ARTWORK_PASS_S
        read_spool = False
        while True:
            check = self._checking
            if check is not None:
                if not self._wait_for(check, give_up_at):
                    return
                self._checking = None
                self._file_checked(check)
            if not self._spool_jobs:
                if read_spool:
                    return
                read_spool = True
                self._spool_jobs.extend(self._spool.take_jobs())
                if not self._spool_jobs:
                    return
            spool_job, problem, path = self._spool_jobs.popleft()
            if spool_job is None:
                found = _JOB_FILE.fullmatch(path.name)
                if found is not None:
                    _LOG.warning("Job file %s cannot be used: %s", path.name, problem)
                    self._reject(found.group(1), int(found.group(2)), problem)
                self._spool.discard(path)
            elif self._store.get_job(spool_job.job_id, spool_job.attempt) is not None:
                self._store.repeat_final_event(spool_job.job_id, spool_job.attempt)
                self._events_dirty = True
                self._spool.discard(path)  # already known: nothing to check again
            else:
                work = functools.partial(self._check_artwork, spool_job)
                self._checking = _ArtworkCheck(spool_job, path, work)

    def _wait_for(self, work: _Background, give_up_at: float) -> bool:
        """Wait for ``work`` until ``give_up_at`` (real time), serving the inbox meanwhile, so
        a hold's journal request never waits behind it. Whether it is done."""
        while not work.done:
            left = give_up_at - time.monotonic()
            if left <= 0:
                return False
            work.wait(min(ARTWORK_WAIT_STEP_S, left))
            self._take_inbox()
        return True

    def _file_checked(self, check: _ArtworkCheck) -> None:
        reason = check.result
        if check.error is not None:
            _LOG.error("Checking a job's artwork failed: %s", type(check.error).__name__)
            reason = "The artwork could not be read."
        self._take_job(check.spool_job, reason)
        self._spool.discard(check.path)

    def _take_job(self, spool_job: SpoolJob, reason: str | None) -> None:
        job_id, attempt = spool_job.job_id, spool_job.attempt
        if reason is not None:
            _LOG.warning("Job %s attempt %d is rejected: %s", job_id, attempt, reason)
            self._reject(
                job_id,
                attempt,
                reason,
                label=spool_job.label,
                order_ref=spool_job.order_ref,
                material=spool_job.material,
                kind=spool_job.kind,
            )
            return
        job = Job(
            id=job_id,
            attempt=attempt,
            source="backend",
            kind=spool_job.kind,
            label=spool_job.label,
            order_ref=spool_job.order_ref,
            material=spool_job.material,
            artwork_sha256=spool_job.artwork_sha256,
            state=JobState.QUEUED,
            created_at="",
        )
        passes_json = (
            None
            if spool_job.passes is None
            else json.dumps(list(spool_job.passes), ensure_ascii=True, separators=(",", ":"))
        )
        preview_json = (
            None
            if spool_job.preview is None
            else json.dumps(spool_job.preview, ensure_ascii=True, separators=(",", ":"))
        )
        if self._store.add_job(
            job,
            spool_job.artwork_svg,
            test_spec=spool_job.test_spec,
            passes_json=passes_json,
            preview_json=preview_json,
        ):
            _LOG.info("Job %s attempt %d is queued.", job_id, attempt)
        else:
            self._store.repeat_final_event(job_id, attempt)
        self._events_dirty = True

    def _check_artwork(self, spool_job: SpoolJob) -> str | None:
        """Why a job from the spool cannot be taken, or None. Runs on a thread of its own
        (it reads only the configuration); the profile check itself runs in the worker's
        child process unless the station was given another ``check_artwork``."""
        artwork: bytes = spool_job.artwork_svg
        if hashlib.sha256(artwork).hexdigest() != spool_job.artwork_sha256:
            return "The artwork does not match its checksum."
        material: str = spool_job.material
        if spool_job.test_spec is not None:
            if spool_job.kind != "test":
                return "Only a test job may carry a test grid."
            try:
                spec = grid_spec_from_json(spool_job.test_spec)
                if spec.dark_trial:
                    return "A dark-mark trial may be queued only with laserctl testgrid."
                probe = Job(
                    id=spool_job.job_id,
                    attempt=spool_job.attempt,
                    source="backend",
                    kind="test",
                    label=spool_job.label,
                    order_ref=spool_job.order_ref,
                    material=material,
                    artwork_sha256=spool_job.artwork_sha256,
                    state=JobState.QUEUED,
                    created_at="",
                )
                make_test_grid(
                    probe, spec, self._config.jig, self._config.field, self._config.plan_limits
                )
            except PlanError as error:
                return _one_line(str(error)) or "The test grid cannot be run."
            except Exception:
                _LOG.exception("The test grid of a job could not be checked.")
                return "The test grid could not be read."
            return None
        if spool_job.passes is not None:
            try:
                specs = _passes_from_dicts(spool_job.passes)
                _check_custom_passes(specs, material, self._config.plan_limits)
            except (PlanError, ValueError) as error:
                return _one_line(str(error)) or "The laser settings are outside the limits."
        elif material not in self._config.materials:
            return f"The station has no settings for the material {material}."
        try:
            self._check_profile(artwork, self._profile_limits)
        except ArtworkError as error:
            return _one_line(str(error)) or "The artwork is not in the engraving profile."
        except Exception:
            _LOG.exception("The artwork of a job could not be read.")
            return "The artwork could not be read."
        return None

    def _reject(
        self,
        job_id: str,
        attempt: int,
        reason: str,
        *,
        label: str = "",
        order_ref: str = "",
        material: str = "",
        kind: str = "order",
    ) -> None:
        added = self._store.add_rejected(
            job_id,
            attempt,
            label=label,
            order_ref=order_ref,
            material=material,
            detail=reason,
            kind=kind,
        )
        if not added:
            self._store.repeat_final_event(job_id, attempt)
        self._events_dirty = True

    # Rejects, cancels and acknowledgements: at most SPOOL_ENTRIES_PER_TICK of each a pass,
    # with the laser loop's inbox served after each, since each is a synced write. The rest
    # stay in the spool for the next passes.

    def _take_rejects(self) -> None:
        for job_id, attempt, reason, path in self._spool.take_rejects()[:SPOOL_ENTRIES_PER_TICK]:
            _LOG.warning("The fetcher could not pass on job %s attempt %d.", job_id, attempt)
            self._reject(job_id, attempt, reason)
            self._spool.discard(path)
            self._take_inbox()

    def _take_cancels(self) -> None:
        for job_id, attempt, path in self._spool.take_cancels()[:SPOOL_ENTRIES_PER_TICK]:
            job = self._store.get_job(job_id, attempt)
            if job is None:
                self._store.add_orphan_event(job_id, attempt, "cancelled", NEVER_RECEIVED)
                self._events_dirty = True
            else:
                _ok, message = self._cancel(job, CANCELLED_BY_OWNER)
                _LOG.info("A cancel came for job %s attempt %d: %s", job_id, attempt, message)
            self._spool.discard(path)
            self._take_inbox()

    def _take_acks(self) -> None:
        for event_id, path in self._spool.take_acks()[:SPOOL_ENTRIES_PER_TICK]:
            self._store.ack_event(event_id)
            self._spool.remove_event(event_id)
            self._spool.discard(path)
            self._take_inbox()

    def _read_lens_override(self) -> dict[str, object] | None:
        reader = getattr(self._spool, "read_lens_settings", None)
        if reader is None:
            return None
        try:
            return reader()
        except OSError:
            return None

    def _resolve_lens_override(
        self, override: dict[str, object] | None
    ) -> tuple[FieldCalibration, JigCalibration]:
        base = self._base_config
        if override is None:
            return base.field, base.jig
        cor_source = str(override["cor_source"])
        cor_sha = override["cor_sha256"]
        cor_file: str | None
        if cor_source == "none":
            if base.mode == "hardware" and not base.allow_no_correction:
                raise ConfigError(
                    "Hardware mode requires a lens .cor correction file "
                    "(allow_no_correction is false)."
                )
            cor_file = None
            cor_sha = None
        elif cor_source == "station":
            if base.field.cor_file is None or base.field.cor_sha256 != cor_sha:
                raise ConfigError("Lens .cor SHA-256 does not match station.toml.")
            cor_file = base.field.cor_file
        elif cor_source == "path":
            lens_spec = base.lenses.get(str(override["lens_id"]))
            if (
                lens_spec is None
                or lens_spec.field.cor_file is None
                or lens_spec.field.cor_sha256 != cor_sha
            ):
                raise ConfigError(
                    "Lens .cor path does not match any [lenses.*] entry in station.toml."
                )
            cor_file = lens_spec.field.cor_file
        elif cor_source == "spool":
            if not isinstance(cor_sha, str):
                raise ConfigError("Spool lens .cor SHA-256 is missing.")
            cor_file = str(self._spool.cor_blob_path(cor_sha))
        else:
            raise ConfigError(f"Unknown lens cor_source {cor_source!r}.")

        win = override["window_mm"]
        red_off = override["red_offset_mm"]
        red_sc = override["red_scale"]
        centre = override["centre_mm"]
        eng = override["engrave_window_mm"]
        new_field = FieldCalibration(
            field_size_mm=float(override["field_size_mm"]),  # type: ignore[arg-type]
            scale_x=float(override["scale_x"]),  # type: ignore[arg-type]
            scale_y=float(override["scale_y"]),  # type: ignore[arg-type]
            swap_xy=bool(override["swap_xy"]),
            flip_x=bool(override["flip_x"]),
            flip_y=bool(override["flip_y"]),
            window_mm=(float(win[0]), float(win[1]), float(win[2]), float(win[3])),  # type: ignore[index]
            red_offset_mm=(float(red_off[0]), float(red_off[1])),  # type: ignore[index]
            red_scale=(float(red_sc[0]), float(red_sc[1])),  # type: ignore[index]
            cor_file=cor_file,
            cor_sha256=str(cor_sha) if isinstance(cor_sha, str) else None,
        )
        new_jig = JigCalibration(
            face_width_mm=float(override["face_width_mm"]),  # type: ignore[arg-type]
            face_height_mm=float(override["face_height_mm"]),  # type: ignore[arg-type]
            centre_mm=(float(centre[0]), float(centre[1])),  # type: ignore[index]
            rotation_deg=float(override["rotation_deg"]),  # type: ignore[arg-type]
            engrave_window_mm=(float(eng[0]), float(eng[1]), float(eng[2]), float(eng[3])),  # type: ignore[index]
        )
        load_correction(new_field)
        check_stop_time(base.controller, new_field)
        check_calibration(new_jig, new_field)
        return new_field, new_jig

    def _sync_lens_settings(self, *, initial: bool = False) -> None:
        """Apply live lens/galvo profile switches from ``spool/state/lens.json``.

        Never interrupts HOLDING, RELEASING, STARTING, or ENGRAVING. Disarms any active
        preview, resets the USB controller link so the new ``.cor`` table uploads fresh, and
        re-prepares waiting jobs against the new lens bounds.
        """
        latest = self._read_lens_override()
        if not initial and latest == self._lens_override:
            return
        if not initial and self._loop.snapshot.gate_state in (
            S.HOLDING,
            S.RELEASING,
            S.STARTING,
            S.ENGRAVING,
        ):
            return
        try:
            new_field, new_jig = self._resolve_lens_override(latest)
        except (ConfigError, PlanError, ValueError, OSError) as exc:
            _LOG.warning("Ignored lens settings update: %s", exc)
            self._lens_override = latest
            return
        self._lens_override = latest
        if new_field == self._config.field and new_jig == self._config.jig:
            return
        self._config = replace(self._config, field=new_field, jig=new_jig)
        self._profile_limits = ProfileLimits(
            face_width_mm=new_jig.face_width_mm,
            face_height_mm=new_jig.face_height_mm,
            engrave_window_mm=new_jig.engrave_window_mm,
        )
        if self._set_laser_field is not None:
            self._set_laser_field(new_field)
        label = latest["lens_id"] if latest is not None else "station.toml default"
        _LOG.info(
            "Active lens updated to %s (field %.1f mm, work area %.1fx%.1f mm).",
            label,
            new_field.field_size_mm,
            new_jig.face_width_mm,
            new_jig.face_height_mm,
        )
        if initial:
            return
        if self._preparation is not None:
            self._reprepare_current = True
        offer = self._offer
        if offer is not None and offer.digest not in self._withdrawals:
            self._withdrawals[offer.digest] = _Withdrawal(cancel=False, detail="")
            self._loop.withdraw("Lens configuration changed.")
        reset_link = getattr(self._loop, "reset_link", None)
        if callable(reset_link):
            reset_link("Lens configuration changed.")
        if self._current is not None:
            job = self._store.get_job(*self._current)
            if job is not None and job.state in (JobState.READY, JobState.PREVIEWING):
                self._reprepare_current = True

    def _read_preview_override(self) -> dict[str, object] | None:
        reader = getattr(self._spool, "read_preview_settings", None)
        if reader is None:
            return None
        try:
            return reader()
        except OSError:
            return None

    def _sync_preview_settings(self) -> None:
        """Apply live red-preview preference updates from ``spool/state/preview.json`` in place.

        Never cancels a job, never changes queue order, and never withdraws an active hold or
        engraving. If the current job is READY or PREVIEWING, withdraws only the red dot
        (``cancel=False``) and re-prepares that exact job in place at the front of the queue.
        """
        latest = self._read_preview_override()
        if latest == self._preview_override:
            return
        self._preview_override = latest
        _LOG.info("Live red-preview settings updated: %s.", latest or "station defaults")
        if self._preparation is not None:
            self._reprepare_current = True
        if self._current is None:
            return
        job = self._store.get_job(*self._current)
        if job is None or job.state not in (JobState.READY, JobState.PREVIEWING):
            return
        offer = self._offer
        snapshot = self._loop.snapshot
        if offer is not None and offer.pair == self._current:
            if snapshot.gate_state not in (S.ARMED, S.PREVIEW):
                return  # never interrupt HOLDING, RELEASING, STARTING or ENGRAVING
            self._reprepare_current = True
            if offer.digest not in self._withdrawals:
                self._withdrawals[offer.digest] = _Withdrawal(cancel=False, detail="")
                self._loop.withdraw("Red-preview settings changed.")
        elif job.state is JobState.READY:
            self._reprepare_current = True

    def _cancel(self, job: Job, detail: str) -> tuple[bool, str]:
        """Cancel a job that has not started. Returns whether it is (or will be) cancelled,
        and a sentence saying so."""
        pair = (job.id, job.attempt)
        if job.state in TERMINAL_JOB_STATES:
            if job.source == "backend":
                self._store.repeat_final_event(*pair)
                self._events_dirty = True
            return False, f"Job {job.id} has already finished: it is {job.state.value}."
        if job.state is JobState.MARKING:
            # Left alone until it ends (station.md step 3), but not forgotten: if the hold is
            # let go or the start refused, the job waits again and this cancel is carried
            # out then; once the engraving starts, the "started" event answers it.
            self._late_cancels[pair] = detail
            if self._loop.snapshot.gate_state in _IN_A_HOLD:
                return False, (
                    f"The pedal is being held for job {job.id}: it is cancelled if the hold "
                    "ends without the engraving starting."
                )
            return False, f"Job {job.id} is being engraved, so it cannot be cancelled now."
        offer = self._offer
        if offer is not None and offer.pair == pair:
            known = self._withdrawals.get(offer.digest)
            if known is None or not known.cancel:
                self._withdrawals[offer.digest] = _Withdrawal(cancel=True, detail=detail)
                self._loop.withdraw(WITHDRAWN_FOR_CANCEL)
            return True, f"Job {job.id} will be cancelled as soon as the laser lets go of it."
        self._move(pair, JobState.CANCELLED, detail)
        if pair == self._current:
            self._drop_current()
        return True, f"Job {job.id} is cancelled."

    # ----------------------------------------------------------------- step 4

    def _local_commands(self) -> None:
        """At most ``COMMANDS_PER_TICK`` commands a pass, each answered, with the laser loop's
        inbox served between them: a flood of commands never holds up a hold's journal write
        or the watchdog, and the rest wait in the journal for the next passes."""
        try:
            rows = take_commands(self._store, limit=COMMANDS_PER_TICK)
        except StoreError as error:
            self._journal_failed(error)
            return
        for row in rows:
            try:
                ok, message, path = self._run_command(row.name, row.args, row.at)
            except StoreError as error:
                self._journal_failed(error)
                ok, message, path = False, JOURNAL_BROKEN, None
            self._answer(row.command_id, row.name, ok, message, path)
            self._take_inbox()
        now = self._clock()
        if now - self._pruned_at >= PRUNE_EVERY_S:
            self._pruned_at = now
            with contextlib.suppress(OSError):
                prune_answers(self._config.run_dir)

    def _run_command(
        self, name: object, args: object, at: str = ""
    ) -> tuple[bool, str, str | None]:
        try:
            command = decode_command(name, args)
        except CommandError as error:
            return False, str(error), None
        self._store.audit("command", name=command.name)
        simulator = self._simulator
        if is_simulated_only(command) and simulator is None:
            return False, NOT_SIMULATED, None
        if isinstance(command, _NEEDS_FRESH_COMMAND) and not self._command_is_fresh(at):
            return False, COMMAND_TOO_OLD, None
        if isinstance(command, CancelJob):
            job = self._store.get_job(command.job_id, command.attempt)
            if job is None:
                return (
                    False,
                    f"The station has no job {command.job_id}, attempt {command.attempt}.",
                    None,
                )
            ok, message = self._cancel(job, CANCELLED_HERE)
            return ok, message, None
        if isinstance(command, CancelAllWaiting):
            count = 0
            for job in self._store.list_jobs(_NOT_STARTED):
                ok, _ = self._cancel(job, CANCELLED_HERE)
                count += ok
            return True, f"{count} waiting job(s) cancelled.", None
        if isinstance(command, Arm):
            why = self._arm_here()
            if why is not None:
                return False, why, None
            return (
                True,
                "The waiting job was offered to the pedal; the status shows if it armed.",
                None,
            )
        if isinstance(command, ScreenTest):
            if self._screen_test is None:
                return False, "This station has no screen to test.", None
            try:
                ok, message = self._screen_test(command.seconds)
            except Exception:
                _LOG.exception("The screen's test pattern could not be shown.")
                return False, "The screen's test pattern could not be shown.", None
            return ok, message, None
        assert simulator is not None
        if isinstance(command, SimPower):
            ok, message = simulator.power(command.on)
        elif isinstance(command, SimTap):
            ok, message = simulator.tap()
        elif isinstance(command, SimHold):
            ok, message = simulator.hold(command.seconds)
        elif isinstance(command, SimRender):
            path = self._config.run_dir / command.file_name
            ok, message = simulator.render(path)
            return ok, message, str(path) if ok else None
        else:
            return False, "The station got a command it does not know.", None
        return ok, message, None

    def _answer(
        self, command_id: int, name: object, ok: bool, message: str, path: str | None
    ) -> None:
        shown = name if isinstance(name, str) and _COMMAND_NAME.fullmatch(name) else "unknown"
        try:
            answer = CommandAnswer(
                command_id=command_id,
                name=shown,
                ok=ok,
                message=_one_line(message)[:500] or "Done.",
                path=path,
            )
            write_answer(self._config.run_dir, answer)
        except (CommandError, OSError) as error:
            _LOG.error("The answer to command %d could not be written: %s", command_id, error)
            return
        _LOG.info("Command %d (%s) answered: %s", command_id, shown, answer.message)

    def _command_is_fresh(self, at: str) -> bool:
        """Whether a command's journal timestamp is within ``MAX_COMMAND_AGE_S`` of ``_wall``."""
        if type(at) is not str or _ISO_UTC.fullmatch(at) is None:
            return False
        try:
            sent_at = datetime.fromisoformat(at)
        except ValueError:
            return False
        age = (self._wall() - sent_at).total_seconds()
        return -2.0 <= age <= MAX_COMMAND_AGE_S

    def _arm_here(self) -> str | None:
        """``laserctl arm`` or physical Button B: why the waiting job cannot be offered now, or
        None if it was."""
        snapshot = self._loop.snapshot
        if not snapshot.laser_connected:
            return "The laser is switched off, so nothing can be armed."
        if snapshot.gate_state not in (S.IDLE, S.SPENT):
            return "The pedal gate cannot take a job now."
        return self._offer_current("local")

    def _handle_button_arm(self) -> None:
        """Act on a physical Button B press on the Pi's screen, if one arrived."""
        if not self._button_arm.is_set():
            return
        self._button_arm.clear()
        why = self._arm_here()
        try:
            self._store.audit("button_arm", ok=(why is None), detail=(why or ""))
        except StoreError as error:
            self._journal_failed(error)
        if why is None:
            _LOG.info("Physical Button B offered the waiting job to the pedal.")
        else:
            _LOG.info("Physical Button B arm ignored: %s", why)

    def _auto_arm_if_ready(self) -> None:
        """When ``gate.auto_arm`` is true, offer a READY job automatically while the laser is
        connected and idle/spent — never over an interrupted job, fault, unhealthy screen/lamps
        or failed journal, and respecting ``local_rearm_s`` after a job ends."""
        if not self._config.gate.auto_arm:
            return
        if self._offer is not None or self._current is None or self._prepared is None:
            return
        if self._clock() < self._auto_arm_after:
            return
        snapshot = self._loop.snapshot
        if not snapshot.laser_connected or snapshot.stopped:
            return
        if snapshot.gate_state not in (S.IDLE, S.SPENT):
            return
        if self._outcome is Outcome.INTERRUPTED:
            return
        why = self._offer_current("local")
        if why is not None:
            self._auto_arm_after = self._clock() + 1.0

    # ----------------------------------------------------------------- step 5

    def _choose_job(self) -> None:
        try:
            self._refresh_current()
            self._collect_preparation()
            if self._reprepare_current and self._offer is None and self._current is not None:
                job = self._store.get_job(*self._current)
                self._reprepare_current = False
                if job is not None and job.state is JobState.READY:
                    # Keep the exact same job and arrival slot at the front of the queue.
                    self._move(self._current, JobState.QUEUED)
                    self._drop_current()
            if self._current is None and self._preparation is None:
                self._start_next()
        except StoreError as error:
            self._journal_failed(error)

    def _refresh_current(self) -> None:
        if self._current is None:
            return
        job = self._store.get_job(*self._current)
        if job is None or job.state not in (JobState.READY, JobState.PREVIEWING, JobState.MARKING):
            self._drop_current()

    def _drop_current(self) -> None:
        self._current = None
        self._prepared = None
        self._ready_since = None

    def _collect_preparation(self) -> None:
        preparation = self._preparation
        if preparation is None or not preparation.done:
            return
        self._preparation = None
        pair = (preparation.job.id, preparation.job.attempt)
        job = self._store.get_job(*pair)
        if job is None or job.state is not JobState.QUEUED:
            return  # cancelled while it was being prepared
        if preparation.error is not None or preparation.result is None:
            reason = _failure(preparation.error)
            _LOG.warning("Job %s attempt %d could not be prepared: %s", pair[0], pair[1], reason)
            self._move(pair, JobState.FAILED, reason)
            self._reprepare_current = False
            return
        if self._reprepare_current:
            # Preview settings changed while this preparation was running; re-run right away.
            self._reprepare_current = False
            return
        self._move(pair, JobState.READY)
        self._current = pair
        self._prepared = preparation.result
        self._ready_since = self._clock()

    def _start_next(self) -> None:
        job, self._waiting = self._next_runnable()
        if job is None:
            return
        config = self._config
        artwork = self._store.get_artwork(job.artwork_sha256)
        test_spec = self._store.get_test_spec(job.id, job.attempt)
        passes_json = self._store.get_passes_json(job.id, job.attempt)
        preview_json = (
            json.dumps(self._preview_override, ensure_ascii=True, separators=(",", ":"))
            if self._preview_override is not None
            else self._store.get_preview_json(job.id, job.attempt)
        )
        profile = job_profile(job, config, passes_json=passes_json, test_spec=test_spec)
        controller = _effective_controller(config.controller, preview_json)
        prepare, timeout_s = self._prepare, self._prepare_timeout_s

        def work() -> Prepared:
            prepared = prepare(
                job,
                artwork,
                profile,
                config.jig,
                config.field,
                controller,
                config.plan_limits,
                test_spec=test_spec,
                timeout_s=timeout_s,
            )
            check_prepared(
                prepared,
                job,
                config,
                test_spec=test_spec,
                passes_json=passes_json,
                preview_json=preview_json,
            )
            return prepared

        _LOG.info("Preparing job %s attempt %d.", job.id, job.attempt)
        self._preparation = _Preparation(job, work)

    def _next_runnable(self) -> tuple[Job | None, list[Job]]:
        """The oldest QUEUED job that can run.

        Every queued job whose settings can be resolved runs immediately: custom passes or a
        test grid carry their own settings, and built-in material presets are informational
        regarding ``calibrated`` rather than blocking.
        """
        for job in self._store.list_jobs([JobState.QUEUED]):
            if (
                job.material in self._config.materials
                or self._store.get_passes_json(job.id, job.attempt) is not None
                or self._store.get_test_spec(job.id, job.attempt) is not None
            ):
                return job, []
        return None, []

    # ----------------------------------------------------------------- step 6

    def _offer_on_power_on(self, attached_at: float) -> None:
        ready_since = self._ready_since
        if ready_since is None or ready_since > attached_at:
            return  # no job was READY when the controller appeared
        why = self._offer_current("power_on")
        if why is not None:
            _LOG.info("Nothing was armed at power-on: %s", why)

    def _offer_current(self, origin: Literal["power_on", "local"]) -> str | None:
        if not self._lamps_healthy():
            return LAMPS_BROKEN
        if not self._screen_ok():
            return SCREEN_STARTING if self._screen_starting() else SCREEN_BROKEN
        if self._journal_latched():
            return JOURNAL_FAILED
        if self._outcome is Outcome.INTERRUPTED:
            # JOB_INTERRUPTED asks for the laser to be switched off and the blank looked at.
            # Until that switch-off the pedal stays dead, so the station never shows that
            # problem while the pedal is live. This covers a job a restart interrupted, too.
            return INTERRUPTED_FIRST
        if self._offer is not None:
            return "A job has already been offered to the pedal."
        pair, prepared = self._current, self._prepared
        job = None if pair is None else self._store.get_job(*pair)
        if pair is None or prepared is None or job is None or job.state is not JobState.READY:
            return "There is no job ready to arm."
        armed = ArmedJob(job=job, prepared=prepared, limits=self._config.mark_limits)
        while len(self._digests) >= 50:
            self._digests.pop(next(iter(self._digests)))
        self._digests[armed.digest] = pair
        self._offer = _Offer(pair=pair, digest=armed.digest)
        self._loop.offer(armed, origin)
        self._store.audit("offered", job=f"{pair[0]}.{pair[1]}", origin=origin)
        _LOG.info("Job %s attempt %d was offered to the pedal (%s).", pair[0], pair[1], origin)
        return None

    def _lamps_healthy(self) -> bool:
        return bool(getattr(self._indicator, "healthy", True))

    def _screen_ok(self) -> bool:
        """Whether the screen shows what the station says (``screen_healthy``); True when no
        screen is configured. A check that raises counts as a screen that does not."""
        check = self._screen_healthy
        if check is None:
            return True
        try:
            return bool(check())
        except Exception:
            _LOG.debug("The screen's health could not be read.", exc_info=True)
            return False

    def _screen_starting(self) -> bool:
        return self._clock() - self._started_at < self._screen_grace_s

    def _watch_lamps(self) -> None:
        """Lamps that may be lying, or since 2026-11-18 a screen that is not working, withdraw
        a job that is armed or previewing."""
        lamps = self._lamps_healthy()
        if lamps and self._screen_ok():
            return
        offer = self._offer
        snapshot = self._loop.snapshot
        if offer is None or offer.digest in self._withdrawals:
            return
        if snapshot.job_digest == offer.digest and snapshot.gate_state in (S.ARMED, S.PREVIEW):
            self._withdrawals[offer.digest] = _Withdrawal(cancel=False, detail="")
            if not lamps:
                self._loop.withdraw(LAMPS_BROKEN)
                _LOG.error("The lamps are not working, so the armed job was withdrawn.")
            else:
                self._loop.withdraw(SCREEN_BROKEN)
                _LOG.error("The screen is not working, so the armed job was withdrawn.")

    def _watch_journal(self) -> None:
        """A journal that has failed withdraws a job that is armed or previewing, as lamps
        that may lie do: until a restart no hold is recorded, so the pedal must not stay
        live (station.md, "A failed journal leaves the pedal dead")."""
        if not self._journal_latched():
            return
        offer = self._offer
        snapshot = self._loop.snapshot
        if offer is None or offer.digest in self._withdrawals:
            return
        if snapshot.job_digest == offer.digest and snapshot.gate_state in (S.ARMED, S.PREVIEW):
            self._withdrawals[offer.digest] = _Withdrawal(cancel=False, detail="")
            self._loop.withdraw(JOURNAL_BROKEN)
            _LOG.error("The job database failed, so the armed job was withdrawn.")

    # ------------------------------------------------------------ steps 7 and 8

    def _spool_out_due(self) -> bool:
        """Every 5 s, and whenever the journal or the status changed."""
        return self._events_dirty or self._clock() - self._events_at >= EVENTS_EVERY_S

    def _write_events(self) -> None:
        """Every unacknowledged event as a file in the outbox, again if it went missing."""
        try:
            for event in self._store.pending_events(MAX_HAVE):
                self._spool.write_event(
                    SpoolEvent(
                        event_id=event.event_id,
                        job_id=event.job_id,
                        attempt=event.attempt,
                        type=event.type,
                        at=event.at,
                        detail=event.detail,
                    )
                )
        except StoreError as error:
            self._journal_failed(error)
        except (OSError, ValueError) as error:
            self._spool_failed("events", error)
        else:
            self._errors.pop("events", None)

    def _write_spool_status(self, status: StationStatus) -> None:
        """The station's status for the fetcher, and the jobs the backend should see."""
        try:
            have = tuple(
                (job.id, job.attempt, job.state.value)
                for job in self._store.unfinished_for_backend()[:MAX_HAVE]
            )
            self._spool.write_status(
                SpoolStatus(
                    station=station_block(status, self._config.station_id),
                    have=have,
                    written_at=_iso(self._wall()),
                )
            )
        except StoreError as error:
            self._journal_failed(error)
        except (OSError, ValueError) as error:
            self._spool_failed("spool_status", error)
        else:
            self._errors.pop("spool_status", None)
            if "events" not in self._errors:
                self._events_dirty = False
                self._events_at = self._clock()

    def _spool_failed(self, what: str, error: BaseException) -> None:
        if what not in self._errors:
            _LOG.error("The spool folder could not be written: %s", error)
        self._errors[what] = SPOOL_BROKEN

    def _refresh_status(self) -> StationStatus:
        """The status from the laser loop's snapshot, with what the journal adds. A journal
        that cannot be read adds STATION_ERROR and keeps the job last seen; it never changes
        what the snapshot says about the laser, so a firing laser never looks calm."""
        try:
            job = self._shown_job()
            queue_length = len(self._store.list_jobs(_UNFINISHED))
        except StoreError as error:
            self._journal_failed(error)
            job, queue_length = self._status.job, self._status.queue_length
        status = self._build_status(self._loop.snapshot, job, queue_length)
        self._status = status
        return status

    def _show(self, status: StationStatus) -> None:
        now = self._clock()
        materials = self._config.materials
        # The hold's countdown ("Keep holding: 2 s", then "1 s") is not a change of its own:
        # each change writes the status file and the spool, and a hold is the one moment the
        # supervisor must answer the laser loop at once.
        message = KEEP_HOLDING if status.mode is StationMode.HOLDING else status.message
        key = (
            status.mode,
            message,
            status.problem,
            status.problem_detail,
            None if status.job is None else (status.job.id, status.job.attempt, status.job.state),
            status.last_outcome,
            status.warming_up,
            status.laser_connected,
            status.queue_length,
        )
        changed = key != self._shown_key
        self._shown_key = key
        if changed:
            self._events_dirty = True
            _LOG.info("Station: %s. %s", status.mode.value, status.message)
        try:
            self._indicator.show(frame_for(status, materials))
        except Exception:
            _LOG.exception("The lamps could not be given the station's state.")
        if changed or now - self._screen_at >= SCREEN_EVERY_S:
            self._screen_at = now
            self._draw(status, now)
        if changed or now - self._status_at >= STATUS_EVERY_S:
            try:
                write_status_file(self._config.status_path, self._status_document(status))
            except OSError as error:
                if "status" not in self._errors:
                    _LOG.error("The status file could not be written: %s", error)
                self._errors["status"] = STATUS_BROKEN
            else:
                self._errors.pop("status", None)
                self._status_at = now

    def _draw(self, status: StationStatus, now: float) -> None:
        if self._display is None:  # fed from its own thread
            return
        render = self._render
        if render is None:
            from laserstation.ui.display import render_frame  # noqa: PLC0415  (loads Pillow)

            render = self._render = render_frame
        try:
            image = render(status, materials=self._config.materials, blink_on=int(now * 2) % 2 == 0)
            self._display.show(image)
        except Exception:
            _LOG.exception("The screen could not be drawn.")

    def _status_document(self, status: StationStatus) -> dict[str, object]:
        return status_document(
            status, station_id=self._config.station_id, written_at=_iso(self._wall())
        )

    # ------------------------------------------------------------ the status

    def _build_status(
        self, snapshot: LoopSnapshot, job: Job | None, queue_length: int
    ) -> StationStatus:
        if snapshot.pedal_reads_slow:
            self._slow_seen_at = self._clock()
        mode = self._mode(snapshot)
        problem, detail = self._problem(snapshot, mode)
        warming = (
            snapshot.warmup_left_s is not None
            and snapshot.warmup_left_s > 0
            and snapshot.gate_state in (S.IDLE, S.ARMED, S.PREVIEW)
        )
        outcome = self._outcome if snapshot.gate_state is not S.OFFLINE else None
        # What makes the pedal not do what the screen would otherwise say, as fields, so the
        # small screen does not have to read the message (SCR-4).
        live = mode in (StationMode.ARMED, StationMode.PREVIEW)
        notice = self._notice
        if (
            notice is not None
            and notice[0] == _WARMUP_NOTICE
            and snapshot.warmup_left_s is not None
            and snapshot.warmup_left_s <= 0.0
        ):
            self._notice = notice = None
        notice_text = notice[0] if notice is not None and self._clock() < notice[1] else ""
        return StationStatus(
            mode=mode,
            message=self._message(
                mode,
                snapshot,
                job=job,
                problem=problem,
                detail=detail,
                outcome=outcome,
                warming=warming,
            ),
            job=job,
            queue_length=queue_length,
            laser_connected=snapshot.laser_connected,
            progress=snapshot.progress if mode is StationMode.MARKING else None,
            seconds_left=self._seconds_left(mode, snapshot),
            problem=problem,
            problem_detail=detail,
            last_outcome=outcome,
            warming_up=warming,
            pedal_ignored=live and snapshot.pedal_trusted is False,
            pedal_read_slowly=live and snapshot.pedal_reads_slow,
            notice=notice_text if live else "",
        )

    def _mode(self, snapshot: LoopSnapshot) -> StationMode:
        if self._not_commissioned is not None:
            return StationMode.NOT_COMMISSIONED
        if snapshot.heartbeat is None or snapshot.stopped:
            # A stopped loop has run its exit sequence: the pedal is dead whatever state the
            # gate was left in (its Shutdown changes no state).
            return StationMode.STARTING
        return _MODES[snapshot.gate_state]

    def _shown_job(self) -> Job | None:
        """The job that is next or under way: the current one, the one being prepared, or
        the first waiting for calibration."""
        if self._current is not None:
            return self._store.get_job(*self._current)
        if self._preparation is not None:
            job = self._preparation.job
            return self._store.get_job(job.id, job.attempt)
        if self._waiting:
            return self._waiting[0]
        return None

    def _problem(self, snapshot: LoopSnapshot, mode: StationMode) -> tuple[Problem | None, str]:
        lamps_late = self._clock() - self._started_at >= LAMPS_GRACE_S
        if not self._lamps_healthy() and lamps_late:
            return Problem.STATION_ERROR, LAMPS_BROKEN
        if not self._screen_starting() and not self._screen_ok():
            return Problem.STATION_ERROR, SCREEN_BROKEN
        for detail in self._errors.values():
            return Problem.STATION_ERROR, detail
        if mode is StationMode.NOT_COMMISSIONED:
            return Problem.NOT_COMMISSIONED, self._not_commissioned or ""
        if snapshot.gate_state is S.FAULT:
            kind = Problem.PEDAL if snapshot.fault_kind == "pedal" else Problem.LASER_LINK
            return kind, self._fault_detail
        if self._open_problem is not None and snapshot.gate_state is S.OFFLINE:
            return Problem.LASER_LINK, self._open_problem
        if self._outcome is Outcome.INTERRUPTED and snapshot.gate_state is not S.OFFLINE:
            return Problem.JOB_INTERRUPTED, ""
        if self._current is None and self._preparation is None and self._waiting:
            name = self._display_name(self._waiting[0].material)
            return Problem.NEEDS_CALIBRATION, f"A job for {name} is waiting."
        return None, ""

    def _message(
        self,
        mode: StationMode,
        snapshot: LoopSnapshot,
        *,
        job: Job | None,
        problem: Problem | None,
        detail: str,
        outcome: Outcome | None,
        warming: bool,
    ) -> str:
        if mode in _FIRING:  # whatever else is wrong, the laser may fire soon or is firing
            return self._firing_message(mode, snapshot)
        if snapshot.stopped:
            return STOPPING
        if problem is Problem.STATION_ERROR:
            return detail or PROBLEMS[problem].sentence
        if problem is Problem.PEDAL:
            return self._pedal_fault_message() or PROBLEMS[problem].sentence
        if problem is Problem.NOT_COMMISSIONED or mode is StationMode.FAULT:
            return PROBLEMS[problem or Problem.STATION_ERROR].sentence
        if mode in (StationMode.ARMED, StationMode.PREVIEW):
            # Why the pedal did not do what he wanted, before what it does (interlock D3,
            # D5 and D6): each says what to do.
            if snapshot.pedal_trusted is False:
                return PEDAL_HELD_AT_ARMING
            if snapshot.pedal_reads_slow:
                return PEDAL_READ_SLOWLY
            notice = self._notice
            if notice is not None and self._clock() < notice[1]:
                return notice[0]
        wait = math.ceil(snapshot.warmup_left_s or 0.0)
        hold_s = self._config.pedal.hold_s if self._config.pedal is not None else 2.0
        runnable = job is not None and job.state is not JobState.QUEUED
        text: dict[StationMode, str] = {
            StationMode.STARTING: "The station is starting.",
            StationMode.ARMED: f"Warming up: wait {wait} s, then tap."
            if warming
            else "Tap the pedal to show the red outline.",
            # Since the owner's decision of 2026-11-16: hold, then lift. Short enough for two
            # lines of the screen's large text.
            StationMode.PREVIEW: f"Warming up: wait {wait} s, then hold {hold_s:g} s and lift "
            "to engrave."
            if warming
            else (
                f"Hold {hold_s:g} s, then lift to engrave."
                if self._config.gate.auto_preview
                else f"Hold {hold_s:g} s, then lift to engrave; tap to stop the red dot."
            ),
        }
        if mode in text:
            return text[mode]
        if problem is Problem.LASER_LINK:
            return PROBLEMS[problem].sentence
        if problem is Problem.JOB_INTERRUPTED:
            return "The engraving did not finish. Switch the laser off and look at the blank."
        if mode is StationMode.NOT_ARMED:
            has_buttons = self._config.buttons.kind == "two"
            if outcome is Outcome.DONE:
                if runnable and self._config.gate.auto_arm:
                    return "Done. Next job will preview automatically in a moment."
                if runnable and has_buttons:
                    return (
                        "Done. Press button B on the Pi to arm the next job, or switch the "
                        "laser off."
                    )
                return "Done. Switch the laser off and take the part out."
            if outcome is Outcome.STOPPED:
                return "Stopped with the pedal. Switch the laser off; the blank is scrap."
            if runnable:
                if self._config.gate.auto_arm:
                    return "Next job will preview automatically in a moment."
                if has_buttons:
                    return (
                        "Press button B on the Pi to arm the waiting job, or switch the laser "
                        "off and on."
                    )
                return "Switch the laser off and on to arm the waiting job."
            return "Nothing to engrave. Switch the laser off."
        if problem is Problem.NEEDS_CALIBRATION:
            return PROBLEMS[problem].sentence
        if job is not None and job.state is not JobState.QUEUED:
            name = self._display_name(job.material)
            return f"Load a {name} blank, then switch the laser on."
        if job is not None:
            return "A job is being prepared."
        return "Nothing to engrave."

    def _firing_message(self, mode: StationMode, snapshot: LoopSnapshot) -> str:
        """What he does while the laser may fire soon or fires (the owner's decision of
        2026-11-16): keep holding, counting down in whole seconds; then lift the foot, which
        engraves; then, while it engraves, press only to stop."""
        if mode is StationMode.HOLDING:
            left = snapshot.seconds_left
            if left is None:
                left = self._config.pedal.hold_s if self._config.pedal is not None else 2.0
            return KEEP_HOLDING.format(seconds=max(1, math.ceil(left)))
        if mode is StationMode.RELEASING:
            return LIFT_TO_ENGRAVE
        return ENGRAVING_NOW

    def _pedal_fault_message(self) -> str | None:
        """A pedal fault said as what happened, where the station knows more than "stuck":
        readings too far apart (interlock D5), or a foot kept down, or an unsteady signal,
        after the laser had started (interlock D9). None for the plain sentence."""
        pedal = self._config.pedal
        stuck_s = pedal.stuck_s if pedal is not None else 10.0
        seen = self._slow_seen_at
        if seen is not None and self._clock() - seen <= stuck_s + SLOW_FAULT_WINDOW_S:
            return PEDAL_READ_SLOWLY_FAULT
        if not self._pedal_stop_while_emitting:
            return None
        if self._fault_detail == _STUCK:
            return (
                f"The engraving stopped because the pedal stayed down for {stuck_s:g} s after "
                "it began: lift your foot, then switch the laser off and look at the blank."
            )
        return (
            "The engraving stopped because the pedal signal became unsteady: lift your foot, "
            "then switch the laser off and look at the blank."
        )

    def _seconds_left(self, mode: StationMode, snapshot: LoopSnapshot) -> float | None:
        if mode in (StationMode.ARMED, StationMode.PREVIEW):
            if snapshot.warmup_left_s is not None and snapshot.warmup_left_s > 0:
                return snapshot.warmup_left_s
            return snapshot.seconds_left
        if mode in (StationMode.HOLDING, StationMode.RELEASING):
            return snapshot.seconds_left
        if mode is StationMode.MARKING and self._prepared is not None:
            done = snapshot.progress or 0.0
            return max(0.0, self._prepared.mark.est_seconds * (1.0 - done))
        return None

    def _display_name(self, material: str) -> str:
        profile = self._config.materials.get(material)
        return profile.display_name if profile is not None else material


# --------------------------------------------------------------------- helpers


def _passes_from_dicts(raw_passes: Sequence[Mapping[str, object]]) -> tuple[PassSpec, ...]:
    checked = check_passes(list(raw_passes))
    specs: list[PassSpec] = []
    for item in checked:
        params = LaserParams(
            power_pct=float(item["power_pct"]),  # type: ignore[arg-type]
            speed_mm_s=float(item["speed_mm_s"]),  # type: ignore[arg-type]
            frequency_khz=float(item["frequency_khz"]),  # type: ignore[arg-type]
        )
        if item["kind"] == "hatch":
            specs.append(
                PassSpec(
                    name=str(item["name"]),
                    kind="hatch",
                    params=params,
                    line_spacing_mm=float(item["line_spacing_mm"]),  # type: ignore[arg-type]
                    angle_deg=float(item["angle_deg"]),  # type: ignore[arg-type]
                    bidirectional=bool(item["bidirectional"]),
                )
            )
        else:
            specs.append(PassSpec(name=str(item["name"]), kind="contour", params=params))
    return tuple(specs)


def _passes_from_json(text: str) -> tuple[PassSpec, ...]:
    try:
        parsed = json.loads(text)
    except ValueError as error:
        raise PlanError("The job's stored laser passes are not valid JSON.") from error
    try:
        return _passes_from_dicts(parsed)
    except (TypeError, ValueError) as error:
        raise PlanError(str(error)) from error


def _check_custom_passes(specs: Sequence[PassSpec], material: str, limits: PlanLimits) -> None:
    for spec in specs:
        check_pass(spec, limits, f"Pass {spec.name!r}")
    if len(specs) >= 2:
        total = math.fsum(pass_dose(spec, limits) for spec in specs)
        if not total <= limits.max_dose_j_mm2:
            raise PlanError(
                f"Together the {len(specs)} passes for {material!r} would put up to "
                f"{total:.2f} J/mm2 into the part, above the limit max_dose_j_mm2 of "
                f"{limits.max_dose_j_mm2!r}."
            )


def job_profile(
    job: Job,
    config: StationConfig,
    *,
    passes_json: str | None = None,
    test_spec: str | None = None,
) -> MaterialProfile:
    existing = config.materials.get(job.material)
    if passes_json is not None:
        passes = _passes_from_json(passes_json)
        if existing is not None:
            return replace(existing, passes=passes, calibrated=True)
        return MaterialProfile(
            name=job.material,
            display_name=job.material.replace("-", " ").title(),
            lamp="gold",
            led_rgb=(1.0, 0.75, 0.25),
            calibrated=True,
            passes=passes,
        )
    if existing is not None:
        return existing
    if test_spec is not None:
        spec = grid_spec_from_json(test_spec)
        return MaterialProfile(
            name=job.material,
            display_name=job.material.replace("-", " ").title(),
            lamp="gold",
            led_rgb=(1.0, 0.75, 0.25),
            calibrated=True,
            passes=(spec.base,),
        )
    raise PlanError(f"The station has no settings for the material {job.material}.")


def _effective_controller(base: ControllerSettings, preview_json: str | None) -> ControllerSettings:
    """Overlay validated per-job red-preview preferences onto ``base``.

    Never touches mark power/speed/frequency or safety limits, and never turns on design
    outlines when the station's own ``controller.preview_outline`` is false.
    """
    if not preview_json:
        return base
    try:
        raw = json.loads(preview_json)
        parsed = check_preview_settings(raw)
    except (ValueError, TypeError) as exc:
        raise PlanError(str(exc) or "The job's red-preview settings could not be read.") from None
    changes: dict[str, object] = {}
    if "speed_mm_s" in parsed:
        changes["preview_speed_mm_s"] = float(parsed["speed_mm_s"])  # type: ignore[arg-type]
    if "outline" in parsed:
        changes["preview_outline"] = bool(base.preview_outline and parsed["outline"])
    if "tolerance_mm" in parsed:
        changes["preview_tolerance_mm"] = float(parsed["tolerance_mm"])  # type: ignore[arg-type]
    return replace(base, **changes) if changes else base


def check_prepared(
    prepared: Prepared,
    job: Job,
    config: StationConfig,
    *,
    test_spec: str | None = None,
    passes_json: str | None = None,
    preview_json: str | None = None,
) -> None:
    """The checks the trusted process makes on what the child process handed back, before
    the job may be offered. Raises ``PlanError``.

    1. The plan is this job's.
    2. ``check_plan`` (addendum section 4): the limits.
    3. The laser settings match the job's profile (either its explicit passes or the
       configured material preset) pass for pass and in line spacing; for a test grid
       (``test_spec``), each pass is a cell or the label with the grid's settings.
    4. Every mark lies inside the red outline (``plan.preview``), and both the outline and
       the marks lie inside the jig's engrave window mapped to FIELD.
    5. The byte verifier ties both the preview and mark bytes to that plan.
    """
    plan = prepared.plan
    if (plan.job_id, plan.attempt, plan.material) != (job.id, job.attempt, job.material):
        raise PlanError("The prepared plan is for another job.")
    dark_trial = dark_trial_of(job, test_spec, config.jig, config.plan_limits)
    check_plan(plan, config.plan_limits, config.field, dark_trial=dark_trial)
    if test_spec is None:
        profile = job_profile(job, config, passes_json=passes_json)
        _check_material_settings(plan, profile)
    else:
        spec = grid_spec_from_json(test_spec)
        check_grid_job(job, spec, config.jig, config.plan_limits)
        _check_grid_settings(plan, spec, config.plan_limits)
    _check_marks_inside_outline(plan)
    _check_inside_engrave_window(plan, config.jig, config.field)
    controller = _effective_controller(config.controller, preview_json)
    verify_preview(prepared.preview, config.field, controller, plan=plan)
    verify_mark(prepared.mark, plan, config.field, config.controller, config.mark_limits)


OUTLINE_SLACK_MM = 0.01
"""How far a mark or outline may lie outside its boundary: rounding only, far below what shows."""
_SPACING_SLACK = 1e-6


def _check_material_settings(plan: CompiledPlan, profile: MaterialProfile) -> None:
    got = [(plan_pass.name, _settings(plan_pass.params)) for plan_pass in plan.passes]
    wanted = [(spec.name, _settings(spec.params)) for spec in profile.passes]
    if got != wanted:
        raise PlanError(
            f"The plan's laser settings are not the material {profile.name}'s own, pass for pass."
        )
    for plan_pass, spec in zip(plan.passes, profile.passes, strict=True):
        if spec.kind == "hatch":
            spacing = measured_pass_spacing(plan_pass)
            if spacing is None or spacing < spec.line_spacing_mm * (1.0 - _SPACING_SLACK):
                raise PlanError(
                    f"Pass {plan_pass.name!r} is not hatched at the material {profile.name}'s "
                    "line spacing."
                )


def _check_grid_settings(plan: CompiledPlan, spec: GridSpec, limits: PlanLimits) -> None:
    wanted = {spec.label.name: _settings(spec.label.params)}
    spacings: dict[str, float | None] = {
        spec.label.name: spec.label.line_spacing_mm if spec.label.kind == "hatch" else None
    }
    for row, row_value in enumerate(spec.rows.values, 1):
        for column, column_value in enumerate(spec.columns.values, 1):
            params = spec.base.params
            line_spacing = float(spec.base.line_spacing_mm)
            for axis, value in ((spec.rows.name, row_value), (spec.columns.name, column_value)):
                if axis == "line_spacing_mm":
                    line_spacing = float(value)
                else:
                    params = replace(params, **{axis: float(value)})
            cell_name = f"cell r{row} c{column}"
            wanted[cell_name] = _settings(params)
            spacings[cell_name] = line_spacing
            if spec.dark_trial or spec.cross_hatch:
                cross_name = f"{cell_name}{CROSS_PASS_SUFFIX}"
                wanted[cross_name] = _settings(params)
                spacings[cross_name] = line_spacing
    names = [plan_pass.name for plan_pass in plan.passes]
    if len(set(names)) != len(names):
        raise PlanError("The test grid's plan has two passes with the same name.")
    for plan_pass in plan.passes:
        if wanted.get(plan_pass.name) != _settings(plan_pass.params):
            raise PlanError(
                f"The test grid's pass {plan_pass.name!r} has laser settings the grid does not "
                "ask for."
            )
        if spec.dark_trial and plan_pass.name == spec.label.name:
            measured_pass_dose(plan_pass, limits)
        expected_spacing = spacings.get(plan_pass.name)
        if expected_spacing is not None:
            spacing = measured_pass_spacing(plan_pass)
            if spacing is None or spacing < expected_spacing * (1.0 - _SPACING_SLACK):
                raise PlanError(
                    f"The test grid's pass {plan_pass.name!r} is not hatched at the grid's "
                    "line spacing."
                )


def _settings(params: LaserParams) -> tuple[float, float, float, int | None]:
    return (
        float(params.power_pct),
        float(params.speed_mm_s),
        float(params.frequency_khz),
        params.pulse_width_ns,
    )


def _convex_sides(corners: Sequence[Point], what: str) -> list[tuple[float, float, float]]:
    if len(corners) < 3:
        raise PlanError(f"{what} has fewer than three corners.")
    edges = list(zip(corners, [*corners[1:], corners[0]], strict=True))
    area = sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in edges) / 2.0
    if not math.isfinite(area) or abs(area) < 1e-6:
        raise PlanError(f"{what} encloses no area.")
    turn = 1.0 if area > 0 else -1.0  # +1: the corners go anticlockwise
    sides: list[tuple[float, float, float]] = []
    for index, ((x0, y0), (x1, y1)) in enumerate(edges):
        length = math.hypot(x1 - x0, y1 - y0)
        x2, y2 = edges[(index + 1) % len(edges)][1]
        if length == 0 or turn * ((x1 - x0) * (y2 - y1) - (y1 - y0) * (x2 - x1)) < 0:
            raise PlanError(f"{what} is not a plain convex shape.")
        nx, ny = -turn * (y1 - y0) / length, turn * (x1 - x0) / length
        sides.append((nx, ny, nx * x0 + ny * y0))
    return sides


def _marks_inside_sides(
    plan: CompiledPlan, sides: Sequence[tuple[float, float, float]], message: str
) -> None:
    if not any(plan_pass.paths for plan_pass in plan.passes):
        return
    min_x, min_y, max_x, max_y = plan.bounds_mm
    for nx, ny, level in sides:
        support_x = min_x if nx >= 0 else max_x
        support_y = min_y if ny >= 0 else max_y
        if nx * support_x + ny * support_y - level >= -OUTLINE_SLACK_MM:
            continue
        for plan_pass in plan.passes:
            for path in plan_pass.paths:
                for x, y in path.points:
                    if nx * x + ny * y - level < -OUTLINE_SLACK_MM:
                        raise PlanError(message)


def _check_marks_inside_outline(plan: CompiledPlan) -> None:
    """Every point of every mark and preview contour inside the red bounding box, a convex
    polygon, within ``OUTLINE_SLACK_MM``. Mark segments then lie inside it too."""
    sides = _convex_sides(plan.preview, "The red outline")
    _marks_inside_sides(
        plan, sides, "A mark of the plan lies outside the red outline the operator sees."
    )
    for ring in plan.preview_contours:
        for x, y in ring:
            for nx, ny, level in sides:
                if nx * x + ny * y - level < -OUTLINE_SLACK_MM:
                    raise PlanError(
                        "A preview contour lies outside the red bounding box the operator sees."
                    )


def _check_inside_engrave_window(
    plan: CompiledPlan, jig: JigCalibration, field: FieldCalibration
) -> None:
    """Every preview corner, preview contour and mark point inside the jig's engrave window."""
    to_field = check_calibration(jig, field)
    x0, y0, x1, y1 = jig.engrave_window_mm
    window = to_field.points(((x0, y0), (x1, y0), (x1, y1), (x0, y1)))
    sides = _convex_sides(window, "The jig's engrave window")
    for x, y in plan.preview:
        for nx, ny, level in sides:
            if nx * x + ny * y - level < -OUTLINE_SLACK_MM:
                raise PlanError("The red outline reaches outside the jig's engrave window.")
    for ring in plan.preview_contours:
        for x, y in ring:
            for nx, ny, level in sides:
                if nx * x + ny * y - level < -OUTLINE_SLACK_MM:
                    raise PlanError("A preview contour reaches outside the jig's engrave window.")
    _marks_inside_sides(plan, sides, "A mark of the plan lies outside the jig's engrave window.")


def station_block(status: StationStatus, station_id: str) -> dict[str, object]:
    """The "station" block of the device API (``docs/device-api.md``)."""
    job = status.job
    current = None
    if job is not None and job.source == "backend":
        current = {"job_id": job.id, "attempt": job.attempt}
    return {
        "id": station_id,
        "version": __version__,
        "mode": API_MODES.get(status.mode, status.mode.value),
        "message": status.message[:MAX_MESSAGE_CHARS],
        "problem": None if status.problem is None else status.problem.value,
        "current_job": current,
        "last_outcome": None if status.last_outcome is None else status.last_outcome.value,
        "laser_connected": status.laser_connected,
        "queue_length": status.queue_length,
    }


def can_button_arm(status: StationStatus) -> bool:
    """Whether a waiting READY job can be armed right now via Button B (laser already on)."""
    return (
        status.mode is StationMode.NOT_ARMED
        and status.laser_connected
        and status.problem is None
        and status.last_outcome is not Outcome.INTERRUPTED
        and status.job is not None
        and status.job.state is JobState.READY
    )


def status_document(
    status: StationStatus, *, station_id: str, written_at: str
) -> dict[str, object]:
    """What ``run_dir/status.json`` holds: the status in plain JSON. No artwork, no label."""
    job = status.job
    return {
        "station_id": station_id,
        "version": __version__,
        "mode": status.mode.value,
        "message": status.message,
        "problem": None if status.problem is None else status.problem.value,
        "problem_detail": status.problem_detail,
        "job": None
        if job is None
        else {
            "job_id": job.id,
            "attempt": job.attempt,
            "state": job.state.value,
            "material": job.material,
            "kind": job.kind,
            "source": job.source,
        },
        "queue_length": status.queue_length,
        "laser_connected": status.laser_connected,
        "last_outcome": None if status.last_outcome is None else status.last_outcome.value,
        "warming_up": status.warming_up,
        "can_button_arm": can_button_arm(status),
        "progress": status.progress,
        "seconds_left": status.seconds_left,
        "written_at": written_at,
    }


def iso_now() -> str:
    """The current UTC time as the status file and the spool write it."""
    return _iso(_utc_now())


def write_status_file(path: Path, document: Mapping[str, object]) -> None:
    """Write ``document`` as JSON to ``path`` whole or not at all, readable by everyone."""
    data = json.dumps(document, ensure_ascii=True, sort_keys=True).encode("ascii") + b"\n"
    write_atomic(path, data, mode=0o644)


def _failure(error: BaseException | None) -> str:
    """The plain sentence a job that could not be prepared is FAILED with."""
    if isinstance(error, (ArtworkError, PlanError, ConfigError, StationError)):
        text = _one_line(str(error))
        if text:
            return text[:500]
    if error is not None:
        _LOG.error("Preparing a job hit an error it did not expect: %s", type(error).__name__)
    return "The job could not be prepared."


def _lower_first(text: str) -> str:
    """A sentence made into a clause: its first letter in lower case."""
    return text[:1].lower() + text[1:]


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
