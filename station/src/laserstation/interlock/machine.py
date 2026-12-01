"""The pedal gate: one pure state machine that decides when the laser may emit.

The laser thread feeds it events and carries out the actions it returns, in order.
An engrave action comes out only at the end of one path::

    laser switched on with a job waiting -> ARMED -tap-> PREVIEW
        -clean press-> HOLDING -HOLD-> RELEASING -the release, in time-> STARTING
        -> ENGRAVING -> SPENT

The laser fires on the release after a completed hold, never on the hold itself (the
owner's decision of 2026-11-16). A failing pedal cable can make a brief contact (a tap)
and then a lasting one, which reads as a clean two-second hold; a lasting short never
releases, so it can no longer fire. The completed hold enters RELEASING and is reported
("hold_completed", "Lift your foot to engrave."); the clean release of that same press,
within ``release_window_s`` of the completed hold, is what issues the permit, judged then
on the same conditions as before (the job recorded, the red outline fresh). A pedal still
down when the window ends, or a release that comes later, fires nothing: back to PREVIEW
with "hold_cancelled" and ``HELD_TOO_LONG``.

No I/O, no clock, no threads. The only randomness is the permit's nonce.

How to read this file: the event and action types come first, then ``_TABLE``, which
is the contract's transition table row for row, then ``Gate``, which looks an event up
in the table. Anything the table does not list changes nothing and returns nothing.

Time. Every event carries the time it was made. The gate keeps the latest time it has
seen as its clock and checks every rule against the clock, never against an event's
own stamp: a pedal event describes a press that began a little earlier, and that must
not make a preview look older than it is.

Rows added after the review of 2026-11-16 (the designer's rulings 1 and 2), each marked
in ``_TABLE``: a stall (a Tick more than ``max_tick_gap_s`` after the previous one) in
ENGRAVING, or in STARTING once the link has redeemed the permit, stops the link and ends
the job (33b), and before redemption spends the permit (33c); in STARTING a new press
stops and a stuck or unstable pedal faults, as in ENGRAVING (25b, 28b); and the link's
``EngraveStarted`` is believed only for a permit it redeemed, otherwise it is a link
fault (23, 23b).

Added with the owner's decision of 2026-11-16 (rulings 7 and 9):

* A ``Tick`` with ``stalled=True`` is a stall whatever its time: the laser loop sends one as
  soon as the laser link has caught a stall by its own guard (shorter than
  ``max_tick_gap_s``, longer than the link's limit), so the stall rows end the work at once
  and with their own sentences. In HOLDING and RELEASING a stall says
  ``STALLED_DURING_HOLD``: tap, then hold again.
* Row 31b: in STARTING and ENGRAVING a pedal that cannot be read (``Pedal(LOST)``, or
  ``Pedal(SLOW)``: readings more than ``debounce_s`` apart for over half a second) stops the
  job, SPENT, "interrupted" with ``PEDAL_UNREADABLE``: a job that cannot be stopped by the
  pedal must not keep running. When the gate's own ticks show the station stalled, the
  sentence is the stall's.

Added after the verifiers' defects of 2026-11-17:

* Row 31c (D2): ``Pedal(SLOW)`` in HOLDING or RELEASING ends the hold as LOST does: ARMED,
  ``StopLink``, "preview_off" with ``PEDAL_SLOW_IN_HOLD``.
* Row 20b (start attack D6): ``Pedal(HOLD_LOST)`` in HOLDING, a hold that can no longer
  complete, goes back to PREVIEW with "hold_cancelled" and ``HOLD_BROKEN``.
* Row 22d (D3): a release more than ``max_tick_gap_s`` after the last Tick, or with no Tick
  at all, is a stall: ARMED, ``StopLink``, "preview_off" with ``STALLED_DURING_HOLD``. Ruling
  7 holds inside the gate, not only by the laser loop's order of events.
"""

# ruff: noqa: ARG001 - every table function takes (gate, event), used or not

from __future__ import annotations

import math
import secrets
from collections.abc import Callable
from dataclasses import dataclass, fields
from enum import Enum
from typing import Any, Literal, get_args

from laserstation.errors import ConfigError
from laserstation.interlock.pedal import PedalEvent, PedalEventKind
from laserstation.model import Permit

FaultKind = Literal["pedal", "link"]


class GateState(str, Enum):  # noqa: UP042 - written as the contract and model.py write it
    OFFLINE = "offline"
    """No controller on USB."""
    IDLE = "idle"
    """Just switched on; an offer may still arm it."""
    ARMED = "armed"
    """A verified job is loaded; a tap starts the preview."""
    PREVIEW = "preview"
    """Red dot tracing."""
    HOLDING = "holding"
    """The pedal is being held; the light warns."""
    RELEASING = "releasing"
    """The hold has completed; lifting the foot within ``release_window_s`` engraves. Added
    for the owner's decision of 2026-11-16 (fire on the release)."""
    STARTING = "starting"
    """The permit is out; the link is starting the laser."""
    ENGRAVING = "engraving"
    SPENT = "spent"
    """Nothing more can happen until the laser is switched off and on."""
    FAULT = "fault"


RELEASE_WINDOW_MIN_S = 0.5
"""The shortest ``release_window_s``: a foot needs a moment to lift once the light says so."""
RELEASE_WINDOW_MAX_S = 5.0
"""The longest ``release_window_s``: a release long after the hold is no longer the act of
lifting the foot to engrave."""


@dataclass(frozen=True)
class GateConfig:
    arm_window_s: float = 30.0
    """After power-on, how long an offer may still arm."""
    arm_timeout_s: float = 600.0
    """Armed with no pedal activity this long: spent."""
    warmup_s: float = 60.0
    """No engraving this soon after the controller appears."""
    min_preview_s: float = 2.0
    """The hold may begin only this long after the preview started."""
    preview_timeout_s: float = 60.0
    preview_status_max_age_s: float = 0.3
    permit_ttl_s: float = 1.0
    local_rearm_s: float = 5.0
    """A local arm command is refused this soon after a job ended."""
    max_tick_gap_s: float = 0.5
    pedal_fault_clear_s: float = 5.0
    release_window_s: float = 3.0
    """After the hold completes, how long a release still engraves (RELEASING). Added for the
    owner's decision of 2026-11-16. 0.5 to 5.0 s, and less than the pedal's ``stuck_s`` minus
    its ``hold_s`` (``check_release_window``), so the window always ends before a foot kept
    down could read as a stuck pedal."""
    auto_arm: bool = False
    """When true, the supervisor automatically arms a ready job while the laser is on (IDLE
    or SPENT, respecting ``local_rearm_s``) instead of requiring a power cycle or button press."""
    auto_preview: bool = False
    """When true, arming a job starts the red-dot preview immediately and keeps it running
    without a timeout or tap-to-toggle off. The pedal only fires (hold + lift) and stops."""

    def __post_init__(self) -> None:
        def refuse(what: str) -> None:
            raise ConfigError(f"The gate settings are not allowed: {what}.")

        for field in fields(self):
            value = getattr(self, field.name)
            if field.name in ("auto_arm", "auto_preview"):
                if type(value) is not bool:
                    refuse(f"{field.name} must be true or false")
                continue
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                refuse(f"{field.name} must be a number of seconds, zero or more")
        if min(self.preview_status_max_age_s, self.permit_ttl_s, self.max_tick_gap_s) <= 0:
            refuse("preview_status_max_age_s, permit_ttl_s and max_tick_gap_s must be above zero")
        if self.preview_timeout_s <= self.min_preview_s:
            refuse("preview_timeout_s must be longer than min_preview_s")

        # The floors of the contract. No file can go past them.
        if self.warmup_s > 300.0:
            refuse("warmup_s must be at most 300")
        if self.min_preview_s < 1.0:
            refuse("min_preview_s must be at least 1.0")
        if self.preview_timeout_s > 300.0:
            refuse("preview_timeout_s must be at most 300")
        if self.permit_ttl_s > 3.0:
            refuse("permit_ttl_s must be at most 3.0")
        if self.arm_window_s > 120.0:
            refuse("arm_window_s must be at most 120")
        if self.arm_timeout_s > 3600.0:
            refuse("arm_timeout_s must be at most 3600")
        if not RELEASE_WINDOW_MIN_S <= self.release_window_s <= RELEASE_WINDOW_MAX_S:
            refuse("release_window_s must be from 0.5 to 5.0")


