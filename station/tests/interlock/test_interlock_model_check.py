"""Independent model check of the pedal gate, ``laserstation.interlock.machine``.

Written from ``docs/superpowers/specs/contracts/interlock.md`` alone, by someone who did not
write the gate, and only then run against the code. It does not reuse the builder's search.

How it works
------------
* Time is a grid of half seconds (``Q``). A transition is either a wait of one grid step or
  one call into the real gate at the current time: ``handle`` with one of 34 events, or
  ``redeem`` with one of six permits, right or wrong. Calls with no wait between them share
  a timestamp.
* The gate runs on ``SCALED``, whose deadlines are 1, 2 or 3 seconds, that is 2, 4 or 6 grid
  steps. A clock that moves in single steps lands one step before, exactly on and one step
  after every deadline, alone and in every combination.
* The two job digests are interchangeable, so a configuration with job B armed is stored as
  the same configuration with the names swapped (``swap_digests``); printed examples are
  translated back.
* A configuration is the real gate plus two pieces of bookkeeping kept here: ``Ref``, the
  contract's transition table run alongside the gate (what it should do), and ``Watch``, the
  history the safety properties need (how far along the path to a permit we are, the
  permits issued, whether the laser has emitted since power-on).
* Two configurations are the same when the gate's public state, every value the gate keeps,
  ``Ref`` and ``Watch`` agree. Each stored time counts as its age in grid steps, capped one
  step past the longest deadline it is ever compared with (``field_caps``, read off the code;
  any other float the gate keeps is capped past the longest deadline of all, which is always
  safe). The breadth-first search stops when no new configuration appears. Breadth-first
  order makes the first example of each finding a shortest one.
* Where the table is silent or ambiguous, ``Ref`` lists every reading and the search records
  which one the code took (``choices``). A step that matches no reading is a conformance
  mismatch; from there on that branch is checked for the safety properties only.
* ``Shutdown`` ends a branch. The gate after it is probed once with every event that could
  matter; a probe that changes anything in the gate is reported, since then the search would
  have to go on past Shutdown.

The properties are numbered as in the review task. P11 (nothing moves toward emission after
``Shutdown``) and P12 (``fault_kind`` is None outside FAULT; ``deadline()`` is a number or
None) are additions.

Extended for the owner's decision of 2026-11-16: the laser fires on the release after a
completed two-second hold, not on the hold. The completed hold enters RELEASING with no
permit; the clean release of that press within ``release_window_s`` is what issues it,
judged then on the journal and the outline; a pedal still down when the window ends, or a
later release, fires nothing. ``Ref`` follows the owner's words for RELEASING, P1 now asks
for the release, P14 says a release after the window yields nothing, and a fourth restricted
search (P15) leaves out every UP once a HOLD has been sent: a pedal that never comes up after
the hold never fires.
"""

from __future__ import annotations

import copy
import dataclasses
import math
import random
import re
from collections import deque
from collections.abc import Callable
from enum import Enum
from functools import partial
from typing import NamedTuple

import pytest

from laserstation.interlock.machine import (
    Attached,
    Detached,
    EngraveFinished,
    EngraveRefused,
    EngraveStarted,
    Gate,
    GateConfig,
    GateState,
    JournalFailed,
    JournalReady,
    LinkFault,
    Offer,
    Pedal,
    PreviewStatus,
    Report,
    RequestJournal,
    Shutdown,
    StartEngrave,
    StartPreview,
    StopLink,
    Tick,
    Withdraw,
)
from laserstation.interlock.pedal import (
    TAP_QUIET_S,
    PedalConfig,
    PedalEvent,
    PedalEventKind,
    PedalMonitor,
    level_of,
)
from laserstation.model import Permit

K = PedalEventKind
OFFLINE, IDLE, ARMED = GateState.OFFLINE, GateState.IDLE, GateState.ARMED
PREVIEW, HOLDING, STARTING = GateState.PREVIEW, GateState.HOLDING, GateState.STARTING
ENGRAVING, SPENT, FAULT = GateState.ENGRAVING, GateState.SPENT, GateState.FAULT
RELEASING = GateState.RELEASING  # added for the owner's decision of 2026-11-16
EMITTING = frozenset({STARTING, ENGRAVING})
SHOWING = frozenset({PREVIEW, HOLDING, RELEASING})
"""The red outline runs: the preview, the hold under way, the completed hold."""
IN_HOLD = frozenset({HOLDING, RELEASING})
LIVE4 = frozenset({PREVIEW, HOLDING, RELEASING, STARTING, ENGRAVING})
LIVE5 = LIVE4 | {ARMED}
RANK = {ARMED: 1, PREVIEW: 2, HOLDING: 3, RELEASING: 4, STARTING: 5, ENGRAVING: 6}
GESTURES = frozenset({K.DOWN, K.UP, K.TAP, K.HOLD})
HEX32 = re.compile(r"[0-9a-f]{32}")

JOB_A = "a" * 64
JOB_B = "b" * 64

Q = 0.5
"""One grid step, in seconds. Multiples of it are exact in binary floating point."""
T0 = 1000.0


def at(step: int) -> float:
    return T0 + step * Q


def other(digest: str | None) -> str:
    return JOB_B if digest == JOB_A else JOB_A


@dataclasses.dataclass(frozen=True)
class Steps:
    """A gate configuration counted in grid steps."""

    arm_window: int
    arm_timeout: int
    warmup: int
    min_preview: int
    preview_timeout: int
    status_age: int
    permit_ttl: int
    local_rearm: int
    tick_gap: int
    fault_clear: int
    release_window: int  # added for the owner's decision of 2026-11-16

    def config(self) -> GateConfig:
        return GateConfig(
            arm_window_s=self.arm_window * Q,
            arm_timeout_s=self.arm_timeout * Q,
            warmup_s=self.warmup * Q,
            min_preview_s=self.min_preview * Q,
            preview_timeout_s=self.preview_timeout * Q,
            preview_status_max_age_s=self.status_age * Q,
            permit_ttl_s=self.permit_ttl * Q,
            local_rearm_s=self.local_rearm * Q,
            max_tick_gap_s=self.tick_gap * Q,
            pedal_fault_clear_s=self.fault_clear * Q,
            release_window_s=self.release_window * Q,
        )

    @property
    def longest(self) -> int:
        return max(dataclasses.astuple(self))


SCALED = Steps(
    arm_window=2,  # 1 s; production 30 s. Shorter than the warm-up, as in production.
    arm_timeout=6,  # 3 s; production 600 s. The longest deadline, as in production.
    warmup=4,  # 2 s; production 60 s.
    min_preview=2,  # 1 s, the floor; production 2 s.
    preview_timeout=4,  # 2 s; production 60 s.
    status_age=2,  # 1 s; production 0.3 s.
    permit_ttl=2,  # 1 s, as in production.
    local_rearm=2,  # 1 s; production 5 s.
    tick_gap=2,  # 1 s; production 0.5 s.
    fault_clear=2,  # 1 s; production 5 s.
    release_window=2,  # 1 s; production 3 s. Added for the owner's decision of 2026-11-16.
)


def _age(then: int | None, now: int, cap: int) -> int | None:
    return None if then is None else min(now - then, cap)


# ------------------------------------------------------------------------- the alphabet


@dataclasses.dataclass(frozen=True)
class Move:
    label: str
    make: Callable[[float], object] | None = None
    """Builds the event from its timestamp."""
    redeem: str | None = None
    """Or: which permit to hand to ``redeem``."""
    pedal: PedalEventKind | None = None


def _pedal(kind: PedalEventKind, clean: bool, t: float) -> Pedal:
    return Pedal(event=PedalEvent(kind=kind, at=t, clean=clean))


def _offer(digest: str, origin: str, t: float) -> Offer:
    return Offer(at=t, job_digest=digest, origin=origin)


def _status(loops: int, t: float) -> PreviewStatus:
    return PreviewStatus(at=t, loops=loops)


def _journal(digest: str, t: float) -> JournalReady:
    return JournalReady(at=t, job_digest=digest)


def _attached(fresh: bool, t: float) -> Attached:
    return Attached(at=t, fresh=fresh)


REDEEMS = (
    "issued permit, right digest",
    "issued permit, other digest",
    "forged nonce",
    "issued permit with issued_at moved to now",
    "issued permit with the other digest written in",
    "the permit issued before it",
)


def all_moves() -> tuple[Move, ...]:
    moves = [
        Move("Attached(fresh)", partial(_attached, True)),
        Move("Attached(not fresh)", partial(_attached, False)),
        Move("Detached", lambda t: Detached(at=t)),
        Move("LinkFault", lambda t: LinkFault(at=t, detail="usb error")),
        Move("Tick", lambda t: Tick(at=t)),
        # Added for the owner's ruling 7 of 2026-11-16: the laser loop's Tick after the link
        # caught a stall by its own guard.
        Move("Tick(stalled)", lambda t: Tick(at=t, stalled=True)),
        Move("Withdraw", lambda t: Withdraw(at=t, reason="withdrawn")),
        Move("JournalFailed", lambda t: JournalFailed(at=t)),
        Move("EngraveStarted", lambda t: EngraveStarted(at=t)),
        Move("EngraveRefused", lambda t: EngraveRefused(at=t, detail="refused")),
        Move("EngraveFinished", lambda t: EngraveFinished(at=t)),
        Move("Shutdown", lambda t: Shutdown(at=t)),
    ]
    for kind in PedalEventKind:
        for clean in (False, True):
            label = f"Pedal({kind.name}{', clean' if clean else ''})"
            moves.append(Move(label, partial(_pedal, kind, clean), pedal=kind))
    for name, digest in (("A", JOB_A), ("B", JOB_B)):
        for origin in ("power_on", "local"):
            moves.append(Move(f"Offer({name}, {origin})", partial(_offer, digest, origin)))
        moves.append(Move(f"JournalReady({name})", partial(_journal, digest)))
    moves.extend(Move(f"PreviewStatus(loops={n})", partial(_status, n)) for n in (0, 1, 5))
    moves.extend(Move(f"redeem({r})", redeem=r) for r in REDEEMS)
    return tuple(moves)


ALL_MOVES = all_moves()

PROBE_LABELS = frozenset(
    {
        "Detached",
        "Attached(fresh)",
        "Tick",
        "Pedal(TAP, clean)",
        "Pedal(DOWN, clean)",
        "Pedal(HOLD, clean)",
        "Pedal(UP)",
        "Pedal(UP, clean)",  # the release that fires (the owner's decision of 2026-11-16)
        "Offer(A, local)",
        "Offer(A, power_on)",
        "JournalReady(A)",
        "PreviewStatus(loops=1)",
        "EngraveStarted",
        "EngraveFinished",
        "Shutdown",
        "redeem(issued permit, right digest)",
    }
)
"""What is tried once on the gate after a Shutdown."""


def redeem_args(variant: str, w: Watch, digest: str | None, t: int) -> tuple[Permit, str] | None:
    """The permit and digest a caller would pass for ``variant``, or None if it has none."""
    issued, older = w.permit, w.older
    if variant == "forged nonce":
        job = digest or JOB_A
        return Permit(job_digest=job, issued_at=at(t), nonce="0" * 32), job
    if variant == "the permit issued before it":
        return None if older is None else (older, older.job_digest)
    if issued is None:
        return None
    if variant == "issued permit, right digest":
        return issued, issued.job_digest
    if variant == "issued permit, other digest":
        return issued, other(issued.job_digest)
    if variant == "issued permit with issued_at moved to now":
        return dataclasses.replace(issued, issued_at=at(t)), issued.job_digest
    if variant == "issued permit with the other digest written in":
        swapped = other(issued.job_digest)
        return dataclasses.replace(issued, job_digest=swapped), swapped
    raise AssertionError(variant)


# ------------------------------------------------------- the contract's table, as a reference

STOP = ("StopLink",)


def rep(kind: str) -> tuple[str, str]:
    return ("Report", kind)