def check_release_window(cfg: GateConfig, *, hold_s: float, stuck_s: float) -> None:
    """Raise ``ConfigError`` unless ``cfg.release_window_s`` is less than ``stuck_s - hold_s``
    (the pedal's own settings). Then a foot kept down after the hold always meets the end of
    the window ("held too long") before the monitor could call the pedal stuck. ``Gate``
    applies this with the times it is given; a configuration loader can apply it too."""
    numbers = all(type(v) in (int, float) and math.isfinite(v) for v in (hold_s, stuck_s))
    if not numbers or not cfg.release_window_s < stuck_s - hold_s:
        raise ConfigError(
            "The gate settings are not allowed: release_window_s must be less than the "
            "pedal's stuck_s minus its hold_s."
        )


HARDWARE_MIN_WARMUP_S = 0.0
HARDWARE_MIN_LOCAL_REARM_S = 5.0
HARDWARE_MAX_TICK_GAP_S = 0.5
HARDWARE_MAX_PREVIEW_STATUS_AGE_S = 0.5


def check_hardware_limits(cfg: GateConfig) -> None:
    """Raise ``ConfigError`` for gate settings that would switch a safety rule off on the
    real machine (interlock D8): a lockout between jobs under 5 s (H10), a stall limit over
    0.5 s (H8), or a preview status older than 0.5 s still believed.

    ``warmup_s`` is owner-configurable from 0 to 300 s (owner decision of 2026-11-30;
    recommended 15 s). The exhaustive searches and simulator tests still run on short
    deadlines; the station's configuration applies these in hardware mode."""

    def refuse(what: str) -> None:
        raise ConfigError(f"The gate settings are not allowed with the real laser: {what}.")

    if cfg.warmup_s < HARDWARE_MIN_WARMUP_S:
        refuse("warmup_s must be at least 0")
    if cfg.local_rearm_s < HARDWARE_MIN_LOCAL_REARM_S:
        refuse("local_rearm_s must be at least 5")
    if cfg.max_tick_gap_s > HARDWARE_MAX_TICK_GAP_S:
        refuse("max_tick_gap_s must be at most 0.5")
    if cfg.preview_status_max_age_s > HARDWARE_MAX_PREVIEW_STATUS_AGE_S:
        refuse("preview_status_max_age_s must be at most 0.5")


# ------------------------------------------------------------------------- events in


@dataclass(frozen=True)
class Attached:
    at: float
    fresh: bool
    """The controller had been absent at least 5 s, and the service was already running."""


@dataclass(frozen=True)
class Detached:
    at: float


@dataclass(frozen=True)
class LinkFault:
    at: float
    detail: str


@dataclass(frozen=True)
class Tick:
    at: float
    stalled: bool = False
    """The laser link caught a stall by its own guard since the previous Tick (added for the
    owner's ruling 7 of 2026-11-16). The gate treats this Tick as one that came more than
    ``max_tick_gap_s`` after the previous one, whatever its time."""


@dataclass(frozen=True)
class Pedal:
    event: PedalEvent


@dataclass(frozen=True)
class Offer:
    at: float
    job_digest: str
    origin: Literal["power_on", "local"]


@dataclass(frozen=True)
class Withdraw:
    at: float
    reason: str


@dataclass(frozen=True)
class PreviewStatus:
    """Sent every tick while the link is previewing."""

    at: float
    loops: int


@dataclass(frozen=True)
class JournalReady:
    at: float
    job_digest: str


@dataclass(frozen=True)
class JournalFailed:
    at: float


@dataclass(frozen=True)
class EngraveStarted:
    at: float


@dataclass(frozen=True)
class EngraveRefused:
    """Nothing was sent that could emit."""

    at: float
    detail: str


@dataclass(frozen=True)
class EngraveFinished:
    at: float


@dataclass(frozen=True)
class Shutdown:
    at: float


Event = (
    Attached
    | Detached
    | LinkFault
    | Tick
    | Pedal
    | Offer
    | Withdraw
    | PreviewStatus
    | JournalReady
    | JournalFailed
    | EngraveStarted
    | EngraveRefused
    | EngraveFinished
    | Shutdown
)
_EVENT_TYPES = get_args(Event)


# ----------------------------------------------------------------------- actions out


@dataclass(frozen=True)
class StartPreview:
    job_digest: str


@dataclass(frozen=True)
class StopLink:
    """Run the exit sequence."""

    reason: str


@dataclass(frozen=True)
class RequestJournal:
    """Ask the supervisor to record, durably, that this job may now be marked."""

    job_digest: str


@dataclass(frozen=True)
class StartEngrave:
    permit: Permit


@dataclass(frozen=True)
class Report:
    """For the supervisor, the audit log and the indicator."""

    kind: str
    detail: str = ""


Action = StartPreview | StopLink | RequestJournal | StartEngrave | Report


# ---------------------------------------------------------- what the table rows use
#
# Each function takes the gate and the event. A "when" function is a row's condition.
# A "do" function returns a row's actions and writes down what the row says to
# remember; it runs before the state changes, so it still sees the old state.

S = GateState
K = PedalEventKind

_ANY = frozenset(S)
_ATTACHED = _ANY - {S.OFFLINE}
_WITH_JOB = frozenset({S.ARMED, S.PREVIEW, S.HOLDING, S.RELEASING, S.STARTING, S.ENGRAVING})
_PEDAL_LIVE = frozenset({S.ARMED, S.PREVIEW, S.HOLDING, S.RELEASING})
_PREVIEWING = frozenset({S.PREVIEW, S.HOLDING, S.RELEASING})
_IN_A_HOLD = frozenset({S.HOLDING, S.RELEASING})
"""A hold under way or completed: the journal's answer belongs to it."""
_EMITTING = frozenset({S.STARTING, S.ENGRAVING})

_FOOT = frozenset({K.DOWN, K.UP, K.TAP, K.HOLD})  # what counts as pedal activity
_TROUBLE = {K.STUCK: "The pedal is stuck down.", K.UNSTABLE: "The pedal signal is unstable."}

_POWER_CYCLE = "Switch the laser off and on to arm this job."

STOPPED_WITH_PEDAL = "Stopped with the pedal."
"""The ``interrupted`` detail of a stop made with the pedal (the job was stopped on purpose)."""
STALLED_WHILE_ENGRAVING = "The station stalled while engraving."
"""The ``interrupted`` detail of a stall while the laser may have been running (ruling 1)."""
NOT_PERMITTED = "The laser link said it had started without a permit from the pedal."
"""The ``fault`` and ``interrupted`` detail of a start the gate never permitted (ruling 2)."""
LIFT_TO_ENGRAVE = "Lift your foot to engrave."
"""The ``hold_completed`` detail: the hold is complete and the release will engrave (the
owner's decision of 2026-11-16). For the lamps, the buzzer and the screen."""
HELD_TOO_LONG = (
    "The pedal was held too long, so nothing was engraved: lift your foot, then hold it again."
)
"""The ``hold_cancelled`` detail when the release did not come within ``release_window_s``."""
STALLED_DURING_HOLD = (
    "The station stalled during the hold, so nothing was engraved: tap, then hold again."
)
"""The ``preview_off`` detail of a stall in HOLDING or RELEASING (the owner's ruling 7)."""
STALLED = "The station stalled."
"""The ``preview_off`` detail of a stall in PREVIEW."""
PEDAL_UNREADABLE = "The pedal could not be read while engraving."
"""The ``interrupted`` detail of row 31b (the owner's ruling 9 of 2026-11-16, built on the
designer's recommendation): in STARTING or ENGRAVING the pedal could not be read reliably
(LOST, or SLOW), so a stop press could have gone unseen and the job was stopped."""
HOLD_BROKEN = (
    "The pedal reading broke during the hold, so nothing was engraved: lift your foot, then "
    "hold again."
)
"""The ``hold_cancelled`` detail of row 20b: the monitor said HOLD_LOST, so the hold under way
can no longer complete (the verifiers' start attack D6 of 2026-11-17)."""
PEDAL_SLOW_IN_HOLD = (
    "The pedal could not be read reliably during the hold, so nothing was engraved: "
    "tap, then hold again."
)
"""The ``preview_off`` detail of row 31c: SLOW in HOLDING or RELEASING (the verifiers' defect
D2 of 2026-11-17). The hold ends as a lost reading ends it."""


def _interrupted(g: Gate, detail: str) -> tuple[Action, ...]:
    return (Report("interrupted", detail),) if g._state in _EMITTING else ()


def _stop_if_previewing(g: Gate, reason: str) -> tuple[Action, ...]:
    return (StopLink(reason),) if g._state in _PREVIEWING else ()


def _detached(g: Gate, ev: Detached) -> tuple[Action, ...]:
    lost = _interrupted(g, "The laser lost power or USB while engraving.")
    return (Report("detached"), *lost)


def _link_fault(g: Gate, ev: LinkFault) -> tuple[Action, ...]:
    lost = _interrupted(g, "The link to the laser failed while engraving.")
    return (StopLink("link fault"), Report("fault", ev.detail), *lost)


def _shut_down(g: Gate, ev: Shutdown) -> tuple[Action, ...]:
    lost = _interrupted(g, "The station shut down while engraving.")
    g._closed = True  # from here on the gate gives nothing more; see Gate._after_shutdown
    return (StopLink("shutdown"), *lost)


def _fresh(g: Gate, ev: Attached) -> bool:
    return ev.fresh is True


def _attached(g: Gate, ev: Attached) -> tuple[Action, ...]:
    g._attached_at = g._clock
    return (Report("attached"),)


def _attached_not_fresh(g: Gate, ev: Attached) -> tuple[Action, ...]:
    g._attached_at = g._clock
    return (Report("attached", "Switch the laser off and on to arm a job."),)


def _valid(ev: Offer) -> bool:
    has_digest = isinstance(ev.job_digest, str) and ev.job_digest != ""
    return has_digest and ev.origin in ("power_on", "local")


def _power_on_offer_in_window(g: Gate, ev: Offer) -> bool:
    if not _valid(ev) or ev.origin != "power_on" or g._attached_at is None:
        return False
    return g._clock - g._attached_at < g._cfg.arm_window_s


def _arm_window_passed(g: Gate, ev: Tick) -> bool:
    return g._attached_at is None or g._clock - g._attached_at >= g._cfg.arm_window_s


def _local_offer_allowed(g: Gate, ev: Offer) -> bool:
    if not _valid(ev) or ev.origin != "local":
        return False
    if g._state is S.IDLE or g._job_ended_at is None:
        return True
    return g._clock - g._job_ended_at >= g._cfg.local_rearm_s


def _power_on_offer(g: Gate, ev: Offer) -> bool:
    return _valid(ev) and ev.origin == "power_on"


def _load(g: Gate, ev: Offer) -> None:
    g._job = ev.job_digest
    g._activity_at = g._clock  # the arm timeout counts from here
    g._job_ended_at = None


def _arm(g: Gate, ev: Offer) -> tuple[Action, ...]:
    _load(g, ev)
    return (Report("armed"),)


def _arm_local(g: Gate, ev: Offer) -> tuple[Action, ...]:
    _load(g, ev)
    return (Report("armed", "local"),)


def _arm_and_preview(g: Gate, ev: Offer) -> tuple[Action, ...]:
    _load(g, ev)
    g._preview_since = g._clock
    return (Report("armed"), StartPreview(g._job), Report("preview_on"))


def _arm_local_and_preview(g: Gate, ev: Offer) -> tuple[Action, ...]:
    _load(g, ev)
    g._preview_since = g._clock
    return (Report("armed", "local"), StartPreview(g._job), Report("preview_on"))


def _auto_preview_power_on_offer(g: Gate, ev: Offer) -> bool:
    return g._cfg.auto_preview and _power_on_offer_in_window(g, ev)


def _auto_preview_local_offer(g: Gate, ev: Offer) -> bool:
    return g._cfg.auto_preview and _local_offer_allowed(g, ev)


def _manual_preview(g: Gate, ev: object) -> bool:
    return not g._cfg.auto_preview


def _manual_preview_timed_out(g: Gate, ev: Tick) -> bool:
    return not g._cfg.auto_preview and _preview_timed_out(g, ev)


def _why_not_offered(g: Gate, ev: Offer) -> str:
    """Why an offer that no row took was refused."""
    if not _valid(ev):
        return "The offer is not valid."
    if g._state in _WITH_JOB:
        return "Another job is already armed."
    if g._state is S.OFFLINE:
        return "The laser is switched off."
    if g._state is S.FAULT:
        return "The station has a fault."
    if ev.origin == "local":  # SPENT, too soon after the last job
        return "Wait a few seconds before arming the next job."
    return _POWER_CYCLE  # IDLE, after the arm window