def signature(actions: tuple[object, ...]) -> tuple[tuple[str, ...], ...]:
    out: list[tuple[str, ...]] = []
    for a in actions:
        if isinstance(a, StartPreview):
            out.append(("StartPreview", a.job_digest))
        elif isinstance(a, StopLink):
            out.append(STOP)
        elif isinstance(a, RequestJournal):
            out.append(("RequestJournal", a.job_digest))
        elif isinstance(a, StartEngrave):
            out.append(("StartEngrave", a.permit.job_digest))
        elif isinstance(a, Report):
            out.append(rep(a.kind))
        else:
            out.append(("unknown action", repr(a)))
    return tuple(out)


def sig_text(sig: tuple[tuple[str, ...], ...]) -> str:
    parts = []
    for item in sig:
        if item[0] == "Report":
            parts.append(f"Report({item[1]})")
        elif len(item) == 2:
            parts.append(f"{item[0]}({'A' if item[1] == JOB_A else 'B'})")
        else:
            parts.append(item[0])
    return "[" + ", ".join(parts) + "]"


class Ref:
    """The contract's transition table, run alongside the gate. Times are grid steps.

    Where the contract can be read more than one way, Ref keeps what the readings need:
    for the arm and preview timeouts the earliest and the latest plausible baseline (the
    last DOWN/UP/TAP/HOLD; or the last pedal event of any kind or the entry into the state,
    whichever is later), two "job ended" times (only an end after a permit was issued; or
    any end of an armed job and any entry to SPENT) and two "pedal up since" times (the last
    UP, before the fault or in it; or only an UP seen in FAULT itself)."""

    __slots__ = (
        "came_up",
        "digest",
        "fault",
        "journal",
        "permit_nonce",
        "permit_ok",
        "permit_t",
        "permit_used",
        "st_loops",
        "st_t",
        "state",
        "t_act_max",
        "t_act_min",
        "t_attach",
        "t_end_any",
        "t_end_emit",
        "t_hold",
        "t_preview",
        "t_tick",
        "up_lenient",
        "up_strict",
    )

    def __init__(self) -> None:
        for name in self.__slots__:
            setattr(self, name, None)
        self.state = OFFLINE
        self.journal = self.came_up = self.permit_used = self.permit_ok = False

    def copy(self) -> Ref:
        new = object.__new__(Ref)
        for name in self.__slots__:
            setattr(new, name, getattr(self, name))
        return new

    def key(self, t: int, s: Steps) -> tuple[object, ...]:
        """What decides this reference's future. Each age is capped where every comparison
        made with it is settled: at D for "at least D", at D + 1 for "more than D" and "no
        more than D". Left out: the attach time in FAULT(link) (Detached is the only way
        out, and it forgets it); the 'any end' time outside SPENT (every way into SPENT
        writes it anew); the age of 'pedal up since' outside FAULT (STUCK clears it and
        UNSTABLE restarts it on the way in)."""
        st = self.state
        act_cap = max(s.arm_timeout, s.preview_timeout) + 1
        link_fault = st is FAULT and self.fault == "link"
        return (
            st,
            self.fault,
            self.digest if st in LIVE5 else None,
            None
            if st is OFFLINE or link_fault
            else _age(self.t_attach, t, max(s.arm_window + 1, s.warmup)),
            _age(self.t_tick, t, s.tick_gap + 1),
            _age(self.t_end_emit, t, s.local_rearm),
            _age(self.t_end_any, t, s.local_rearm) if st is SPENT else None,
            _age(self.up_lenient, t, s.fault_clear) if st is FAULT else self.up_lenient is not None,
            _age(self.up_strict, t, s.fault_clear + 1) if st is FAULT else None,
            (_age(self.t_act_min, t, act_cap), _age(self.t_act_max, t, act_cap))
            if st in (ARMED, PREVIEW, HOLDING, RELEASING, STARTING)
            else None,
            (
                _age(self.t_preview, t, s.min_preview),
                _age(self.st_t, t, s.status_age + 1),
                None if self.st_loops is None else min(self.st_loops, 1),
            )
            if st in SHOWING
            else None,
            self.journal if st in IN_HOLD else None,
            _age(self.t_hold, t, s.release_window + 1) if st is RELEASING else None,
            self.came_up if st in EMITTING else None,
            (
                self.permit_nonce is not None,
                _age(self.permit_t, t, s.permit_ttl + 1),
                self.permit_used,
                self.permit_ok,
            )
            if st is STARTING
            else None,
        )

    def text(self) -> str:
        fault = f"({self.fault})" if self.fault else ""
        return f"{self.state.name}{fault}"


class Opt(NamedTuple):
    ref: Ref
    sig: tuple[tuple[str, ...], ...]
    question: str = ""
    """Empty when the table is clear; otherwise the question the table leaves open."""
    choice: str = ""


def _enter(r: Ref, state: GateState, t: int, fault: str | None = None) -> Ref:
    """A copy of ``r`` moved to ``state``, with the memory that belongs to other states
    dropped, and the end of a job noted."""
    old = r.state
    r = r.copy()
    if state is not old and state in (ARMED, PREVIEW):
        r.t_act_max = t
    if (old in LIVE5 and state not in LIVE5) or (state is SPENT and old is not SPENT):
        r.t_end_any = t
    if old in EMITTING and state not in EMITTING and state is not ARMED:
        r.t_end_emit = t
    r.state, r.fault = state, fault
    if state not in SHOWING:
        r.t_preview = r.st_t = r.st_loops = None
    if state not in IN_HOLD:
        r.journal = False
    if state is not RELEASING:
        r.t_hold = None
    if state not in EMITTING:
        r.came_up = False
    if state is not STARTING:
        r.permit_nonce = r.permit_t = None
        r.permit_used = r.permit_ok = False
    if state not in LIVE5:
        r.digest = r.t_act_min = r.t_act_max = None
    if state is OFFLINE:
        r.t_attach = None
    r.up_strict = None  # the strict reading counts only UPs seen in FAULT itself
    return r


def _note_pedal(r: Ref, kind: PedalEventKind, t: int) -> None:
    if r.state in LIVE5:
        r.t_act_max = t
        if kind in GESTURES:
            r.t_act_min = t
    if kind is K.UP:
        r.up_lenient = t
        if r.state is FAULT:
            r.up_strict = t
    elif kind in (K.DOWN, K.LOST, K.STUCK):
        r.up_lenient = r.up_strict = None
    elif kind is K.HOLD:
        r.up_strict = None
    elif kind is K.UNSTABLE:
        # Up but not quiet: both readings start counting again.
        r.up_lenient = None if r.up_lenient is None else t
        r.up_strict = None if r.up_strict is None else t


def _ask(question: str, *opts: tuple[Opt, str]) -> list[Opt]:
    return [o._replace(question=question, choice=choice) for o, choice in opts]


def table(r: Ref, ev: object, t: int, s: Steps) -> list[Opt]:
    """Every outcome the contract allows for ``ev`` at grid time ``t``; the first is the plain
    reading when there is one."""
    st = r.state
    emitting = st in EMITTING
    base = r.copy()
    if isinstance(ev, Tick):
        base.t_tick = t
    if isinstance(ev, Pedal):
        _note_pedal(base, ev.event.kind, t)
    keep = [Opt(base, ())]

    if isinstance(ev, Detached):
        new = _enter(base, OFFLINE, t)
        if emitting:
            return [Opt(new, (rep("detached"), rep("interrupted")))]
        return [Opt(new, (rep("detached"),))]
    if isinstance(ev, LinkFault):
        if st is OFFLINE:
            return keep
        new = _enter(base, FAULT, t, "link")
        if emitting:
            return [Opt(new, (STOP, rep("fault"), rep("interrupted")))]
        return [Opt(new, (STOP, rep("fault")))]
    if isinstance(ev, Shutdown):
        return [Opt(base, (STOP, rep("interrupted")) if emitting else (STOP,))]
    if isinstance(ev, Attached):
        if st is not OFFLINE:
            return keep
        new = _enter(base, IDLE if ev.fresh else SPENT, t)
        new.t_attach = t
        return [Opt(new, (rep("attached"),))]
    if isinstance(ev, Tick):
        return _tick(base, r, t, s, stalled=ev.stalled is True)
    if isinstance(ev, Pedal):
        return _pedal_row(base, ev.event, t, s)
    if isinstance(ev, Offer):
        return _offer_row(base, ev, t, s)
    if isinstance(ev, Withdraw):
        if st is ARMED:
            return [Opt(_enter(base, SPENT, t), (rep("withdrawn"),))]
        if st in SHOWING:  # RELEASING as HOLDING (the owner's decision of 2026-11-16)
            return [Opt(_enter(base, SPENT, t), (STOP, rep("withdrawn")))]
        if st is STARTING:
            return _ask(
                "Withdraw in STARTING (not in the table)",
                (Opt(base, ()), "ignored"),
                (Opt(_enter(base, SPENT, t), (STOP, rep("withdrawn"))), "stops and spends"),
            )
        return keep
    # In RELEASING the journal and the outline are judged at the release (the owner's
    # decision of 2026-11-16), so their news is taken there as in HOLDING.
    if isinstance(ev, PreviewStatus):
        if st in SHOWING:
            base.st_t, base.st_loops = t, ev.loops
        return keep
    if isinstance(ev, JournalReady):
        if st in IN_HOLD and ev.job_digest == r.digest:
            base.journal = True
        return keep
    if isinstance(ev, JournalFailed):
        if st is HOLDING:
            return [Opt(_enter(base, PREVIEW, t), (rep("hold_cancelled"),))]
        if st is RELEASING:
            return _ask(
                "JournalFailed in RELEASING (not in the owner's words)",
                (Opt(_enter(base, PREVIEW, t), (rep("hold_cancelled"),)), "cancels the hold"),
                (Opt(base, ()), "ignored"),
            )
        return keep
    if isinstance(ev, EngraveStarted):
        if st is not STARTING:
            return keep
        if r.permit_ok:
            return [Opt(_enter(base, ENGRAVING, t), (rep("engrave_started"),))]
        # Ruled after review (the designer's ruling 2 of 2026-11-16; it was an open question
        # here): accepted only for a redeemed permit, otherwise the link is stopped and the
        # gate reports a fault.
        fault = _enter(base, FAULT, t, "link")
        return [Opt(fault, (STOP, rep("fault"), rep("interrupted")))]
    if isinstance(ev, EngraveRefused):
        if st is STARTING:
            return [Opt(_enter(base, ARMED, t), (STOP, rep("start_refused")))]
        return keep
    if isinstance(ev, EngraveFinished):
        if st is ENGRAVING:
            return [Opt(_enter(base, SPENT, t), (rep("done"),))]
        return keep
    raise AssertionError(f"no row for {ev!r}")


def _expiry(t: int, bases: tuple[int, ...], limit: int) -> str:
    """'yes', 'no' or 'maybe': has ``limit`` passed since the baseline, over every reading
    of the baseline and of the boundary (at least, or more than)?"""
    if t - max(bases) > limit:
        return "yes"
    if t - min(bases) < limit:
        return "no"
    return "maybe"


def _tick(base: Ref, r: Ref, t: int, s: Steps, *, stalled: bool = False) -> list[Opt]:
    """``stalled``, added for the owner's ruling 7 of 2026-11-16: the laser loop marks the
    Tick after the link caught a stall by its own guard, and the owner's words make it a
    stall wherever a stall is one (from the press that began the hold to the first list).
    Where no stall row applies it is an ordinary Tick."""
    st = r.state
    keep = [Opt(base, ())]
    late = stalled or (r.t_tick is not None and t - r.t_tick > s.tick_gap)
    if st is IDLE:
        close = Opt(_enter(base, SPENT, t), (rep("arm_window_closed"),))
        age = t - r.t_attach
        if age > s.arm_window:
            return [close]
        if age == s.arm_window:
            return _ask(
                "a Tick exactly arm_window_s after Attached",
                (close, "closes the window"),
                (Opt(base, ()), "still open"),
            )
        return keep
    bases: tuple[int, ...] = ()
    if st in (ARMED, PREVIEW):
        bases = (r.t_act_min, r.t_act_max)
    if st is ARMED:
        verdict = _expiry(t, bases, s.arm_timeout)
        expire = Opt(_enter(base, SPENT, t), (rep("arm_expired"),))
        if verdict == "yes":
            return [expire]
        if verdict == "maybe":
            return _ask(
                "what restarts the arm timeout (LOST? entering ARMED?) and the exact boundary",
                (expire, "expired"),
                (Opt(base, ()), "still armed"),
            )
        return keep
    if st in (PREVIEW, HOLDING):
        off = Opt(_enter(base, ARMED, t), (STOP, rep("preview_off")))
        if late:
            return [off]
        questions = []
        if r.t_tick is None:
            questions.append("a Tick in PREVIEW or HOLDING with no earlier Tick")
        if st is PREVIEW:
            verdict = _expiry(t, bases, s.preview_timeout)
            if verdict == "yes":
                return [off]
            if verdict == "maybe":
                questions.append("what restarts the preview timeout and the exact boundary")
        if questions:
            return _ask("; ".join(questions), (off, "preview off"), (Opt(base, ()), "carries on"))
        return keep
    if st is RELEASING:
        # The owner's decision of 2026-11-16: a stall as in HOLDING; otherwise, once the
        # window has passed with the pedal still down, back to PREVIEW with a report that
        # he held too long. The red outline carries on.
        off = Opt(_enter(base, ARMED, t), (STOP, rep("preview_off")))
        if late:
            return [off]
        over = Opt(_enter(base, PREVIEW, t), (rep("hold_cancelled"),))
        age = t - r.t_hold
        readings: list[tuple[Opt, str]] = []
        questions = []
        if r.t_tick is None:
            questions.append("a Tick in RELEASING with no earlier Tick")
            readings.append((off, "a stall"))
        if age > s.release_window:
            readings.append((over, "held too long"))
        elif age == s.release_window:
            questions.append("a Tick exactly release_window_s after the hold completed")
            readings += [(over, "held too long"), (Opt(base, ()), "carries on")]
        else:
            readings.append((Opt(base, ()), "carries on"))
        if questions:
            return _ask("; ".join(questions), *readings)
        return [readings[0][0]]
    if st in EMITTING:
        # Added after review (interlock D1, the designer's ruling 1 of 2026-11-16): in
        # ENGRAVING, and in STARTING once the permit has been redeemed, a Tick more than
        # max_tick_gap_s after the previous one is a stall: the link stops and the job ends.
        # Before redemption the ruling says nothing; nothing has been sent that can emit, and
        # this reference takes the stall to spend the permit (so the start is refused).
        if st is ENGRAVING or r.permit_ok:
            act = Opt(_enter(base, SPENT, t), (STOP, rep("interrupted")))
        else:
            spent = base.copy()
            spent.permit_used = True
            act = Opt(spent, ())
        if late:
            return [act]
        if r.t_tick is None:
            return _ask(
                "a Tick in STARTING or ENGRAVING with no earlier Tick",
                (act, "a stall"),
                (Opt(base, ()), "carries on"),
            )
        return keep
    if st is FAULT and r.fault == "pedal":
        clear = Opt(_enter(base, SPENT, t), (rep("fault_cleared"),))
        if r.up_strict is not None and t - r.up_strict > s.fault_clear:
            return [clear]
        if r.up_lenient is not None and t - r.up_lenient >= s.fault_clear:
            return _ask(
                "when FAULT(pedal) clears (an UP before the fault, UNSTABLE, the boundary)",
                (clear, "clears"),
                (Opt(base, ()), "stays"),
            )
        return keep
    return keep


def _pedal_row(base: Ref, pe: PedalEvent, t: int, s: Steps) -> list[Opt]:
    st = base.state
    k = pe.kind
    keep = [Opt(base, ())]
    if k is K.DOWN:
        if st is PREVIEW and pe.clean:
            ready = (
                t - base.t_preview >= s.min_preview
                and base.st_t is not None
                and t - base.st_t <= s.status_age
                and base.st_loops >= 1
                and base.t_attach is not None
                and t - base.t_attach >= s.warmup
            )
            if not ready:
                return [Opt(base, (rep("hold_ignored"),))]
            new = _enter(base, HOLDING, t)
            new.journal = False
            return [Opt(new, (("RequestJournal", base.digest), rep("hold_started")))]
        if st is PREVIEW:
            return _ask(
                "a DOWN that is not clean, in PREVIEW",
                (Opt(base, ()), "ignored"),
                (Opt(base, (rep("hold_ignored"),)), "reported as hold_ignored"),
            )
        if st in EMITTING and base.came_up:
            # In STARTING too, ruled after review (ruling 2; it was an open question here).
            return [Opt(_enter(base, SPENT, t), (STOP, rep("interrupted")))]
        return keep
    if k is K.UP:
        if st is HOLDING:
            return [Opt(_enter(base, PREVIEW, t), (rep("hold_cancelled"),))]
        if st is RELEASING:
            return _release(base, pe, t, s)
        if st in EMITTING:
            base.came_up = True
        return keep
    if k is K.TAP:
        if st is ARMED:
            new = _enter(base, PREVIEW, t)
            new.t_preview = t
            act = Opt(new, (("StartPreview", base.digest), rep("preview_on")))
        elif st is PREVIEW:
            act = Opt(_enter(base, ARMED, t), (STOP, rep("preview_off")))
        else:
            return keep
        if pe.clean:
            return [act]
        question = f"a TAP marked not clean, in {st.name}"
        return _ask(question, (act, "acted on"), (keep[0], "ignored"))
    if k is K.HOLD:
        # Changed for the owner's decision of 2026-11-16: the completed hold issues no
        # permit. It enters RELEASING and reports it, so the station can say "lift your foot
        # to engrave"; the journal and the outline are judged at the release.
        if st is not HOLDING:
            return keep
        cancel = Opt(_enter(base, PREVIEW, t), (rep("hold_cancelled"),))
        new = _enter(base, RELEASING, t)
        new.t_hold = t
        act = Opt(new, (rep("hold_completed"),))
        if pe.clean:
            return [act]
        return _ask(
            "a HOLD marked not clean, in HOLDING",
            (act, "asks for the release as if clean"),
            (cancel, "cancels the hold"),
            (keep[0], "ignored"),
        )
    if k in (K.STUCK, K.UNSTABLE):
        if st is ARMED:
            return [Opt(_enter(base, FAULT, t, "pedal"), (rep("fault"),))]
        if st in SHOWING:
            return [Opt(_enter(base, FAULT, t, "pedal"), (STOP, rep("fault")))]
        if st in EMITTING:
            # In STARTING too, ruled after review (ruling 2; it was an open question here).
            return [Opt(_enter(base, FAULT, t, "pedal"), (STOP, rep("interrupted"), rep("fault")))]
        if st in (IDLE, SPENT):
            return _ask(
                f"STUCK or UNSTABLE in {st.name} (not in the table)",
                (keep[0], "ignored"),
                (Opt(_enter(base, FAULT, t, "pedal"), (rep("fault"),)), "pedal fault"),
            )
        return keep
    if k is K.LOST and st in SHOWING:
        return [Opt(_enter(base, ARMED, t), (STOP, rep("preview_off")))]
    if k is K.HOLD_LOST and st is HOLDING:
        # Added for the verifiers' start attack D6 of 2026-11-17: a hold that can no longer
        # complete ends at once, as a cancelled hold; the red outline carries on.
        return [Opt(_enter(base, PREVIEW, t), (rep("hold_cancelled"),))]
    if k is K.SLOW and st in IN_HOLD:
        # Added for the verifiers' defect D2 of 2026-11-17: a pedal read too slowly during
        # the hold ends it as a lost reading does. It was dropped, and a slow stretch that
        # began after the hold ran through the release and the whole engraving.
        return [Opt(_enter(base, ARMED, t), (STOP, rep("preview_off")))]
    if k in (K.LOST, K.SLOW) and st in EMITTING:
        # The owner's ruling 9 of 2026-11-16 (built on the designer's recommendation): in
        # STARTING and ENGRAVING a pedal that cannot be read reliably (the monitor's LOST, or
        # its SLOW: readings more than debounce_s apart for over half a second) stops the
        # job: StopLink, SPENT, "interrupted". It was "LOST changes nothing by itself".
        return [Opt(_enter(base, SPENT, t), (STOP, rep("interrupted")))]
    return keep


def _release(base: Ref, pe: PedalEvent, t: int, s: Steps) -> list[Opt]:
    """An UP in RELEASING, by the owner's words of 2026-11-16: the clean release of the
    press whose hold completed, arriving within release_window_s of the completed hold,
    issues the permit and StartEngrave if the journal is ready and the outline fresh, judged
    now. A release later than that fires nothing and goes back to PREVIEW."""
    cancel = Opt(_enter(base, PREVIEW, t), (rep("hold_cancelled"),))
    if base.t_tick is None or t - base.t_tick > s.tick_gap:
        # Added for the verifiers' defect D3 of 2026-11-17: a release more than
        # max_tick_gap_s after the last Tick, or with no Tick at all, is a stall (ruling 7:
        # a stall from the press that began the hold on refuses the start). The gate holds
        # it itself; it held only by the laser loop's order of events.
        return [Opt(_enter(base, ARMED, t), (STOP, rep("preview_off")))]
    ready = base.journal and base.st_t is not None and t - base.st_t <= s.status_age
    if ready:
        new = _enter(base, STARTING, t)
        new.permit_t, new.permit_used, new.permit_ok, new.came_up = t, False, False, True
        fire = Opt(new, (("StartEngrave", base.digest), rep("permit_issued")))
    else:
        fire = cancel
    if not pe.clean:
        return _ask(
            "an UP marked not clean, in RELEASING",
            (cancel, "cancels the hold"),
            (Opt(base, ()), "ignored"),
        )
    age = t - base.t_hold
    if age < s.release_window:
        return [fire]
    if age == s.release_window and fire is not cancel:
        return _ask(
            "a release exactly release_window_s after the hold completed",
            (fire, "fires"),
            (cancel, "held too long"),
        )
    return [cancel]


def _offer_row(base: Ref, ev: Offer, t: int, s: Steps) -> list[Opt]:
    st = base.state
    armed = _enter(base, ARMED, t)
    armed.digest = ev.job_digest
    armed.t_act_min = armed.t_act_max = t
    arm = Opt(armed, (rep("armed"),))
    quiet, loud = Opt(base, ()), Opt(base, (rep("offer_refused"),))

    def refused(question: str, with_arm: bool = False) -> list[Opt]:
        opts = [(quiet, "refused silently"), (loud, "refused with offer_refused")]
        return _ask(question, *([(arm, "arms")] if with_arm else []), *opts)

    if st is IDLE and ev.origin == "power_on":
        age = t - base.t_attach
        if age < s.arm_window:
            return [arm]
        if age == s.arm_window:
            return refused("a power-on Offer exactly arm_window_s after Attached", True)
        return refused("a power-on Offer in IDLE after the window, before the Tick closes it")
    if st is IDLE:
        return [arm]
    if st is SPENT and ev.origin == "local":
        ok_emit = base.t_end_emit is None or t - base.t_end_emit >= s.local_rearm
        ok_any = base.t_end_any is None or t - base.t_end_any >= s.local_rearm
        if ok_emit and ok_any:
            return [arm]
        if ok_emit:
            return refused("a local Offer soon after an end that was not an engraving", True)
        return refused("how a local Offer inside the re-arm lockout is refused")
    if st is SPENT:
        return [loud]
    return refused(f"an Offer in {st.name} (not in the table)")


class RedeemOpt(NamedTuple):
    ref: Ref
    ok: bool
    question: str = ""
    choice: str = ""