def _preview_on(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    g._preview_since = g._clock
    return (StartPreview(g._job), Report("preview_on"))


def _arm_timed_out(g: Gate, ev: Tick) -> bool:
    return g._activity_at is None or g._clock - g._activity_at >= g._cfg.arm_timeout_s


def _preview_timed_out(g: Gate, ev: Tick) -> bool:
    return g._activity_at is None or g._clock - g._activity_at >= g._cfg.preview_timeout_s


def _remember_status(g: Gate, ev: PreviewStatus) -> tuple[Action, ...]:
    g._status_at = g._clock
    g._status_loops = ev.loops if type(ev.loops) is int else 0
    return ()


def _preview_seen(g: Gate) -> bool:
    """The link said it was previewing no longer ago than preview_status_max_age_s."""
    if g._status_at is None:
        return False
    return g._clock - g._status_at <= g._cfg.preview_status_max_age_s


def _why_no_hold(g: Gate) -> str | None:
    """Why a clean press in PREVIEW may not begin the hold. None when it may."""
    cfg, now = g._cfg, g._clock
    if g._attached_at is None or now - g._attached_at < cfg.warmup_s:
        return "The laser is still warming up."
    if g._preview_since is None or now - g._preview_since < cfg.min_preview_s:
        return "The preview has only just started."
    if not _preview_seen(g) or g._status_loops < 1:
        return "The red outline has not been traced yet."
    return None


def _clean(g: Gate, ev: Pedal) -> bool:
    return ev.event.clean is True


def _clean_and_hold_may_begin(g: Gate, ev: Pedal) -> bool:
    return _clean(g, ev) and _why_no_hold(g) is None


def _hold_started(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    g._hold_started_at = float(ev.event.at)  # only for deadline(): when the press began
    return (RequestJournal(g._job), Report("hold_started"))


def _hold_ignored(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    return (Report("hold_ignored", _why_no_hold(g) or ""),)


def _journal_for_this_job(g: Gate, ev: JournalReady) -> bool:
    return ev.job_digest == g._job


def _remember_journal(g: Gate, ev: JournalReady) -> tuple[Action, ...]:
    g._journal_ready = True
    return ()


NOT_CLEAN = "The press was not a clean one."


def _hold_completed(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    """A clean hold has completed: no permit yet, only the request to lift the foot. The
    release window counts from here, on the gate's clock."""
    g._hold_completed_at = g._clock
    return (Report("hold_completed", LIFT_TO_ENGRAVE),)


def _released_in_time(g: Gate) -> bool:
    """The release window has not ended: less than release_window_s since the hold
    completed. Reaching the end counts as ended."""
    done = g._hold_completed_at
    return done is not None and g._clock - done < g._cfg.release_window_s


def _window_passed(g: Gate, ev: Tick) -> bool:
    return not _released_in_time(g)


def _why_no_start(g: Gate, ev: Pedal) -> str | None:
    """Why a release in RELEASING may not start the laser. None when it may. The conditions
    the completed hold once had to meet are judged here, at the release."""
    if not _clean(g, ev):
        return NOT_CLEAN
    if not _released_in_time(g):
        return HELD_TOO_LONG
    if not g._journal_ready:
        return "The job was not recorded in time."
    if not _preview_seen(g):
        return "The preview stopped."
    return None


def _may_start(g: Gate, ev: Pedal) -> bool:
    return _why_no_start(g, ev) is None


def _issue_permit(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    # The one place in the whole program where a Permit is made: the release of a completed
    # hold. Its age counts from the release, the moment the foot came up.
    g._permit = Permit(job_digest=g._job, issued_at=float(ev.event.at), nonce=secrets.token_hex(16))
    g._pedal_came_up = True  # this release: any press from now on stops the laser
    return (StartEngrave(g._permit), Report("permit_issued"))


def _hold_cancelled(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    return (Report("hold_cancelled", _why_no_start(g, ev) or ""),)


def _start_refused(g: Gate, ev: EngraveRefused) -> tuple[Action, ...]:
    return (StopLink("start refused"), Report("start_refused", ev.detail))


def _remember_pedal_came_up(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    g._pedal_came_up = True
    return ()


def _pedal_came_up(g: Gate, ev: Pedal) -> bool:
    return g._pedal_came_up


def _pedal_fault_while_engraving(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    return (
        StopLink("pedal fault"),
        Report("interrupted", "The pedal is stuck down or unstable."),
        Report("fault", _TROUBLE[ev.event.kind]),
    )


def _pedal_fault(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    return (*_stop_if_previewing(g, "pedal fault"), Report("fault", _TROUBLE[ev.event.kind]))


def _ticks_too_far_apart(g: Gate) -> bool:
    """More than max_tick_gap_s since the previous Tick, by the gate's clock, or no Tick."""
    return g._last_tick_at is None or g._clock - g._last_tick_at > g._cfg.max_tick_gap_s


def _released_after_a_silence_of_the_ticks(g: Gate, ev: Pedal) -> bool:
    """Row 22d: the release comes more than max_tick_gap_s after the last Tick, or with no
    Tick at all. The station stalled between the hold and the release, which the next Tick
    would call a stall: ruling 7 refuses the start, inside the gate itself and not by the
    laser loop's order of events (the verifiers' defect D3 of 2026-11-17)."""
    return _ticks_too_far_apart(g)


def _stalled(g: Gate, ev: Tick) -> bool:
    """A Tick that ends the work: too long after the previous one, or one the laser loop
    marked ``stalled`` because the link caught a stall by its own guard (ruling 7)."""
    return ev.stalled is True or _ticks_too_far_apart(g)


def _unreadable_while_emitting(g: Gate, ev: Pedal) -> tuple[Action, ...]:
    """Row 31b (ruling 9): the pedal cannot be read while the laser may run. The stall's own
    sentence when the gate's ticks show the station stalled (the silence was the station's,
    not the pedal's); otherwise the pedal's."""
    if _ticks_too_far_apart(g):
        return (StopLink("stalled"), Report("interrupted", STALLED_WHILE_ENGRAVING))
    return (StopLink("pedal unreadable"), Report("interrupted", PEDAL_UNREADABLE))


def _redeemed(g: Gate, ev: object) -> bool:
    return g._redeemed


def _stalled_while_the_link_may_send(g: Gate, ev: Tick) -> bool:
    """A stall in ENGRAVING, or in STARTING once the link has redeemed the permit: the
    link may be sending chunks, so it must stop."""
    return _stalled(g, ev) and (g._state is S.ENGRAVING or g._redeemed)


def _spend_permit(g: Gate, ev: Tick) -> tuple[Action, ...]:
    """A stall in STARTING before the link redeemed the permit: nothing that can emit has
    been sent. The permit is spent, so the link's redeem fails and it refuses the start."""
    g._permit = None
    return ()


def _started_without_permit(g: Gate, ev: EngraveStarted) -> tuple[Action, ...]:
    return (
        StopLink("started without a permit"),
        Report("fault", NOT_PERMITTED),
        Report("interrupted", NOT_PERMITTED),
    )


def _withdrawn(g: Gate, ev: Withdraw) -> tuple[Action, ...]:
    return (*_stop_if_previewing(g, "withdrawn"), Report("withdrawn", ev.reason))


def _pedal_fault_has_cleared(g: Gate, ev: Tick) -> bool:
    if g._fault_kind != "pedal" or g._pedal_up_since is None:
        return False
    return g._clock - g._pedal_up_since >= g._cfg.pedal_fault_clear_s


def _withdrawn_while_starting(g: Gate, ev: Withdraw) -> tuple[Action, ...]:
    return (StopLink("withdrawn"), Report("withdrawn", ev.reason))


# -------------------------------------------------------------------------- the table


@dataclass(frozen=True)
class _Row:
    states: frozenset[GateState]
    event: type
    kinds: frozenset[PedalEventKind] = frozenset()
    """For Pedal rows: which pedal events. Empty means the row is not about the pedal."""
    when: Callable[[Gate, Any], bool] | None = None
    to: GateState | None = None
    """The new state. None leaves the state unchanged."""
    fault: FaultKind | None = None
    out: tuple[Action, ...] = ()
    """The row's actions, when they are always the same."""
    do: Callable[[Gate, Any], tuple[Action, ...]] | None = None
    """Otherwise: a function that returns them, and remembers what the row says to."""


def _in(*states: GateState) -> frozenset[GateState]:
    return frozenset(states)


def _on(*kinds: PedalEventKind) -> frozenset[PedalEventKind]:
    return frozenset(kinds)


# The first row that matches wins. Rows are in the contract's order and numbered as
# they appear there. "Emitting" means STARTING or ENGRAVING.
_TABLE: tuple[_Row, ...] = (
    # Row 1. any | Detached | -> OFFLINE | "detached"; if emitting also "interrupted".
    # Also row 36: FAULT (link) | Detached | -> OFFLINE. A link fault clears only by
    # the laser being switched off and on, and this is the only row that leaves it.
    _Row(_ANY, Detached, to=S.OFFLINE, do=_detached),
    # Row 2. any but OFFLINE | LinkFault | -> FAULT (link) | StopLink; "fault"; if
    # emitting also "interrupted".
    _Row(_ATTACHED, LinkFault, to=S.FAULT, fault="link", do=_link_fault),
    # Row 3. any | Shutdown | unchanged | StopLink; if emitting also "interrupted".
    _Row(_ANY, Shutdown, do=_shut_down),
    # Row 4. OFFLINE | Attached | fresh | -> IDLE | "attached".
    _Row(_in(S.OFFLINE), Attached, when=_fresh, to=S.IDLE, do=_attached),
    # Row 5. OFFLINE | Attached | not fresh | -> SPENT | "attached", with the cure.
    _Row(_in(S.OFFLINE), Attached, to=S.SPENT, do=_attached_not_fresh),
    # Row 6a. IDLE | Offer(power_on) | auto_preview & within arm_window_s | -> PREVIEW.
    _Row(_in(S.IDLE), Offer, when=_auto_preview_power_on_offer, to=S.PREVIEW, do=_arm_and_preview),
    # Row 6. IDLE | Offer(power_on) | within arm_window_s of Attached | -> ARMED | "armed".
    _Row(_in(S.IDLE), Offer, when=_power_on_offer_in_window, to=S.ARMED, do=_arm),
    # Row 7. IDLE | Tick | arm_window_s has passed | -> SPENT | "arm_window_closed".
    _Row(
        _in(S.IDLE),
        Tick,
        when=_arm_window_passed,
        to=S.SPENT,
        out=(Report("arm_window_closed"),),
    ),
    # Row 8a. IDLE, SPENT | Offer(local) | auto_preview & allowed | -> PREVIEW.
    _Row(
        _in(S.IDLE, S.SPENT),
        Offer,
        when=_auto_preview_local_offer,
        to=S.PREVIEW,
        do=_arm_local_and_preview,
    ),
    # Row 8. IDLE, SPENT | Offer(local) | in SPENT: at least local_rearm_s since the
    # last job ended | -> ARMED | "armed", "local".
    _Row(_in(S.IDLE, S.SPENT), Offer, when=_local_offer_allowed, to=S.ARMED, do=_arm_local),
    # Row 9. SPENT | Offer(power_on) | -> SPENT | "offer_refused", with the cure.
    _Row(
        _in(S.SPENT),
        Offer,
        when=_power_on_offer,
        out=(Report("offer_refused", _POWER_CYCLE),),
    ),
    # Row 10. ARMED | Pedal(TAP) | -> PREVIEW | StartPreview; "preview_on".
    _Row(_in(S.ARMED), Pedal, _on(K.TAP), to=S.PREVIEW, do=_preview_on),
    # Row 11. ARMED | Tick | no pedal event for arm_timeout_s | -> SPENT | "arm_expired".
    _Row(_in(S.ARMED), Tick, when=_arm_timed_out, to=S.SPENT, out=(Report("arm_expired"),)),
    # Row 12. PREVIEW | PreviewStatus | -> PREVIEW | none; remember its time and loops.
    _Row(_in(S.PREVIEW), PreviewStatus, do=_remember_status),
    # Row 13. PREVIEW | Pedal(TAP) | manual preview | -> ARMED | StopLink; "preview_off".
    # With auto_preview enabled, the red outline stays on and taps never toggle it off.
    _Row(
        _in(S.PREVIEW),
        Pedal,
        _on(K.TAP),
        when=_manual_preview,
        to=S.ARMED,
        out=(StopLink("preview off"), Report("preview_off")),
    ),
    # Row 14. PREVIEW | Pedal(DOWN, clean) | at least min_preview_s since the preview
    # started; a PreviewStatus no older than preview_status_max_age_s with loops >= 1;
    # at least warmup_s since Attached | -> HOLDING | RequestJournal; "hold_started".
    _Row(
        _in(S.PREVIEW),
        Pedal,
        _on(K.DOWN),
        when=_clean_and_hold_may_begin,
        to=S.HOLDING,
        do=_hold_started,
    ),
    # Row 15. PREVIEW | Pedal(DOWN, clean) | otherwise | -> PREVIEW | "hold_ignored", why.
    _Row(_in(S.PREVIEW), Pedal, _on(K.DOWN), when=_clean, do=_hold_ignored),
    # Row 16. PREVIEW | Tick | manual preview & preview_timeout_s since last pedal event |
    # -> ARMED | StopLink; "preview_off", "timed out". With auto_preview, preview never times out.
    _Row(
        _in(S.PREVIEW),
        Tick,
        when=_manual_preview_timed_out,
        to=S.ARMED,
        out=(StopLink("preview timed out"), Report("preview_off", "timed out")),
    ),
    # Row 17. HOLDING, and RELEASING since the owner's decision of 2026-11-16 | JournalReady
    # | its digest is the job's | unchanged | none; remember it. The answer is judged at the
    # release, so it may still come after the hold has completed.
    _Row(_IN_A_HOLD, JournalReady, when=_journal_for_this_job, do=_remember_journal),
    # Row 18. HOLDING, RELEASING | JournalFailed | -> PREVIEW | "hold_cancelled".
    _Row(
        _IN_A_HOLD,
        JournalFailed,
        to=S.PREVIEW,
        out=(Report("hold_cancelled", "The job could not be recorded."),),
    ),
    # Row 19. HOLDING, RELEASING | PreviewStatus | unchanged | none; remember it.
    _Row(_IN_A_HOLD, PreviewStatus, do=_remember_status),
    # Row 20. HOLDING | Pedal(UP) | -> PREVIEW | "hold_cancelled", "released early".
    _Row(
        _in(S.HOLDING),
        Pedal,
        _on(K.UP),
        to=S.PREVIEW,
        out=(Report("hold_cancelled", "released early"),),
    ),
    # Row 20b, added for the verifiers' start attack D6 of 2026-11-17. HOLDING |
    # Pedal(HOLD_LOST) | -> PREVIEW | "hold_cancelled", HOLD_BROKEN. A silence or a glitch
    # inside the press means its HOLD can never come; the gate stayed in HOLDING, counting
    # down, until the pedal faulted as stuck. A cancelled hold: the red outline carries on.
    _Row(
        _in(S.HOLDING),
        Pedal,
        _on(K.HOLD_LOST),
        to=S.PREVIEW,
        out=(Report("hold_cancelled", HOLD_BROKEN),),
    ),
    # Row 21, changed for the owner's decision of 2026-11-16 (fire on the release). HOLDING
    # | Pedal(HOLD) | clean | -> RELEASING | "hold_completed", "Lift your foot to engrave.".
    # No permit: the completed hold only makes the release count.
    _Row(_in(S.HOLDING), Pedal, _on(K.HOLD), when=_clean, to=S.RELEASING, do=_hold_completed),
    # Row 22. HOLDING | Pedal(HOLD) | otherwise | -> PREVIEW | "hold_cancelled", why.
    _Row(
        _in(S.HOLDING),
        Pedal,
        _on(K.HOLD),
        to=S.PREVIEW,
        out=(Report("hold_cancelled", NOT_CLEAN),),
    ),
    # Row 22d, added for the verifiers' defect D3 of 2026-11-17, before row 22a so that a
    # stall wins. RELEASING | Pedal(UP) | more than max_tick_gap_s since the previous Tick, or
    # no Tick | -> ARMED | StopLink("stalled"); "preview_off", STALLED_DURING_HOLD. Ruling 7
    # held only because the laser loop gives the gate its Tick, and the link its own guard,
    # before such a release could come; now the gate holds it itself.
    _Row(
        _in(S.RELEASING),
        Pedal,
        _on(K.UP),
        when=_released_after_a_silence_of_the_ticks,
        to=S.ARMED,
        out=(StopLink("stalled"), Report("preview_off", STALLED_DURING_HOLD)),
    ),
    # Row 22a, added for the owner's decision. RELEASING | Pedal(UP) | clean; less than
    # release_window_s since the hold completed; the journal is ready; a PreviewStatus no
    # older than preview_status_max_age_s | -> STARTING | StartEngrave(permit);
    # "permit_issued". The only row that can lead to the laser firing.
    _Row(_in(S.RELEASING), Pedal, _on(K.UP), when=_may_start, to=S.STARTING, do=_issue_permit),
    # Row 22b. RELEASING | Pedal(UP) | otherwise | -> PREVIEW | "hold_cancelled", why (held
    # too long, when the window had ended).
    _Row(_in(S.RELEASING), Pedal, _on(K.UP), to=S.PREVIEW, do=_hold_cancelled),
    # Row 23. STARTING | EngraveStarted | the link redeemed the permit | -> ENGRAVING |
    # "engrave_started". The condition was added after review (the designer's ruling 2).
    _Row(
        _in(S.STARTING),
        EngraveStarted,
        when=_redeemed,
        to=S.ENGRAVING,
        out=(Report("engrave_started"),),
    ),
    # Row 23b, added after review (ruling 2). STARTING | EngraveStarted | otherwise | ->
    # FAULT (link) | StopLink; "fault"; "interrupted". A start the gate never permitted.
    _Row(
        _in(S.STARTING),
        EngraveStarted,
        to=S.FAULT,
        fault="link",
        do=_started_without_permit,
    ),
    # Row 24. STARTING | EngraveRefused | -> ARMED | StopLink; "start_refused", detail.
    _Row(_in(S.STARTING), EngraveRefused, to=S.ARMED, do=_start_refused),
    # Row 25. STARTING | Pedal(UP) | -> STARTING | none; remember that the pedal came up.
    _Row(_in(S.STARTING), Pedal, _on(K.UP), do=_remember_pedal_came_up),
    # Row 26. ENGRAVING | Pedal(UP) | -> ENGRAVING | none; remember that it came up.
    _Row(_in(S.ENGRAVING), Pedal, _on(K.UP), do=_remember_pedal_came_up),
    # Row 27. ENGRAVING | Pedal(DOWN), clean or not | the pedal came up since the hold |
    # -> SPENT | StopLink("pedal"); "interrupted". Also STARTING since review (row 25b,
    # the designer's ruling 2: a stop press must never be lost). Since the owner's decision
    # of 2026-11-16 the release that issued the permit is that coming up (row 22a), so every
    # press in STARTING or ENGRAVING stops. Bounce at the release cannot be read as one: the
    # monitor reports the UP only once the contact has stayed open for debounce_s.
    _Row(
        _EMITTING,
        Pedal,
        _on(K.DOWN),
        when=_pedal_came_up,
        to=S.SPENT,
        out=(StopLink("pedal"), Report("interrupted", STOPPED_WITH_PEDAL)),
    ),
    # Row 28. ENGRAVING | Pedal(STUCK), Pedal(UNSTABLE) | -> FAULT (pedal) | StopLink;
    # "interrupted"; "fault". Also STARTING since review (row 28b, ruling 2).
    _Row(
        _EMITTING,
        Pedal,
        _on(K.STUCK, K.UNSTABLE),
        to=S.FAULT,
        fault="pedal",
        do=_pedal_fault_while_engraving,
    ),
    # Row 31b, added for the owner's ruling 9 of 2026-11-16, built on the designer's
    # recommendation (the owner said to go ahead with what is needed; not confirmed in so
    # many words). STARTING, ENGRAVING | Pedal(LOST), Pedal(SLOW) | -> SPENT | StopLink;
    # "interrupted", "The pedal could not be read while engraving." A job that cannot be
    # stopped by the pedal must not keep running. It was "LOST changes nothing by itself":
    # with every reading slowed past max_sample_gap_s a stop press was never seen and the job
    # ran to its end. When the gate's own ticks show the station stalled, the sentence is
    # row 33b's.
    _Row(_EMITTING, Pedal, _on(K.LOST, K.SLOW), to=S.SPENT, do=_unreadable_while_emitting),
    # Row 29. ENGRAVING | EngraveFinished | -> SPENT | "done".
    _Row(_in(S.ENGRAVING), EngraveFinished, to=S.SPENT, out=(Report("done"),)),
    # Row 30. ARMED | Pedal(LOST) | -> ARMED | none.
    _Row(_in(S.ARMED), Pedal, _on(K.LOST)),
    # Row 31. PREVIEW, HOLDING, RELEASING | Pedal(LOST) | -> ARMED | StopLink; "preview_off".
    _Row(
        _PREVIEWING,
        Pedal,
        _on(K.LOST),
        to=S.ARMED,
        out=(StopLink("pedal lost"), Report("preview_off", "The pedal reading was lost.")),
    ),
    # Row 31c, added for the verifiers' defect D2 of 2026-11-17. HOLDING, RELEASING |
    # Pedal(SLOW) | -> ARMED | StopLink; "preview_off", PEDAL_SLOW_IN_HOLD. SLOW was dropped
    # here and said once a stretch, so a slow stretch that began after the hold ran through
    # the release and the whole engraving. A hold whose pedal cannot be read reliably ends as
    # one whose reading was lost (row 31).
    _Row(
        _IN_A_HOLD,
        Pedal,
        _on(K.SLOW),
        to=S.ARMED,
        out=(StopLink("pedal read slowly"), Report("preview_off", PEDAL_SLOW_IN_HOLD)),
    ),
    # Row 32. ARMED, PREVIEW, HOLDING, RELEASING | Pedal(STUCK), Pedal(UNSTABLE) | -> FAULT
    # (pedal) | StopLink if it was PREVIEW, HOLDING or RELEASING; "fault".
    _Row(
        _PEDAL_LIVE,
        Pedal,
        _on(K.STUCK, K.UNSTABLE),
        to=S.FAULT,
        fault="pedal",
        do=_pedal_fault,
    ),
    # Row 33. PREVIEW | Tick | more than max_tick_gap_s since the previous Tick | -> ARMED |
    # StopLink; "preview_off". In this row and the three stall rows below, a Tick marked
    # stalled (the link caught a stall by its own guard) counts as such a Tick too (added for
    # the owner's ruling 7 of 2026-11-16).
    _Row(
        _in(S.PREVIEW),
        Tick,
        when=_stalled,
        to=S.ARMED,
        out=(StopLink("stalled"), Report("preview_off", STALLED)),
    ),
    # Row 33 for HOLDING and RELEASING, with its own sentence since the owner's ruling 7 of
    # 2026-11-16: a stall from the press that began the hold on refuses the start, and the
    # operator is told to tap and hold again.
    _Row(
        _IN_A_HOLD,
        Tick,
        when=_stalled,
        to=S.ARMED,
        out=(StopLink("stalled"), Report("preview_off", STALLED_DURING_HOLD)),
    ),
    # Row 22c, added for the owner's decision, after row 33 so that a stall wins. RELEASING
    # | Tick | release_window_s has passed since the hold completed | -> PREVIEW |
    # "hold_cancelled", held too long. The red outline carries on; the foot is still down,
    # so the next hold needs a lift and a clean press.
    _Row(
        _in(S.RELEASING),
        Tick,
        when=_window_passed,
        to=S.PREVIEW,
        out=(Report("hold_cancelled", HELD_TOO_LONG),),
    ),
    # Row 33b, added after review (interlock D1, the designer's ruling 1). ENGRAVING, and
    # STARTING once the link has redeemed the permit | Tick | more than max_tick_gap_s since
    # the previous Tick | -> SPENT | StopLink("stalled"); "interrupted". The laser loop gives
    # the gate its Tick before it pumps the link, so the stop comes before another chunk can
    # be started. Nothing resumes by itself.
    _Row(
        _EMITTING,
        Tick,
        when=_stalled_while_the_link_may_send,
        to=S.SPENT,
        out=(StopLink("stalled"), Report("interrupted", STALLED_WHILE_ENGRAVING)),
    ),
    # Row 33c, added after review. STARTING, the permit not redeemed | Tick | more than
    # max_tick_gap_s since the previous Tick | -> STARTING | none; the permit is spent. The
    # ruling names only the redeemed case. Here nothing that can emit has been sent, so the
    # link's redeem now fails, it refuses the start, and row 24 returns the gate to ARMED.
    _Row(_in(S.STARTING), Tick, when=_stalled, do=_spend_permit),
    # Row 34. ARMED, PREVIEW, HOLDING, RELEASING | Withdraw | -> SPENT | StopLink if it was
    # PREVIEW, HOLDING or RELEASING; "withdrawn", reason.
    _Row(_PEDAL_LIVE, Withdraw, to=S.SPENT, do=_withdrawn),
    # Row 35. FAULT (pedal) | Tick | the pedal has been UP for pedal_fault_clear_s |
    # -> SPENT | "fault_cleared".
    _Row(
        _in(S.FAULT),
        Tick,
        when=_pedal_fault_has_cleared,
        to=S.SPENT,
        out=(Report("fault_cleared"),),
    ),
    # Row 36 is row 1.
    #
    # Two rows the contract does not list. Both are the safer reading of a gap in it.
    #
    # Extra row A. IDLE, SPENT | Pedal(STUCK), Pedal(UNSTABLE) | -> FAULT (pedal) |
    # "fault". The monitor says STUCK once per press. Without this row a pedal that
    # reads held down before a job is armed (a wrong polarity looks like this) is
    # ignored, and the job is armed afterwards as if nothing were wrong.
    _Row(
        _in(S.IDLE, S.SPENT),
        Pedal,
        _on(K.STUCK, K.UNSTABLE),
        to=S.FAULT,
        fault="pedal",
        do=_pedal_fault,
    ),
    # Extra row B. STARTING | Withdraw | -> SPENT | StopLink; "withdrawn", reason.
    # Whether or not the permit has been redeemed: a withdrawal that was ignored here
    # would be forgotten, and if the link then refused the start, row 24 would arm the
    # withdrawn job again (review finding D1). Stopping is always the safe direction.
    # (In ENGRAVING a withdrawal is still ignored, as the table says.)
    _Row(_in(S.STARTING), Withdraw, to=S.SPENT, do=_withdrawn_while_starting),
)


# --------------------------------------------------------------------------- the gate


class Gate:
    """The state machine. One per station, owned by the laser thread."""

    def __init__(self, cfg: GateConfig, *, hold_s: float = 2.0, stuck_s: float = 10.0) -> None:
        """``hold_s`` and ``stuck_s`` are PedalConfig's. ``hold_s`` is used by ``deadline()``,
        to say when a hold in progress will complete; the gate itself waits for Pedal(HOLD).
        Both are used to check ``release_window_s`` (``check_release_window``): the window
        must end before a foot kept down could read as a stuck pedal."""
        if not isinstance(cfg, GateConfig):
            raise ConfigError("The gate needs its own checked settings.")
        for value in (hold_s, stuck_s):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ConfigError("The hold and stuck times given to the gate must be positive.")
        check_release_window(cfg, hold_s=hold_s, stuck_s=stuck_s)
        self._cfg = cfg
        self._hold_s = float(hold_s)
        self._clock = -math.inf  # the latest event time seen
        self._state = GateState.OFFLINE
        self._fault_kind: FaultKind | None = None
        self._closed = False  # True after Shutdown
        self._job: str | None = None  # the armed job's digest
        self._permit: Permit | None = None  # the one outstanding permit
        self._redeemed = False  # the link redeemed this STARTING's permit (ruling 2)
        # Times are None when they do not apply.
        self._attached_at: float | None = None  # when the controller appeared
        self._job_ended_at: float | None = None  # when the last job ended
        self._last_tick_at: float | None = None  # the previous Tick
        self._pedal_up_since: float | None = None  # the pedal has been up and quiet since
        self._activity_at: float | None = None  # armed, or the last pedal activity since
        self._preview_since: float | None = None  # when this preview was switched on
        self._status_at: float | None = None  # the latest PreviewStatus
        self._status_loops = 0  # ... and the whole outlines it had traced
        self._hold_started_at: float | None = None  # when the press being held began
        self._hold_completed_at: float | None = None  # RELEASING: when the hold completed
        self._journal_ready = False  # the journal has answered for this hold
        self._pedal_came_up = False  # the pedal came up: the release that fired, or later

    @property
    def state(self) -> GateState:
        return self._state

    @property
    def job_digest(self) -> str | None:
        """The job that is armed or under way. None in every other state."""
        return self._job

    @property
    def fault_kind(self) -> FaultKind | None:
        return self._fault_kind

    def handle(self, event: Event) -> tuple[Action, ...]:
        """Take one event. Returns the actions to carry out, in order."""
        if self._closed:
            return self._after_shutdown(event)
        if isinstance(event, Pedal) and not isinstance(event.event, PedalEvent):
            return ()
        self._see_time(event)

        actions: tuple[Action, ...] = ()
        row = self._row_for(event)
        if row is not None:
            actions = row.out if row.do is None else row.do(self, event)
            if row.to is not None:
                self._enter(row.to, row.fault)
        elif isinstance(event, Offer):
            # No row took the offer: it is ignored, and the supervisor is told.
            actions = (Report("offer_refused", _why_not_offered(self, event)),)

        self._remember(event)
        return actions

    def redeem(self, permit: Permit, job_digest: str, now: float) -> bool:
        """The link's last check before it sends. True at most once per permit."""
        outstanding = self._permit
        if self._closed or outstanding is None or not isinstance(permit, Permit):
            return False
        if permit.nonce != outstanding.nonce:
            return False
        # It names the outstanding permit. Whatever the answer, that permit is now spent.
        self._permit = None
        if type(now) not in (int, float):
            return False
        # The state is checked here although the permit is also dropped on leaving
        # STARTING: the one check that guards the laser is made twice on purpose.
        good = (
            permit == outstanding
            and job_digest == outstanding.job_digest
            and job_digest == self._job
            and self._state is GateState.STARTING
            and 0.0 <= now - outstanding.issued_at <= self._cfg.permit_ttl_s
        )
        if good:
            self._redeemed = True  # only now may EngraveStarted be believed (ruling 2)
        return good

    def deadline(self) -> float | None:
        """When the current state times out or completes, for the display."""
        cfg = self._cfg
        if self._state is GateState.IDLE and self._attached_at is not None:
            return self._attached_at + cfg.arm_window_s
        if self._state is GateState.ARMED and self._activity_at is not None:
            return self._activity_at + cfg.arm_timeout_s
        if self._state is GateState.PREVIEW and self._activity_at is not None:
            if cfg.auto_preview:
                return None
            return self._activity_at + cfg.preview_timeout_s
        if self._state is GateState.HOLDING and self._hold_started_at is not None:
            return self._hold_started_at + self._hold_s
        if self._state is GateState.RELEASING and self._hold_completed_at is not None:
            return self._hold_completed_at + cfg.release_window_s  # the end of the window
        return None

    def _after_shutdown(self, event: Event) -> tuple[Action, ...]:
        """After Shutdown the gate gives nothing more: no permit, no preview, no state
        change. Two events still mean something. Another Shutdown stops the link again.
        Detached still takes the gate OFFLINE, as row 1 says for every state, so a gate
        that was shut down is never stuck in a state whose laser has gone (review finding
        D2); the interruption, if there was one, was reported with the Shutdown."""
        if isinstance(event, Shutdown):
            return (StopLink("shutdown"),)
        if isinstance(event, Detached):
            self._see_time(event)
            self._enter(GateState.OFFLINE, None)
            return (Report("detached"),)
        return ()

    def _see_time(self, event: Event) -> None:
        """Move the clock forward to the event's time. The clock never goes back."""
        if isinstance(event, _EVENT_TYPES):
            at = event.event.at if isinstance(event, Pedal) else event.at
            if type(at) not in (int, float) or not math.isfinite(at):
                raise ValueError("gate event time must be a finite number")
            self._clock = max(self._clock, float(at))

    def _row_for(self, event: Event) -> _Row | None:
        kind = event.event.kind if isinstance(event, Pedal) else None
        for row in _TABLE:
            if type(event) is not row.event or self._state not in row.states:
                continue
            if row.kinds and kind not in row.kinds:
                continue
            if row.when is None or row.when(self, event):
                return row
        return None

    def _enter(self, state: GateState, fault: FaultKind | None) -> None:
        """Change state, and drop everything the new state must not inherit. Memory
        that belongs to a state is empty in every other state, so nothing stale can
        ever satisfy a later condition."""
        had_job = self._state in _WITH_JOB
        self._state = state
        self._fault_kind = fault if state is GateState.FAULT else None
        if state is not GateState.STARTING:
            self._permit = None  # a permit is good only while STARTING
            self._redeemed = False
        if state not in _EMITTING:
            self._pedal_came_up = False
        if state is not GateState.HOLDING:
            self._hold_started_at = None
        if state not in _IN_A_HOLD:
            self._journal_ready = False  # every hold needs its own answer
        if state is not GateState.RELEASING:
            self._hold_completed_at = None
        if state not in _PREVIEWING:
            self._preview_since = None
            self._status_at = None
            self._status_loops = 0
        if state not in _WITH_JOB:
            if had_job:
                self._job_ended_at = self._clock
            self._job = None
            self._activity_at = None
        if state is GateState.OFFLINE:
            self._attached_at = None
            self._pedal_up_since = None

    def _remember(self, event: Event) -> None:
        """What an event leaves behind in every state: the tick rhythm, and the pedal."""
        now = self._clock
        if isinstance(event, Tick):
            self._last_tick_at = now
        if not isinstance(event, Pedal):
            return
        kind = event.event.kind
        # "No pedal event for arm_timeout_s": every DOWN, UP, TAP and HOLD while a job is
        # armed or under way counts, including the release that issued a permit (the HOLD
        # until the owner's decision of 2026-11-16) and an UP in STARTING, which matter if the
        # link refuses the start (row 24; review finding D3). LOST, SLOW, STUCK and UNSTABLE
        # never count.
        if kind in _FOOT and self._job is not None:
            self._activity_at = now
        if kind is K.UP:
            self._pedal_up_since = now
        elif kind in (K.DOWN, K.LOST, K.STUCK):
            self._pedal_up_since = None
        elif kind is K.UNSTABLE and self._pedal_up_since is not None:
            self._pedal_up_since = now  # up, but not quiet: start counting again