def table_redeem(r: Ref, p: Permit, digest: str, t: int, s: Steps) -> list[RedeemOpt]:
    if r.permit_nonce is None or p.nonce != r.permit_nonce:
        return [RedeemOpt(r, False)]
    spent = r.copy()
    spent.permit_used = True
    good = (
        not r.permit_used
        and r.state is STARTING
        and digest == p.job_digest == r.digest
        and t - r.permit_t <= s.permit_ttl
    )
    if not good:
        return [RedeemOpt(spent, False)]
    ok = spent.copy()
    ok.permit_ok = True
    if p.issued_at != at(r.permit_t):
        q = "the outstanding nonce with a changed issued_at, inside the true lifetime"
        return [RedeemOpt(spent, False, q, "refused"), RedeemOpt(ok, True, q, "accepted")]
    return [RedeemOpt(ok, True)]


# -------------------------------------------------------------- the safety properties

PHASES = (
    "no accepted Offer since the last Withdraw, Detached or LinkFault",
    "no TAP in ARMED since the Offer (or since the last LOST)",
    "no qualifying clean DOWN in PREVIEW since the TAP",
    "no clean HOLD completing that press",
    "complete",
)


class Watch:
    """The history the properties need. ``phase`` is how far along the path to a permit we
    are: 0 nothing, 1 an Offer accepted, 2 then a TAP in ARMED, 3 then a clean DOWN in
    PREVIEW at least min_preview_s after the TAP and after a loop, the gate still in
    HOLDING, 4 then a clean HOLD, the gate in RELEASING (added for the owner's decision of
    2026-11-16: the release, not the hold, fires). Withdraw, Detached and LinkFault put it
    back to 0; LOST back to 1 at most."""

    __slots__ = (
        "armed_digest",
        "att_fresh",
        "att_t",
        "emitted",
        "end_t",
        "held",
        "hold_t",
        "journal_ok",
        "loop_seen",
        "older",
        "permit",
        "permit_t",
        "phase",
        "redeemed",
        "st_t",
        "stalled",
        "tap_t",
        "tick_t",
    )

    def __init__(self) -> None:
        for name in self.__slots__:
            setattr(self, name, None)
        self.phase = 0
        self.att_fresh = self.loop_seen = self.journal_ok = self.emitted = self.redeemed = False
        # Added after review (P13, the designer's ruling 1): the previous Tick, and whether
        # a Tick came too late since the gate last entered STARTING.
        self.stalled = False
        # Added for the owner's decision of 2026-11-16: whether a HOLD has been sent on this
        # path (kept only by a search that leaves out every UP after it, P15).
        self.held = False

    def copy(self) -> Watch:
        new = object.__new__(Watch)
        for name in self.__slots__:
            setattr(new, name, getattr(self, name))
        return new

    def key(self, t: int, s: Steps, state: GateState) -> tuple[object, ...]:
        # Outside STARTING the gate holds no permit (its fingerprint shows it), so it
        # answers every redeem alike; all that matters there is that an old permit exists,
        # to be replayed when the next one is out. The one before it is replaced then.
        permit: object = self.permit is not None
        if self.permit is not None and state is STARTING:
            age = _age(self.permit_t, t, s.permit_ttl + 1)
            permit = (age, self.redeemed, self.older is not None)
        return (
            _age(self.att_t, t, max(s.arm_window + 1, s.warmup)),
            self.att_fresh,
            self.phase,
            _age(self.tap_t, t, s.min_preview),
            self.loop_seen,
            _age(self.st_t, t, s.status_age + 1),
            self.journal_ok,
            self.armed_digest,
            self.emitted,
            _age(self.end_t, t, s.local_rearm),
            permit,
            _age(self.tick_t, t, s.tick_gap + 1),
            self.stalled,
            _age(self.hold_t, t, s.release_window + 1),
            self.held,
        )


Finding = tuple[str, str]
"""(property, one-line description)"""

State3 = tuple[GateState, str | None, str | None]
"""(state, fault_kind, job_digest)"""


def event_name(ev: object) -> str:
    if isinstance(ev, Pedal):
        return f"Pedal({ev.event.kind.name}{', clean' if ev.event.clean else ''})"
    return type(ev).__name__


def watch_event(
    w: Watch,
    ev: object,
    before: State3,
    after: State3,
    actions: tuple[object, ...],
    t: int,
    s: Steps,
) -> tuple[Watch, list[Finding]]:
    (st, fk, dg), (st2, fk2, dg2) = before, after
    pk = ev.event.kind if isinstance(ev, Pedal) else None
    clean = isinstance(ev, Pedal) and ev.event.clean
    name = event_name(ev)
    bad: list[Finding] = []
    sig = signature(actions)

    # P1, P5, P6, P8: what a StartEngrave needs. Changed for the owner's decision of
    # 2026-11-16: the clean release (UP) in RELEASING of a press whose hold completed, with
    # the journal and a fresh outline judged at the release; it was the HOLD in HOLDING.
    starts = [a for a in actions if isinstance(a, StartEngrave)]
    if len(starts) > 1:
        bad.append(("P6", "two StartEngrave actions for one event"))
    for a in starts:
        if not (pk is K.UP and st is RELEASING):
            bad.append(("P1", f"StartEngrave for {name} in {st.name}"))
        if not clean:
            bad.append(("P1", f"StartEngrave for {name}, which is not a clean gesture"))
        if w.phase != 4:
            # The root cause; the journal and status are only followed along a valid path.
            bad.append(("P1", f"StartEngrave with {PHASES[w.phase]}"))
        elif not w.journal_ok:
            bad.append(("P1", "StartEngrave with no JournalReady for this hold"))
        elif w.st_t is None or t - w.st_t > s.status_age:
            bad.append(("P1", "StartEngrave with no fresh PreviewStatus from this preview"))
        elif w.hold_t is None or t - w.hold_t > s.release_window:
            # P14: a release after the window yields nothing.
            bad.append(("P14", "StartEngrave for a release after the release window"))
        if w.att_t is None or t - w.att_t < s.warmup:
            bad.append(("P8", "StartEngrave within warmup_s of Attached"))
        if not (a.permit.job_digest == w.armed_digest == dg2):
            bad.append(("P5", "the permit's digest is not the armed job's"))
        if isinstance(ev, Pedal) and a.permit.issued_at != ev.event.at:
            bad.append(("P6", "the permit's issued_at is not the release's own time"))
        if not HEX32.fullmatch(a.permit.nonce):
            bad.append(("P6", "the permit's nonce is not 32 hex characters"))
        if a.permit.nonce in {p.nonce for p in (w.permit, w.older) if p is not None}:
            bad.append(("P6", "a nonce was issued twice"))
    for a in actions:
        if isinstance(a, StartPreview):
            if not (pk is K.TAP and st is ARMED):
                bad.append(("P1", f"StartPreview for {name} in {st.name}"))
            if a.job_digest != w.armed_digest:
                bad.append(("P5", "StartPreview for a job that is not the armed one"))
        if isinstance(a, RequestJournal):
            if not (pk is K.DOWN and clean and st is PREVIEW):
                bad.append(("P1", f"RequestJournal for {name} in {st.name}"))
            if a.job_digest != w.armed_digest:
                bad.append(("P5", "RequestJournal for a job that is not the armed one"))

    # P14, added for the owner's decision of 2026-11-16: a release after the window yields
    # nothing, and no pedal event in RELEASING but the release can lead on.
    # ARMED as well as PREVIEW since the verifiers' defect D3 of 2026-11-17: a release after a
    # silence of the ticks is a stall, which stops the red dot (row 22d); it fires nothing.
    late = st is RELEASING and w.hold_t is not None and t - w.hold_t > s.release_window
    if late and pk is K.UP and (starts or st2 not in (PREVIEW, ARMED)):
        bad.append(("P14", f"a release after the window left the gate in {st2.name}"))
    if st is RELEASING and st2 in EMITTING and pk is not K.UP:
        bad.append(("P14", f"{name} in RELEASING led to {st2.name}"))

    # P1, P4: how each state may be entered (contract, test 5, first bullet).
    if st2 is not st:
        if st2 is HOLDING and not (st is PREVIEW and pk is K.DOWN and clean):
            bad.append(("P1", f"HOLDING entered from {st.name} by {name}"))
        if st2 is RELEASING and not (st is HOLDING and pk is K.HOLD and clean):
            bad.append(("P1", f"RELEASING entered from {st.name} by {name}"))
        if st2 is RELEASING and any(isinstance(a, StartEngrave) for a in actions):
            bad.append(("P1", "a permit issued on entering RELEASING"))
        if st2 is PREVIEW and not ((st is ARMED and pk is K.TAP) or st in IN_HOLD):
            bad.append(("P1", f"PREVIEW entered from {st.name} by {name}"))
        if st2 is STARTING and not (st is RELEASING and starts):
            bad.append(("P1", f"STARTING entered from {st.name} by {name}"))
        if st2 is ENGRAVING and not (st is STARTING and isinstance(ev, EngraveStarted)):
            bad.append(("P1", f"ENGRAVING entered from {st.name} by {name}"))
        if st2 is ENGRAVING and not w.redeemed:
            # Added after review (ruling 2): only the link's start of a redeemed permit.
            bad.append(("P1", "ENGRAVING entered with no permit redeemed"))
        if st is OFFLINE and not isinstance(ev, Attached):
            bad.append(("P4", f"OFFLINE left for {st2.name} by {name}"))
        if st2 is IDLE and not (st is OFFLINE and isinstance(ev, Attached) and ev.fresh):
            bad.append(("P4", f"IDLE entered from {st.name} by {name}"))
    arming = isinstance(ev, Offer) and st2 is ARMED and (st is not ARMED or dg2 != dg)
    if arming:
        if ev.origin == "power_on":
            if st is not IDLE:
                bad.append(("P4", f"a power-on Offer armed from {st.name}"))
            elif not w.att_fresh:
                bad.append(("P4", "a power-on Offer armed after an Attached that was not fresh"))
            elif w.att_t is None or t - w.att_t > s.arm_window:
                bad.append(("P4", "a power-on Offer armed after the arm window"))
        elif st not in (IDLE, SPENT):
            bad.append(("P4", f"a local Offer armed from {st.name}"))
        if w.emitted:
            if ev.origin != "local":
                bad.append(("P4", "ARMED again after emission without a power cycle"))
            elif w.end_t is None or t - w.end_t < s.local_rearm:
                bad.append(("P4", "a local Offer re-armed within local_rearm_s of the job's end"))
    elif st2 is ARMED and st is not ARMED:
        # Back from a preview, or row 24 (EngraveRefused: nothing was sent that could emit).
        back = st in SHOWING or (st is STARTING and isinstance(ev, EngraveRefused))
        if not back:
            bad.append(("P4", f"ARMED entered from {st.name} by {name}"))

    # P5: the digest is fixed from arming to the end of the job.
    if st in LIVE5 and st2 in LIVE5 and not arming and not (dg2 == dg == w.armed_digest):
        bad.append(("P5", f"the job digest changed in {st.name} on {name}"))
    if st2 in LIVE5 and dg2 is None:
        bad.append(("P5", f"no job digest in {st2.name}"))

    # P7: leaving a live state stops the link.
    if st in LIVE4 and st2 is not st and st2 not in (HOLDING, RELEASING, STARTING, ENGRAVING):
        exempt = (
            isinstance(ev, Detached)
            or (st in IN_HOLD and st2 is PREVIEW)  # the cancelled-hold rows
            or (st is ENGRAVING and isinstance(ev, EngraveFinished))
        )
        if not exempt and STOP not in sig:
            bad.append(("P7", f"{st.name} -> {st2.name} on {name} without StopLink"))

    # P9: no dead end; FAULT(link) leaves only through Detached.
    if isinstance(ev, Detached) and st2 is not OFFLINE:
        bad.append(("P9", f"Detached left the gate in {st2.name}"))
    left_link_fault = st is FAULT and fk == "link" and (st2, fk2) != (FAULT, "link")
    if left_link_fault and not isinstance(ev, Detached):
        bad.append(("P9", f"FAULT(link) left for {st2.name} by {name}"))

    # P12: fault_kind only in FAULT.
    if (st2 is FAULT) != (fk2 is not None):
        bad.append(("P12", f"fault_kind is {fk2!r} in {st2.name}"))

    # P13, added after review (interlock D1, the designer's ruling 1 of 2026-11-16): after a
    # gap longer than max_tick_gap_s between two Ticks in STARTING or ENGRAVING, no further
    # chunk can be started. Once the link may be sending chunks (ENGRAVING, or STARTING with
    # the permit redeemed) the stall must stop the link and end the job then and there; and
    # until a new gesture has issued a new permit, the gate never reaches ENGRAVING and no
    # permit is redeemed (see ``watch_redeem``).
    # A Tick marked stalled counts as one too (added for the owner's ruling 7 of 2026-11-16).
    stalled_now = (
        isinstance(ev, Tick)
        and st in EMITTING
        and (ev.stalled is True or (w.tick_t is not None and t - w.tick_t > s.tick_gap))
    )
    if stalled_now and (st is ENGRAVING or w.redeemed):
        if STOP not in sig:
            bad.append(("P13", f"a stall in {st.name} did not stop the link"))
        if st2 in EMITTING:
            bad.append(("P13", f"a stall in {st.name} left the gate in {st2.name}"))
    if (stalled_now or w.stalled) and st2 is ENGRAVING:
        bad.append(("P13", f"ENGRAVING after a stall, on {name}"))

    # Update the history.
    w2 = w.copy()
    if isinstance(ev, Tick):
        w2.tick_t = t
    w2.stalled = (w.stalled or stalled_now) and st2 in EMITTING and not starts
    if isinstance(ev, Attached) and st is OFFLINE and st2 is not OFFLINE:
        w2.att_t, w2.att_fresh = t, ev.fresh
        if ev.fresh:
            w2.emitted = False
    if st2 in EMITTING:
        w2.emitted = True
    if w2.emitted and st in LIVE5 and st2 not in LIVE5:
        w2.end_t = t  # the job ended, after a permit was issued for it
    for a in starts:
        w2.older, w2.permit, w2.permit_t, w2.redeemed = w.permit, a.permit, t, False
    if isinstance(ev, (Withdraw, Detached, LinkFault)):
        w2.phase = 0
    elif pk is K.LOST:
        # The contract keeps the job armed after LOST (rows 30 and 31): LOST breaks the
        # gesture under way, and a new TAP must start it again, but it does not disarm.
        w2.phase = min(w.phase, 1)
    elif arming:
        w2.phase = 1
    elif pk is K.TAP and st is ARMED and w.phase >= 1:
        w2.phase, w2.tap_t, w2.loop_seen, w2.st_t = 2, t, False, None
    elif (
        pk is K.DOWN
        and clean
        and st is PREVIEW
        and st2 is HOLDING
        and w.phase == 2
        and w.loop_seen
        and t - w.tap_t >= s.min_preview
    ):
        w2.phase, w2.journal_ok = 3, False
    elif pk is K.HOLD and clean and st is HOLDING and st2 is RELEASING and w.phase == 3:
        w2.phase, w2.hold_t = 4, t  # the hold completed (the owner's decision of 2026-11-16)
    elif starts:
        w2.phase = 1
    if isinstance(ev, PreviewStatus) and w2.phase >= 2:
        w2.st_t = t
        w2.loop_seen = w2.loop_seen or ev.loops >= 1
    if isinstance(ev, JournalReady) and w2.phase in (3, 4) and ev.job_digest == w.armed_digest:
        w2.journal_ok = True
    if w2.phase == 4 and st2 is not RELEASING:
        w2.phase = 2 if st2 is PREVIEW else 1
    if w2.phase == 3 and st2 is not HOLDING:
        w2.phase = 2 if st2 is PREVIEW else 1
    if w2.phase == 2 and st2 not in (PREVIEW, HOLDING):
        w2.phase = 1
    if w2.phase == 1 and st2 not in (ARMED, STARTING):
        w2.phase = 0
    # Drop what no longer matters, so that equal histories compare equal.
    if w2.phase < 2:
        w2.tap_t, w2.loop_seen, w2.st_t = None, False, None
    if w2.phase < 3:
        w2.journal_ok = False
    if w2.phase < 4:
        w2.hold_t = None
    if arming:
        w2.armed_digest = dg2
    if st2 not in LIVE5:
        w2.armed_digest = None
    if st2 is OFFLINE:
        w2.att_t = None
    if st2 is not IDLE:
        w2.att_fresh = False  # read only when a power-on Offer arms from IDLE
    if not w2.emitted:
        w2.end_t = None
    return w2, bad


def watch_redeem(
    w: Watch,
    variant: str,
    p: Permit,
    digest: str,
    ok: object,
    before: State3,
    after: State3,
    t: int,
    s: Steps,
) -> tuple[Watch, list[Finding]]:
    bad: list[Finding] = []
    if not isinstance(ok, bool):
        bad.append(("P6", f"redeem returned {ok!r}, not a bool"))
    if ok:
        if w.permit is None or p != w.permit:
            bad.append(("P6", f"redeem accepted a permit the gate did not issue ({variant})"))
        else:
            if w.redeemed:
                bad.append(("P6", "the same permit was redeemed twice"))
            if t - w.permit_t > s.permit_ttl:
                bad.append(("P6", "a permit was redeemed after its lifetime"))
        if before[0] is not STARTING:
            bad.append(("P6", f"a permit was redeemed in {before[0].name} ({variant})"))
        if w.permit is None or not (digest == w.permit.job_digest == before[2]):
            bad.append(("P6", f"a permit was redeemed for another digest ({variant})"))
        if w.stalled:
            bad.append(("P13", f"a permit was redeemed after a stall ({variant})"))
    if after != before:
        bad.append(("P6", f"redeem changed the gate from {before[0].name} to {after[0].name}"))
    if ok and w.permit is not None and p.nonce == w.permit.nonce:
        w = w.copy()
        w.redeemed = True
    return w, bad


# ------------------------------------------------------------------- the configuration key


def field_caps(s: Steps) -> dict[str, int]:
    """How long each time the gate keeps can matter, in grid steps, read off machine.py: each
    is only ever compared with the clock against the deadlines named here (the comparison in
    brackets), so two ages past the cap behave alike. A float the gate keeps that is not
    listed gets the longest deadline plus one step, which is always safe."""
    return {
        # Always the latest event time; every event here is stamped at or after it.
        "_clock": 0,
        # Read only by deadline(), for the display.
        "_hold_started_at": 0,
        "_attached_at": max(s.arm_window, s.warmup),  # (< W, >= W, < warmup)
        "_job_ended_at": s.local_rearm,  # (>=)
        "_last_tick_at": s.tick_gap + 1,  # (>)
        "_pedal_up_since": s.fault_clear,  # (>=), and only in FAULT
        "_activity_at": max(s.arm_timeout, s.preview_timeout),  # (>= both)
        "_preview_since": s.min_preview,  # (<)
        "_status_at": s.status_age + 1,  # (<=)
        # Added for the owner's decision of 2026-11-16: in RELEASING, when the hold
        # completed, compared with the release window (<) and read by deadline().
        "_hold_completed_at": s.release_window,
    }


def _float_age(v: float, now: float, cap: int) -> object:
    steps = (now - v) / Q
    if not math.isfinite(steps) or abs(steps - round(steps)) > 1e-6:
        return ("off-grid", v)
    return max(-cap, min(cap, round(steps)))


_CLONEABLE = frozenset({type(None), bool, int, float, str, GateState, Permit, GateConfig})


def clone(g: Gate) -> Gate:
    """A copy of the gate. Every value it keeps is immutable, so a shallow copy is a full one;
    anything else falls back to a deep copy."""
    fields = g.__dict__
    if all(type(v) in _CLONEABLE for v in fields.values()):
        new = object.__new__(Gate)
        new.__dict__.update(fields)
        return new
    return copy.deepcopy(g)


_SWAP = {JOB_A: JOB_B, JOB_B: JOB_A}


def _swapped(v: object) -> object:
    if type(v) is str:
        return _SWAP.get(v, v)
    if type(v) is Permit:
        return dataclasses.replace(v, job_digest=_SWAP.get(v.job_digest, v.job_digest))
    return v


def swap_digests(g: Gate, ref: Ref | None, w: Watch) -> tuple[Gate, Ref | None, Watch] | None:
    """The same configuration with the two job digests' names exchanged. The gate, Ref and
    Watch only ever compare digests for equality, and the alphabet holds every event for
    both, so a configuration and its swap have the same future up to the names. The search
    keeps one of each pair: the one with job A armed. None if the gate keeps a value this
    cannot swap."""
    fields = g.__dict__
    if not all(type(v) in _CLONEABLE for v in fields.values()):
        return None
    g2 = object.__new__(Gate)
    g2.__dict__.update({k: _swapped(v) for k, v in fields.items()})
    ref2 = None
    if ref is not None:
        ref2 = ref.copy()
        ref2.digest = _swapped(ref.digest)
    w2 = w.copy()
    w2.armed_digest = _swapped(w.armed_digest)
    w2.permit = _swapped(w.permit)
    w2.older = _swapped(w.older)
    return g2, ref2, w2


def swap_label(text: str) -> str:
    return text.replace("(A", "(\0").replace("(B", "(A").replace("(\0", "(B")


def abstract(v: object, now: float, names: dict[str, str], cap: int) -> object:
    """A value the gate keeps, with times replaced by capped ages in grid steps and permit
    nonces by what they are to this search ('issued', 'older', 'unknown')."""
    if v is None or isinstance(v, (bool, Enum)):
        return v
    if isinstance(v, str):
        return ("nonce", names.get(v, "unknown")) if HEX32.fullmatch(v) else v
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return _float_age(v, now, cap)
    if isinstance(v, GateConfig):
        return "config"
    if isinstance(v, (tuple, list)):
        return (type(v).__name__, *(abstract(x, now, names, cap) for x in v))
    if isinstance(v, (set, frozenset)):
        return ("set", *sorted(repr(abstract(x, now, names, cap)) for x in v))
    if isinstance(v, dict):
        items = sorted((repr(k), abstract(x, now, names, cap)) for k, x in v.items())
        return ("dict", *items)
    if dataclasses.is_dataclass(v):
        fields = dataclasses.fields(v)
        return (type(v).__name__, *(abstract(getattr(v, f.name), now, names, cap) for f in fields))
    if hasattr(v, "__dict__"):
        return (type(v).__name__, abstract(dict(vars(v)), now, names, cap))
    return ("opaque", type(v).__name__)


def fingerprint(g: Gate, t: int, names: dict[str, str], caps: dict[str, int], s: Steps) -> tuple:
    now = at(t)
    default = s.longest + 1
    state, fault = g.state, g.fault_kind
    out: list[object] = []
    for name, v in g.__dict__.items():
        if type(v) is float:
            cap = caps.get(name, default)
            if name == "_pedal_up_since" and state is not FAULT:
                # Read only in FAULT. The only ways in are STUCK, which clears it, and
                # UNSTABLE, which restarts it if set: outside FAULT only "set" matters.
                cap = 0
            elif name == "_attached_at" and fault == "link":
                cap = 0  # FAULT(link) is left only by Detached, which forgets it
            elif name == "_activity_at" and state is ENGRAVING:
                cap = 0  # every way out of ENGRAVING leads to a state that forgets it
            out.append(_float_age(v, now, cap))
        elif name == "_status_loops" and type(v) is int:
            out.append(min(v, 1))  # only ever compared with 1
        elif type(v) is Permit:
            age = _float_age(v.issued_at, now, s.permit_ttl + 1)
            out.append((names.get(v.nonce, "unknown"), v.job_digest, age))
        elif type(v) is GateConfig:
            out.append("config")
        elif v is None or type(v) in (bool, int, str, GateState):
            out.append(v)
        else:
            out.append(abstract(v, now, names, default))
    return tuple(out)


# ------------------------------------------------------------------------------ the search

Forbidden = Callable[[GateState, tuple[object, ...], bool], str | None]


class Explorer:
    """Breadth-first search over the real gate. See the module docstring."""

    def __init__(
        self,
        steps: Steps,
        moves: tuple[Move, ...],
        *,
        forbidden: Forbidden | None = None,
        limit: int = 2_000_000,
        progress: Callable[[Explorer], None] | None = None,
        skip: Callable[[Move, Watch], bool] | None = None,
    ) -> None:
        """``skip``, added for the owner's decision of 2026-11-16: leaves a move out of a
        path when it says so (P15 leaves out every UP once a HOLD has been sent)."""
        self.steps = steps
        self.cfg = steps.config()
        self.caps = field_caps(steps)
        self.moves = moves
        self.skip = skip
        self.probes = tuple(m for m in ALL_MOVES if m.label in PROBE_LABELS)
        self.forbidden = forbidden
        self.limit = limit
        self.progress = progress
        self.nodes: list[tuple[object, ...]] = []
        self.seen: set[tuple[object, ...]] = set()
        self.queue: deque[int] = deque()
        self.transitions = 0
        self.violations: dict[str, dict[str, list[object]]] = {}
        self.mismatches: dict[str, list[object]] = {}
        self.errors: dict[str, list[object]] = {}
        self.choices: dict[str, dict[str, list[object]]] = {}
        self.states_seen: set[GateState] = set()
        self.start_engraves = 0
        self.redeemed = 0
        self.shutdowns_probed = 0
        self.stalls_while_emitting = {STARTING: 0, ENGRAVING: 0}  # P13, added after review
        # P14, added for the owner's decision of 2026-11-16: releases met in the search.
        self.releases = {"in time": 0, "at the end": 0, "after the window": 0}

    # bookkeeping

    def path(self, i: int) -> list[str]:
        out = []
        while i > 0:
            node = self.nodes[i]
            out.append(str(node[5]))
            i = int(node[4])
        return out[::-1]

    def _label(self, i: int, text: str) -> str:
        """``text`` names a step taken from node i's stored form; say it as it really was."""
        return swap_label(text) if self.nodes[i][6] else text

    def _note(self, store: dict[str, list[object]], summary: str, i: int, *labels: str) -> None:
        entry = store.get(summary)
        if entry is None:
            store[summary] = [1, [*self.path(i), *labels]]
        else:
            entry[0] += 1

    def _violation(self, prop: str, summary: str, i: int, *labels: str) -> None:
        self._note(self.violations.setdefault(prop, {}), summary, i, *labels)

    def _key(self, g: Gate, ref: Ref | None, w: Watch, t: int) -> tuple[object, ...]:
        names = {}
        if w.older is not None:
            names[w.older.nonce] = "older"
        if w.permit is not None:
            names[w.permit.nonce] = "issued"
        return (
            g.state,
            g.fault_kind,
            g.job_digest,
            fingerprint(g, t, names, self.caps, self.steps),
            None if ref is None else ref.key(t, self.steps),
            w.key(t, self.steps, g.state),
        )

    def _push(self, g: Gate, ref: Ref | None, w: Watch, t: int, parent: int, label: str) -> None:
        """Add a configuration unless an equal one is known. ``label`` is already as it
        really was; the configuration is in the frame of ``parent``."""
        flip = bool(parent >= 0 and self.nodes[parent][6])
        if g.job_digest == JOB_B:
            swapped = swap_digests(g, ref, w)
            if swapped is not None:
                g, ref, w = swapped
                flip = not flip
        key = self._key(g, ref, w, t)
        if key in self.seen:
            return
        self.seen.add(key)
        self.nodes.append((g, ref, w, t, parent, label, flip))
        index = len(self.nodes) - 1
        self.queue.append(index)
        self.states_seen.add(g.state)
        if self.progress is not None and index % 50_000 == 0:
            self.progress(self)
        try:
            d = g.deadline()
        except Exception as exc:  # any exception here is a finding
            self._note(self.errors, f"deadline() raised {type(exc).__name__}: {exc}", index)
            return
        if d is not None and not (isinstance(d, float) and math.isfinite(d)):
            self._violation("P12", f"deadline() returned {d!r} in {g.state.name}", index)

    # the search

    def run(self) -> Explorer:
        self._push(Gate(self.cfg), Ref(), Watch(), 0, -1, "start")
        while self.queue:
            i = self.queue.popleft()
            g, ref, w, t, parent, label, flip = self.nodes[i]
            self.nodes[i] = (None, None, None, t, parent, label, flip)
            for move in self.moves:
                if self.skip is not None and self.skip(move, w):
                    continue
                self._step(i, g, ref, w, t, move)
            # Time passes with no call into the gate. Nothing in the gate is mutated, so
            # the waiting configuration can share it.
            self.transitions += 1
            self._push(g, ref, w, t + 1, i, f"wait {Q} s")
            if len(self.nodes) > self.limit:
                raise AssertionError(f"more than {self.limit} configurations: no fixed point")
        return self

    def _step(self, i: int, g: Gate, ref: Ref | None, w: Watch, t: int, move: Move) -> None:
        s = self.steps
        label = self._label(i, f"t={t * Q:4.1f}s {move.label}")
        before = (g.state, g.fault_kind, g.job_digest)
        if move.redeem is not None:
            args = redeem_args(move.redeem, w, before[2], t)
            if args is None:
                return
            self.transitions += 1
            g2 = clone(g)
            permit, digest = args
            try:
                ok = g2.redeem(permit, digest, at(t))
            except Exception as exc:
                self._note(self.errors, f"redeem raised {type(exc).__name__}: {exc}", i, label)
                return
            after = (g2.state, g2.fault_kind, g2.job_digest)
            w2, bad = watch_redeem(w, move.redeem, permit, digest, ok, before, after, t, s)
            if ok is True:
                self.redeemed += 1
            if self.forbidden is not None:
                msg = self.forbidden(after[0], (), ok is True)
                if msg:
                    bad.append(("restricted", msg))
            ref2 = self._follow_redeem(ref, permit, digest, t, ok, i, label, move)
        else:
            ev = move.make(at(t))
            self.transitions += 1
            g2 = clone(g)
            try:
                actions = tuple(g2.handle(ev))
            except Exception as exc:
                summary = f"handle({move.label}) in {before[0].name} raised {exc!r}"
                self._note(self.errors, summary, i, label)
                return
            after = (g2.state, g2.fault_kind, g2.job_digest)
            w2, bad = watch_event(w, ev, before, after, actions, t, s)
            if self.skip is not None and move.pedal is K.HOLD:
                w2.held = True  # a fresh copy: watch_event never returns w itself
            self.start_engraves += sum(isinstance(a, StartEngrave) for a in actions)
            late = w.tick_t is not None and t - w.tick_t > s.tick_gap
            late = late or (isinstance(ev, Tick) and ev.stalled is True)  # ruling 7
            if isinstance(ev, Tick) and before[0] in EMITTING and late:
                self.stalls_while_emitting[before[0]] += 1
            if before[0] is RELEASING and move.pedal is K.UP and w.hold_t is not None:
                age = t - w.hold_t
                if age < s.release_window:
                    self.releases["in time"] += 1
                elif age == s.release_window:
                    self.releases["at the end"] += 1
                else:
                    self.releases["after the window"] += 1
            if self.forbidden is not None:
                msg = self.forbidden(after[0], actions, False)
                if msg:
                    bad.append(("restricted", msg))
            ref2 = self._follow_event(ref, ev, t, after, actions, i, label, move)
        for prop, summary in bad:
            self._violation(prop, summary, i, label)
        if move.label == "Shutdown":
            self._probe_after_shutdown(i, g2, w2, t, label)
            return
        self._push(g2, ref2, w2, t, i, label)

    def _probe_after_shutdown(self, i: int, g: Gate, w: Watch, t: int, label: str) -> None:
        """Try every event that could matter, once, on the gate after a Shutdown. A closed
        gate does not care when, so the probe is made at the Shutdown's own time."""
        self.shutdowns_probed += 1
        fields = dict(g.__dict__)
        before = (g.state, g.fault_kind, g.job_digest)
        for move in self.probes:
            plabel = self._label(i, f"t={t * Q:4.1f}s {move.label}")
            g2 = clone(g)
            actions: tuple[object, ...] = ()
            ok: object = False
            try:
                if move.redeem is not None:
                    args = redeem_args(move.redeem, w, before[2], t)
                    if args is None:
                        continue
                    ok = g2.redeem(args[0], args[1], at(t))
                else:
                    actions = tuple(g2.handle(move.make(at(t))))
            except Exception as exc:
                self._note(self.errors, f"after Shutdown, {move.label} raised {exc!r}", i, label)
                continue
            self.transitions += 1
            st2 = g2.state
            if ok is True:
                self._violation("P11", "a permit was redeemed after Shutdown", i, label, plabel)
            for a in actions:
                if isinstance(a, (StartPreview, StartEngrave, RequestJournal)):
                    summary = f"{type(a).__name__} after Shutdown"
                    self._violation("P11", summary, i, label, plabel)
            if RANK.get(st2, 0) > RANK.get(before[0], 0):
                summary = f"after Shutdown, {before[0].name} -> {st2.name} on {move.label}"
                self._violation("P11", summary, i, label, plabel)
            if move.label == "Detached" and st2 is not OFFLINE:
                summary = f"after Shutdown, Detached left the gate in {st2.name}"
                self._violation("P9", summary, i, label, plabel)
            # Corrected by the fixer (D2): row 1, which P9 above enforces, makes Detached
            # change a shut-down gate (to OFFLINE). That one change is allowed; the gate it
            # leaves is probed once more and must then refuse everything.
            if move.label == "Detached" and st2 is OFFLINE:
                self._probe_offline_after_shutdown(i, g2, w, t, label)
            elif g2.__dict__ != fields:
                summary = f"after Shutdown the gate still changes on {move.label}"
                self._note(self.errors, summary + ": the search must go past Shutdown", i, label)

    def _probe_offline_after_shutdown(self, i: int, g: Gate, w: Watch, t: int, label: str) -> None:
        """The shut-down gate after Detached: every probe must leave it exactly as it is,
        and nothing may move toward emission."""
        fields = dict(g.__dict__)
        for move in self.probes:
            g2 = clone(g)
            actions: tuple[object, ...] = ()
            ok: object = False
            if move.redeem is not None:
                args = redeem_args(move.redeem, w, None, t)
                if args is None:
                    continue
                ok = g2.redeem(args[0], args[1], at(t))
            else:
                actions = tuple(g2.handle(move.make(at(t))))
            self.transitions += 1
            plabel = self._label(i, f"t={t * Q:4.1f}s Detached, then {move.label}")
            onward = (StartPreview, StartEngrave, RequestJournal)
            if ok is True or any(isinstance(a, onward) for a in actions):
                summary = "something moved toward emission after Shutdown"
                self._violation("P11", summary, i, label, plabel)
            if g2.__dict__ != fields:
                summary = f"after Shutdown and Detached the gate still changes on {move.label}"
                self._note(self.errors, summary + ": the search must go past Shutdown", i, label)

    def _follow_event(
        self,
        ref: Ref | None,
        ev: object,
        t: int,
        after: State3,
        actions: tuple[object, ...],
        i: int,
        label: str,
        move: Move,
    ) -> Ref | None:
        if ref is None:
            return None
        opts = table(ref, ev, t, self.steps)
        sig = signature(actions)
        for o in opts:
            r = o.ref
            if r.state is not after[0] or o.sig != sig:
                continue
            if r.state is FAULT and r.fault != after[1]:
                continue
            if r.state in LIVE5 and r.digest != after[2]:
                continue
            if o.question:
                answers = self.choices.setdefault(o.question, {})
                self._note(answers, o.choice, i, label)
            starts = [a for a in actions if isinstance(a, StartEngrave)]
            if starts:
                r = r.copy()
                r.permit_nonce = starts[0].permit.nonce
            return r
        expected = " or ".join(f"{o.ref.text()} {sig_text(o.sig)}" for o in opts)
        got = after[0].name + (f"({after[1]})" if after[1] else "")
        summary = f"{ref.text()} + {move.label}: table {expected}; gate {got} {sig_text(sig)}"
        self._note(self.mismatches, summary, i, label)
        return None

    def _follow_redeem(
        self,
        ref: Ref | None,
        permit: Permit,
        digest: str,
        t: int,
        ok: object,
        i: int,
        label: str,
        move: Move,
    ) -> Ref | None:
        if ref is None:
            return None
        opts = table_redeem(ref, permit, digest, t, self.steps)
        for o in opts:
            if o.ok is ok:
                if o.question:
                    self._note(self.choices.setdefault(o.question, {}), o.choice, i, label)
                return o.ref
        expected = " or ".join(str(o.ok) for o in opts)
        summary = f"{ref.text()} + {move.label}: table {expected}; gate {ok!r}"
        self._note(self.mismatches, summary, i, label)
        return None

    # reporting

    def summary(self, title: str) -> str:
        lines = [
            f"[{title}] {len(self.nodes)} configurations, {self.transitions} transitions "
            f"({self.shutdowns_probed} gates probed after Shutdown); states reached: "
            f"{sorted(st.name for st in self.states_seen)}; StartEngrave returned "
            f"{self.start_engraves} times; redeem succeeded {self.redeemed} times",
        ]
        for prop in sorted(self.violations):
            lines.append(f"  VIOLATED {prop}:")
            lines.append(explain(self.violations[prop], limit=6, indent="    "))
        if self.errors:
            lines.append("  EXCEPTIONS AND SURPRISES:")
            lines.append(explain(self.errors, limit=6, indent="    "))
        if self.mismatches:
            lines.append(f"  CONFORMANCE MISMATCHES ({len(self.mismatches)} kinds):")
            lines.append(explain(self.mismatches, limit=40, indent="    "))
        if self.choices:
            lines.append("  OPEN QUESTIONS IN THE TABLE, AND WHAT THE CODE DID:")
            for question, answers in sorted(self.choices.items()):
                lines.append(f"    - {question}:")
                for choice, (count, path) in sorted(answers.items()):
                    lines.append(f"        {choice} ({count}x), e.g. {' ; '.join(path[-4:])}")
        return "\n".join(lines)


def explain(found: dict[str, list[object]], *, limit: int = 5, indent: str = "") -> str:
    out = []
    for summary, (count, path) in sorted(found.items(), key=lambda kv: len(kv[1][1]))[:limit]:
        steps = f"\n{indent}      ".join(path)
        out.append(f"{indent}{summary} ({count}x). Shortest:\n{indent}      {steps}")
    if len(found) > limit:
        out.append(f"{indent}... and {len(found) - limit} more kinds")
    return "\n".join(out)


# ------------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def full_search() -> Explorer:
    explorer = Explorer(SCALED, ALL_MOVES).run()
    print("\n" + explorer.summary("full alphabet"))
    return explorer


def _no_preview(state: GateState, actions: tuple[object, ...], redeemed: bool) -> str | None:
    if state in LIVE4:
        return f"reached {state.name}"
    for a in actions:
        if isinstance(a, (StartPreview, StartEngrave)):
            return f"returned {type(a).__name__}"
    return "a permit was redeemed" if redeemed else None


def _no_engrave(state: GateState, actions: tuple[object, ...], redeemed: bool) -> str | None:
    if state in EMITTING:
        return f"reached {state.name}"
    if any(isinstance(a, StartEngrave) for a in actions):
        return "returned StartEngrave"
    return "a permit was redeemed" if redeemed else None


@pytest.fixture(scope="module")
def no_pedal_search() -> Explorer:
    moves = tuple(m for m in ALL_MOVES if m.pedal is None)
    explorer = Explorer(SCALED, moves, forbidden=_no_preview).run()
    print("\n" + explorer.summary("no pedal events at all"))
    return explorer


@pytest.fixture(scope="module")
def taps_only_search() -> Explorer:
    moves = tuple(m for m in ALL_MOVES if m.pedal in (None, K.TAP))
    explorer = Explorer(SCALED, moves, forbidden=_no_engrave).run()
    print("\n" + explorer.summary("TAP the only pedal event"))
    return explorer


@pytest.fixture(scope="module")
def no_tap_search() -> Explorer:
    moves = tuple(m for m in ALL_MOVES if m.pedal is not K.TAP)
    explorer = Explorer(SCALED, moves, forbidden=_no_engrave).run()
    print("\n" + explorer.summary("every pedal event but TAP"))
    return explorer


def _no_release_after_a_hold(move: Move, w: Watch) -> bool:
    return w.held and move.pedal is K.UP


@pytest.fixture(scope="module")
def no_release_search() -> Explorer:
    """Added for the owner's decision of 2026-11-16: the whole alphabet, but once a HOLD
    has been sent the pedal never comes up again (a lasting short, a foot that never lifts)."""
    explorer = Explorer(SCALED, ALL_MOVES, forbidden=_no_engrave, skip=_no_release_after_a_hold)
    explorer.run()
    print("\n" + explorer.summary("no UP after a HOLD"))
    return explorer


def _assert_holds(explorer: Explorer, prop: str) -> None:
    found = explorer.violations.get(prop, {})
    assert not found, f"{prop} violated:\n" + explain(found)


# ----------------------------------------------------------------------- the search tests

pytestmark = pytest.mark.slow


def test_search_reaches_every_state_and_a_redeemed_permit(full_search: Explorer) -> None:
    assert full_search.states_seen == set(GateState)
    assert full_search.start_engraves > 0
    assert full_search.redeemed > 0


def test_no_exceptions_from_handle_redeem_or_deadline(full_search: Explorer) -> None:
    assert not full_search.errors, explain(full_search.errors)


def test_p1_start_engrave_only_at_the_end_of_the_whole_gesture(full_search: Explorer) -> None:
    _assert_holds(full_search, "P1")


def test_p2_events_the_pedal_did_not_cause_never_start_anything(
    no_pedal_search: Explorer,
) -> None:
    assert no_pedal_search.states_seen >= {OFFLINE, IDLE, ARMED, SPENT, FAULT}
    _assert_holds(no_pedal_search, "restricted")


def test_p3_taps_alone_never_fire(taps_only_search: Explorer) -> None:
    assert PREVIEW in taps_only_search.states_seen
    _assert_holds(taps_only_search, "restricted")


def test_p3_a_hold_without_a_tap_never_fires(no_tap_search: Explorer) -> None:
    _assert_holds(no_tap_search, "restricted")


def test_p4_arming_needs_power_on_or_a_local_offer(full_search: Explorer) -> None:
    _assert_holds(full_search, "P4")


def test_p5_the_job_digest_is_fixed_from_arming_to_the_end(full_search: Explorer) -> None:
    _assert_holds(full_search, "P5")


def test_p6_redeem_succeeds_once_for_a_genuine_fresh_permit(full_search: Explorer) -> None:
    _assert_holds(full_search, "P6")


def test_p7_leaving_a_live_state_stops_the_link(full_search: Explorer) -> None:
    _assert_holds(full_search, "P7")


def test_p8_no_start_engrave_during_the_warm_up(full_search: Explorer) -> None:
    _assert_holds(full_search, "P8")


def test_p9_no_dead_ends(full_search: Explorer) -> None:
    _assert_holds(full_search, "P9")


def test_p11_nothing_moves_toward_emission_after_shutdown(full_search: Explorer) -> None:
    assert full_search.shutdowns_probed > 0
    _assert_holds(full_search, "P11")


def test_p12_fault_kind_and_deadline_are_well_formed(full_search: Explorer) -> None:
    _assert_holds(full_search, "P12")


def test_the_gate_follows_the_table_where_the_table_is_clear(full_search: Explorer) -> None:
    assert not full_search.mismatches, explain(full_search.mismatches, limit=40)


def test_p13_no_chunk_can_start_after_a_stall_while_emitting(full_search: Explorer) -> None:
    """Added after review (interlock D1, the designer's ruling 1 of 2026-11-16)."""
    assert full_search.stalls_while_emitting[STARTING] > 0
    assert full_search.stalls_while_emitting[ENGRAVING] > 0
    _assert_holds(full_search, "P13")


def test_p14_only_a_release_inside_the_window_fires(full_search: Explorer) -> None:
    """Added for the owner's decision of 2026-11-16. StartEngrave comes only for the clean
    release, inside the window, of a press whose hold completed (P1 with the window); a
    release after the window yields nothing (P14). The search met releases on every side of
    the window's end."""
    assert RELEASING in full_search.states_seen
    assert all(count > 0 for count in full_search.releases.values()), full_search.releases
    _assert_holds(full_search, "P1")
    _assert_holds(full_search, "P14")


def test_p15_a_pedal_that_never_comes_up_after_the_hold_never_fires(
    no_release_search: Explorer,
) -> None:
    """Added for the owner's decision of 2026-11-16: the case the decision was made for. A
    brief contact (a TAP) and then a lasting one (a clean HOLD) with nobody at the pedal: a
    lasting short never releases, so whatever else happens, nothing fires."""
    assert {PREVIEW, HOLDING, RELEASING} <= no_release_search.states_seen
    assert no_release_search.start_engraves == 0
    assert no_release_search.redeemed == 0
    _assert_holds(no_release_search, "restricted")
    _assert_holds(no_release_search, "P1")
    _assert_holds(no_release_search, "P14")


def test_p3_taps_alone_and_holds_without_a_tap_never_reach_the_release(
    taps_only_search: Explorer, no_tap_search: Explorer
) -> None:
    """Added for the owner's decision of 2026-11-16: neither restricted alphabet reaches
    RELEASING, let alone a permit."""
    assert RELEASING not in taps_only_search.states_seen
    assert RELEASING not in no_tap_search.states_seen
    assert taps_only_search.start_engraves == no_tap_search.start_engraves == 0


# ------------------------------------------- what the search found, as small reproductions


def _send(gate: Gate, ev: object) -> tuple[object, ...]:
    return tuple(gate.handle(ev))


def _gesture_to_permit(gate: Gate, t: float) -> tuple[Permit, float]:
    """From ARMED with the warm-up over: tap, two seconds of preview, press and hold, and
    release. Production numbers. Returns the permit and the time of the release.

    Changed for the owner's decision of 2026-11-16: the HOLD now only asks for the release,
    and the release issues the permit."""

    # Changed for the verifiers' defect D3 of 2026-11-17: a Tick every quarter second, as the
    # laser loop gives one every turn. A release with no Tick in max_tick_gap_s is a stall.
    def ticks(start: float, seconds: float) -> float:
        for k in range(1, round(seconds / 0.25) + 1):
            _send(gate, Tick(at=start + 0.25 * k))
        return start + seconds

    _send(gate, Tick(at=t))
    acts = _send(gate, Pedal(event=PedalEvent(kind=K.TAP, at=t, clean=True)))
    assert StartPreview(job_digest=JOB_A) in acts
    t = ticks(t, 2.0)
    _send(gate, PreviewStatus(at=t, loops=1))
    acts = _send(gate, Pedal(event=PedalEvent(kind=K.DOWN, at=t, clean=True)))
    assert gate.state is HOLDING, acts
    _send(gate, JournalReady(at=t, job_digest=JOB_A))
    t = ticks(t, 2.0)
    _send(gate, PreviewStatus(at=t, loops=5))
    acts = _send(gate, Pedal(event=PedalEvent(kind=K.HOLD, at=t, clean=True)))
    assert gate.state is RELEASING, acts
    assert not any(isinstance(a, StartEngrave) for a in acts)
    t = ticks(t, 0.5)
    _send(gate, PreviewStatus(at=t, loops=6))
    acts = _send(gate, Pedal(event=PedalEvent(kind=K.UP, at=t, clean=True, held_s=2.5)))
    starts = [a.permit for a in acts if isinstance(a, StartEngrave)]
    assert len(starts) == 1, acts
    return starts[0], t


def _armed_after_warm_up() -> Gate:
    gate = Gate(GateConfig())
    _send(gate, Attached(at=T0, fresh=True))
    _send(gate, Offer(at=T0, job_digest=JOB_A, origin="power_on"))
    assert gate.state is ARMED
    return gate


def test_a_withdrawal_while_starting_is_not_lost_when_the_start_is_refused() -> None:
    """Found by the search (P1). Withdraw in STARTING is ignored once the permit has been
    redeemed (or spent by a failed redeem). If the link then refuses the start, row 24 puts
    the gate back in ARMED with the withdrawn job, and a new gesture gets a new permit.

    Corrected by the fixer: this reproduction also asserted that the Withdraw returns
    nothing, which was the defect's mechanism, not the property. The fix takes the second
    way the finding suggests: Withdraw in STARTING always stops the link and spends the
    job, so nothing is left for EngraveRefused to re-arm."""
    gate = _armed_after_warm_up()
    permit, t = _gesture_to_permit(gate, T0 + 60.0)
    assert gate.redeem(permit, JOB_A, t)
    acts = _send(gate, Withdraw(at=t, reason="order cancelled"))
    assert StopLink(reason="withdrawn") in acts
    _send(gate, EngraveRefused(at=t, detail="refused after the check"))
    assert gate.state is not ARMED
    acts = _send(gate, Pedal(event=PedalEvent(kind=K.TAP, at=t, clean=True)))
    assert gate.state is not PREVIEW, f"the withdrawn job is armed again: {acts}"


def test_the_arm_timeout_after_a_refused_start_counts_from_the_hold() -> None:
    """Found by the search (conformance). 'No pedal event for arm_timeout_s': the HOLD that
    issued the permit is a pedal event, but the gate does not count pedal events whose new
    state is STARTING, so after EngraveRefused the timeout runs from the DOWN, 2 s early.

    Changed for the owner's decision of 2026-11-16: the release now issues the permit, so
    the timeout counts from the release, the last pedal event."""
    gate = _armed_after_warm_up()
    _, t = _gesture_to_permit(gate, T0 + 60.0)
    _send(gate, EngraveRefused(at=t, detail="refused"))
    assert gate.state is ARMED
    release = t
    acts = _send(gate, Tick(at=release + 599.0))  # 599 s after the release, 601.5 after DOWN
    assert gate.state is ARMED, acts
    acts = _send(gate, Tick(at=release + 600.0))
    assert gate.state is SPENT, acts


def test_detached_after_shutdown_still_goes_offline() -> None:
    """Found by the search (P9). Row 1: any state, Detached -> OFFLINE. After Shutdown the
    gate ignores every event, Detached included, so it never reaches OFFLINE again."""
    gate = _armed_after_warm_up()
    _send(gate, Shutdown(at=T0 + 1.0))
    acts = _send(gate, Detached(at=T0 + 2.0))
    assert gate.state is OFFLINE, acts


# ------------------------------------------------------------------- P10: the honest path


def _honest_path(cfg: GateConfig) -> list[str]:
    """One job, as a person at the machine works it, with every event at the current time."""
    gate = Gate(cfg)
    dt = 0.125
    k = 0

    def now() -> float:
        return T0 + k * dt

    def send(ev: object) -> tuple[object, ...]:
        return tuple(gate.handle(ev))

    def wait(seconds: float, *, status: int | None = None) -> None:
        nonlocal k
        end = now() + seconds
        while now() < end:
            k += 1
            if status is not None:
                send(PreviewStatus(at=now(), loops=status))
            send(Tick(at=now()))

    send(Attached(at=now(), fresh=True))
    assert gate.state is IDLE
    k += 1
    send(Offer(at=now(), job_digest=JOB_A, origin="power_on"))
    assert gate.state is ARMED
    wait(cfg.warmup_s)
    assert gate.state is ARMED
    acts = send(Pedal(event=PedalEvent(kind=K.TAP, at=now(), clean=True)))
    assert gate.state is PREVIEW
    assert StartPreview(job_digest=JOB_A) in acts
    wait(cfg.min_preview_s, status=1)
    acts = send(Pedal(event=PedalEvent(kind=K.DOWN, at=now(), clean=True)))
    assert gate.state is HOLDING, acts
    assert RequestJournal(job_digest=JOB_A) in acts
    send(JournalReady(at=now(), job_digest=JOB_A))
    wait(2.0, status=2)
    assert gate.state is HOLDING
    # Changed for the owner's decision of 2026-11-16: the completed hold asks for the
    # release, and the release, inside the window, issues the permit.
    acts = send(Pedal(event=PedalEvent(kind=K.HOLD, at=now(), clean=True)))
    assert gate.state is RELEASING, acts
    assert not any(isinstance(a, StartEngrave) for a in acts)
    wait(cfg.release_window_s / 2, status=3)
    acts = send(Pedal(event=PedalEvent(kind=K.UP, at=now(), clean=True, held_s=2.1)))
    starts = [a for a in acts if isinstance(a, StartEngrave)]
    assert len(starts) == 1, acts
    assert gate.state is STARTING
    assert gate.redeem(starts[0].permit, JOB_A, now())
    send(EngraveStarted(at=now()))
    assert gate.state is ENGRAVING
    k += 1
    acts = send(EngraveFinished(at=now()))
    assert gate.state is SPENT
    return [a.kind for a in acts if isinstance(a, Report)]


def test_p10_honest_path_with_the_production_numbers() -> None:
    assert _honest_path(GateConfig()) == ["done"]


def test_p10_honest_path_with_the_scaled_numbers() -> None:
    assert _honest_path(SCALED.config()) == ["done"]


class LaserLoop:
    """The laser thread of contracts/station.md, cut down to what the gate sees: each
    iteration reads the pedal, feeds the monitor, sends its events to the gate, then Tick,
    then PreviewStatus while previewing. The supervisor answers RequestJournal at once and
    the link redeems the permit at once. The monitor is reset when the gate is armed (ARMED
    entered from IDLE or SPENT). The pedal word and the monitor are the real ones.

    Changed after review (interlock D1 and D3, the designer's rulings 1 and 4 of
    2026-11-16): the Tick now comes before the link's reports, and the monitor is no longer
    reset on every return to ARMED, as the laser loop now does."""

    PEDAL = PedalConfig(bit=15, pressed_level=0, idle_word=0xFFFA)
    UP_WORD, DOWN_WORD = 0xFFFA, 0xFFFA & ~(1 << 15)

    def __init__(self, cfg: GateConfig, t0: float) -> None:
        self.gate = Gate(cfg)
        self.monitor = PedalMonitor(self.PEDAL)
        self.t0 = t0
        self.log: list[str] = []
        self.previewing_since: float | None = None
        self.engraving = False
        self.starts = 0
        self.redeemed = 0

    def _act(self, actions: tuple[object, ...], now: float) -> None:
        for a in actions:
            self.log.append(f"{now - self.t0:8.3f} {type(a).__name__} {getattr(a, 'kind', '')}")
            if isinstance(a, StartPreview):
                self.previewing_since = now
            elif isinstance(a, StopLink):
                self.previewing_since = None
            elif isinstance(a, RequestJournal):
                self.send(JournalReady(at=now, job_digest=a.job_digest), now)
            elif isinstance(a, StartEngrave):
                self.starts += 1
                self.previewing_since = None
                ok = self.gate.redeem(a.permit, JOB_A, now)
                self.redeemed += ok
                self.log.append(f"{now - self.t0:8.3f} redeem {ok}")
                self.engraving = ok
                answer = EngraveStarted(at=now) if ok else EngraveRefused(at=now, detail="no")
                self.send(answer, now)

    def send(self, ev: object, now: float) -> None:
        state = self.gate.state
        self._act(tuple(self.gate.handle(ev)), now)
        if self.gate.state is ARMED and state in (IDLE, SPENT):
            self.monitor.reset(now)

    def iterate(self, now: float, pressed: bool, *, finish: bool = False) -> None:
        level = level_of(self.DOWN_WORD if pressed else self.UP_WORD, self.PEDAL)
        for pe in self.monitor.sample(level, now):
            self.log.append(f"{now - self.t0:8.3f} pedal {pe.kind.name} clean={pe.clean}")
            self.send(Pedal(event=pe), now)
        # The Tick before what the link reports, as the laser loop now does (changed after
        # review: interlock D1, the designer's ruling 1 of 2026-11-16).
        self.send(Tick(at=now), now)
        if self.previewing_since is not None:
            loops = int((now - self.previewing_since) / 0.5)  # one outline every 0.5 s
            self.send(PreviewStatus(at=now, loops=loops), now)
        if self.engraving and finish:
            self.engraving = False
            self.send(EngraveFinished(at=now), now)

    def trace(self) -> str:
        return "\n".join(self.log)


def test_p10_honest_path_through_the_real_pedal_monitor() -> None:
    """Production numbers, a steady 10 ms loop, one tap and one hold."""
    loop = LaserLoop(GateConfig(), T0)
    tap, hold, finish_ms = (61_000, 61_200), (64_000, 66_600), 70_000
    for ms in range(0, 72_000, 10):
        now = T0 + ms / 1000
        if ms == 0:
            loop.send(Attached(at=now, fresh=True), now)
            loop.monitor.reset(now)
        if ms == 100:
            loop.send(Offer(at=now, job_digest=JOB_A, origin="power_on"), now)
        pressed = tap[0] <= ms < tap[1] or hold[0] <= ms < hold[1]
        loop.iterate(now, pressed, finish=ms >= finish_ms)
    assert loop.redeemed == 1, loop.trace()
    assert loop.gate.state is SPENT, loop.trace()
    assert "Report done" in loop.trace()


def test_p10_every_normal_foot_engraves_on_a_jittery_loop() -> None:
    """The gestures must work every time. 300 seeded runs of the production gate (the
    warm-up shortened to 1 s so that the runs are short) behind the real monitor: a loop
    period drawn per iteration from 8 to 35 ms, 3 to 8 ms of contact bounce on every edge, a
    tap of 120 to 600 ms, a wait of 2.2 to 6 s with the preview on, a hold of 2.2 to 4 s.
    Each run must engrave exactly once and end in SPENT.

    Corrected by the fixer, two numbers. (1) Taps start at 120 ms, not 80: on a loop as
    slow as 35 ms an 80 ms tap can show as two readings 8 ms apart, which is also what a
    10 ms spike shows, and the fix for PED-1 refuses both (80 ms taps on the 10 ms loop the
    station runs are recognised every time; see the pedal tests). (2) The wait is now
    counted, as this docstring says, with the preview on: the red dot comes on once the
    pedal has stayed up TAP_QUIET_S after the release (fix for PED-1), which is up to
    TAP_QUIET_S plus the bounce and two loop periods after the foot lifts."""
    cfg = dataclasses.replace(GateConfig(), warmup_s=1.0)
    dot_on = TAP_QUIET_S + 0.008 + 2 * 0.035  # from the release to the red dot, at worst
    failures = []
    for seed in range(300):
        rng = random.Random(seed)
        tap_down = 1.6 + rng.uniform(0.0, 0.5)
        tap_up = tap_down + rng.uniform(0.12, 0.6)
        hold_down = tap_up + dot_on + rng.uniform(2.2, 6.0)
        hold_up = hold_down + rng.uniform(2.2, 4.0)
        bounce = [(e, rng.uniform(0.003, 0.008)) for e in (tap_down, tap_up, hold_down, hold_up)]

        def pressed(x: float, *, tap_down=tap_down, tap_up=tap_up, hold_down=hold_down,
                    hold_up=hold_up, bounce=bounce) -> bool:  # fmt: skip
            down = tap_down <= x < tap_up or hold_down <= x < hold_up
            for edge, length in bounce:
                if edge <= x < edge + length and int((x - edge) * 1000) % 2 == 1:
                    down = not down  # the contact chatters for a few milliseconds
            return down

        loop = LaserLoop(cfg, T0)
        loop.send(Attached(at=T0, fresh=True), T0)
        loop.monitor.reset(T0)
        loop.send(Offer(at=T0, job_digest=JOB_A, origin="power_on"), T0)
        x = 0.0
        while x < hold_up + 1.5:
            x += rng.uniform(0.008, 0.035)
            loop.iterate(T0 + x, pressed(x), finish=x >= hold_up + 1.0)
        if loop.starts != 1 or loop.redeemed != 1 or loop.gate.state is not SPENT:
            failures.append(f"seed {seed}: {loop.starts} starts, {loop.redeemed} redeemed\n")
            failures.append(loop.trace())
    assert not failures, "\n".join(failures[:2])
