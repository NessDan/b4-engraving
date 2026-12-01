"""The pedal gate: every row of the contract's table, everything the table does not
list, and an exhaustive search of the real ``Gate.handle``.
Contract: docs/superpowers/specs/contracts/interlock.md, tests 4, 5 and the gate half
of test 7.
"""

from __future__ import annotations

import functools
import math
from collections import deque
from collections.abc import Callable
from dataclasses import fields, replace
from typing import NamedTuple

import pytest

from laserstation.errors import ConfigError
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
    check_hardware_limits,
    check_release_window,
)
from laserstation.interlock.pedal import (
    Level,
    PedalConfig,
    PedalEvent,
    PedalEventKind,
    PedalMonitor,
)
from laserstation.model import Permit

S = GateState
K = PedalEventKind
JOB_A = "a" * 64
JOB_B = "b" * 64
CFG = GateConfig()

POWER_CYCLE = "Switch the laser off and on to arm this job."
# The owner's decision of 2026-11-16: the laser fires on the release after a completed
# two-second hold, not on the hold itself. These are the gate's sentences for it.
LIFT = (Report("hold_completed", "Lift your foot to engrave."),)
HELD_TOO_LONG = (
    "The pedal was held too long, so nothing was engraved: lift your foot, then hold it again."
)
STALLED_DURING_HOLD = (
    "The station stalled during the hold, so nothing was engraved: tap, then hold again."
)
STALLED_WHILE_ENGRAVING = "The station stalled while engraving."
# The owner's ruling 9 of 2026-11-16, built on the designer's recommendation: a job that
# cannot be stopped by the pedal must not keep running.
PEDAL_UNREADABLE = "The pedal could not be read while engraving."
# The verifiers' start attack D6 of 2026-11-17: a hold that can no longer complete.
HOLD_BROKEN = (
    "The pedal reading broke during the hold, so nothing was engraved: lift your foot, then "
    "hold again."
)
# The verifiers' defect D2 of 2026-11-17: the pedal read too slowly during the hold.
PEDAL_SLOW_IN_HOLD = (
    "The pedal could not be read reliably during the hold, so nothing was engraved: "
    "tap, then hold again."
)


class Rig:
    """A gate, a clock in whole milliseconds, and the shortest honest way into each state."""

    def __init__(self, cfg: GateConfig = CFG) -> None:
        self.gate = Gate(cfg)
        self._ms = 100_000
        self.permit: Permit | None = None

    @property
    def now(self) -> float:
        return self._ms / 1000.0

    def wait(self, seconds: float) -> None:
        """Let time pass with nothing happening, not even a tick."""
        self._ms += round(seconds * 1000)

    def send(self, event_type, **fields):
        return self.gate.handle(event_type(at=self.now, **fields))

    def pedal(self, kind: PedalEventKind, clean: bool = False, at: float | None = None):
        when = self.now if at is None else at
        return self.gate.handle(Pedal(PedalEvent(kind, when, clean=clean)))

    def run(self, seconds: float, loops: int | None = None) -> list:
        """Let time pass the way the laser thread does: a tick every 100 ms, and with
        `loops` given also a preview status. Returns every action that came out."""
        out: list = []
        for _ in range(round(seconds * 10)):
            self.wait(0.1)
            out.extend(self.send(Tick))
            if loops is not None:
                out.extend(self.send(PreviewStatus, loops=loops))
        return out

    # The path of an ordinary job, one state at a time.

    def to_idle(self) -> Rig:
        assert self.send(Attached, fresh=True) == (Report("attached"),)
        return self

    def to_armed(self) -> Rig:
        self.to_idle()
        assert self.send(Offer, job_digest=JOB_A, origin="power_on") == (Report("armed"),)
        return self

    def to_preview(self) -> Rig:
        self.to_armed()
        assert self.run(61.0) == []  # past the warm-up
        assert self.pedal(K.TAP, clean=True) == (StartPreview(JOB_A), Report("preview_on"))
        return self

    def to_holding(self) -> Rig:
        self.to_preview()
        assert self.run(2.5, loops=1) == []
        assert self.pedal(K.DOWN, clean=True) == (RequestJournal(JOB_A), Report("hold_started"))
        return self

    def to_releasing(self) -> Rig:
        """The hold has completed and no permit is out (the owner's decision of
        2026-11-16: the laser fires on the release, not on the hold)."""
        self.to_holding()
        assert self.send(JournalReady, job_digest=JOB_A) == ()
        assert self.run(2.0, loops=2) == []
        assert self.pedal(K.HOLD, clean=True) == LIFT
        return self

    def to_starting(self) -> Rig:
        # Changed for the owner's decision of 2026-11-16: STARTING is entered by the clean
        # release, within the release window, of the press whose hold completed.
        self.to_releasing()
        assert self.run(0.3, loops=3) == []
        start, report = self.pedal(K.UP, clean=True)
        assert report == Report("permit_issued")
        self.permit = start.permit
        return self

    def to_engraving(self) -> Rig:
        self.to_starting()
        assert self.gate.redeem(self.permit, JOB_A, self.now) is True
        assert self.send(EngraveStarted) == (Report("engrave_started"),)
        return self

    def to_spent(self) -> Rig:
        self.to_engraving()
        self.run(5.0)
        assert self.send(EngraveFinished) == (Report("done"),)
        return self

    def to_fault_pedal(self) -> Rig:
        self.to_armed()
        self.pedal(K.STUCK)
        return self

    def to_fault_link(self) -> Rig:
        self.to_idle()
        self.send(LinkFault, detail="no reply")
        return self


RIGS = {
    "offline": Rig,
    "idle": lambda: Rig().to_idle(),
    "armed": lambda: Rig().to_armed(),
    "preview": lambda: Rig().to_preview(),
    "holding": lambda: Rig().to_holding(),
    "releasing": lambda: Rig().to_releasing(),
    "starting": lambda: Rig().to_starting(),
    "engraving": lambda: Rig().to_engraving(),
    "spent": lambda: Rig().to_spent(),
    "fault_pedal": lambda: Rig().to_fault_pedal(),
    "fault_link": lambda: Rig().to_fault_link(),
}
STATE_OF = {
    "offline": S.OFFLINE,
    "idle": S.IDLE,
    "armed": S.ARMED,
    "preview": S.PREVIEW,
    "holding": S.HOLDING,
    "releasing": S.RELEASING,
    "starting": S.STARTING,
    "engraving": S.ENGRAVING,
    "spent": S.SPENT,
    "fault_pedal": S.FAULT,
    "fault_link": S.FAULT,
}
EMITTING = ("starting", "engraving")


def test_the_rigs_reach_the_states_they_are_named_for():
    for name, make in RIGS.items():
        rig = make()
        assert rig.gate.state is STATE_OF[name], name
    assert RIGS["fault_pedal"]().gate.fault_kind == "pedal"
    assert RIGS["fault_link"]().gate.fault_kind == "link"
    assert RIGS["armed"]().gate.fault_kind is None


def test_a_new_gate_is_offline_with_no_job():
    gate = Gate(CFG)
    assert gate.state is S.OFFLINE
    assert gate.job_digest is None
    assert gate.fault_kind is None
    assert gate.deadline() is None


# ------------------------------------------------------- the table, row by row (test 4)


@pytest.mark.parametrize("name", RIGS)
def test_row_01_detached_from_any_state_goes_offline(name):
    rig = RIGS[name]()
    actions = rig.send(Detached)
    assert rig.gate.state is S.OFFLINE
    assert rig.gate.job_digest is None
    expected = [Report("detached")]
    if name in EMITTING:
        expected.append(Report("interrupted", "The laser lost power or USB while engraving."))
    assert actions == tuple(expected)


@pytest.mark.parametrize("name", [n for n in RIGS if n != "offline"])
def test_row_02_link_fault_from_any_state_but_offline_is_a_link_fault(name):
    rig = RIGS[name]()
    actions = rig.send(LinkFault, detail="write failed")
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "link"
    assert rig.gate.job_digest is None
    expected = [StopLink("link fault"), Report("fault", "write failed")]
    if name in EMITTING:
        expected.append(Report("interrupted", "The link to the laser failed while engraving."))
    assert actions == tuple(expected)


def test_row_02_link_fault_while_offline_does_nothing():
    rig = Rig()
    assert rig.send(LinkFault, detail="write failed") == ()
    assert rig.gate.state is S.OFFLINE


@pytest.mark.parametrize("name", RIGS)
def test_row_03_shutdown_stops_the_link_and_leaves_the_state(name):
    rig = RIGS[name]()
    actions = rig.send(Shutdown)
    assert rig.gate.state is STATE_OF[name]
    expected = [StopLink("shutdown")]
    if name in EMITTING:
        expected.append(Report("interrupted", "The station shut down while engraving."))
    assert actions == tuple(expected)


def test_row_04_a_fresh_attach_goes_idle():
    rig = Rig()
    assert rig.send(Attached, fresh=True) == (Report("attached"),)
    assert rig.gate.state is S.IDLE


def test_row_05_an_attach_that_is_not_fresh_goes_spent():
    rig = Rig()
    actions = rig.send(Attached, fresh=False)
    assert actions == (Report("attached", "Switch the laser off and on to arm a job."),)
    assert rig.gate.state is S.SPENT
    assert rig.send(Offer, job_digest=JOB_A, origin="power_on") == (
        Report("offer_refused", POWER_CYCLE),
    )
    assert rig.gate.state is S.SPENT


def test_row_06_a_power_on_offer_inside_the_arm_window_arms():
    rig = Rig().to_idle()
    rig.run(29.9)
    assert rig.send(Offer, job_digest=JOB_A, origin="power_on") == (Report("armed"),)
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_A


def test_row_06_a_power_on_offer_at_the_end_of_the_arm_window_does_not_arm():
    rig = Rig().to_idle()
    rig.wait(30.0)  # no tick has closed the window yet
    actions = rig.send(Offer, job_digest=JOB_A, origin="power_on")
    assert actions == (Report("offer_refused", POWER_CYCLE),)
    assert rig.gate.state is S.IDLE
    assert rig.gate.job_digest is None


def test_row_07_a_tick_after_the_arm_window_goes_spent():
    rig = Rig().to_idle()
    assert rig.run(29.9) == []
    assert rig.gate.state is S.IDLE
    assert rig.run(0.1) == [Report("arm_window_closed")]
    assert rig.gate.state is S.SPENT


def test_row_08_a_local_offer_arms_from_idle_whatever_the_arm_window_says():
    rig = Rig().to_idle()
    rig.wait(45.0)  # no tick has moved the gate on yet
    assert rig.send(Offer, job_digest=JOB_B, origin="local") == (Report("armed", "local"),)
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_B


def test_row_08_a_local_offer_arms_from_spent_when_no_job_has_just_ended():
    rig = Rig()
    rig.send(Attached, fresh=False)
    assert rig.send(Offer, job_digest=JOB_B, origin="local") == (Report("armed", "local"),)
    assert rig.gate.state is S.ARMED


def test_row_08_a_local_offer_is_refused_for_local_rearm_s_after_a_job_ended():
    rig = Rig().to_spent()
    rig.wait(4.0)
    actions = rig.send(Offer, job_digest=JOB_B, origin="local")
    assert actions == (Report("offer_refused", "Wait a few seconds before arming the next job."),)
    assert rig.gate.state is S.SPENT
    rig.wait(1.0)  # 5.0 s after the job ended
    assert rig.send(Offer, job_digest=JOB_B, origin="local") == (Report("armed", "local"),)
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_B


def test_row_09_a_power_on_offer_while_spent_is_refused():
    rig = Rig().to_spent()
    rig.wait(60.0)
    actions = rig.send(Offer, job_digest=JOB_B, origin="power_on")
    assert actions == (Report("offer_refused", POWER_CYCLE),)
    assert rig.gate.state is S.SPENT
    assert rig.gate.job_digest is None


def test_row_10_a_tap_while_armed_starts_the_preview():
    rig = Rig().to_armed()
    assert rig.pedal(K.TAP, clean=True) == (StartPreview(JOB_A), Report("preview_on"))
    assert rig.gate.state is S.PREVIEW


def test_row_11_armed_with_no_pedal_activity_for_arm_timeout_s_goes_spent():
    rig = Rig().to_armed()
    assert rig.run(599.9) == []
    assert rig.gate.state is S.ARMED
    assert rig.run(0.1) == [Report("arm_expired")]
    assert rig.gate.state is S.SPENT
    assert rig.gate.job_digest is None


def test_row_11_pedal_activity_restarts_the_arm_timeout_but_a_lost_reading_does_not():
    rig = Rig().to_armed()
    rig.run(300.0)
    rig.pedal(K.DOWN)
    rig.pedal(K.UP)
    rig.run(200.0)
    rig.pedal(K.LOST)
    assert rig.run(399.9) == []
    assert rig.gate.state is S.ARMED
    assert rig.run(0.1) == [Report("arm_expired")]


def test_row_12_preview_status_is_remembered_and_returns_nothing():
    rig = Rig().to_preview()
    rig.wait(0.1)
    assert rig.send(PreviewStatus, loops=3) == ()
    assert rig.gate.state is S.PREVIEW


def test_row_13_a_tap_while_previewing_switches_the_preview_off():
    rig = Rig().to_preview()
    rig.run(5.0, loops=1)
    assert rig.pedal(K.TAP, clean=True) == (StopLink("preview off"), Report("preview_off"))
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_A


def test_row_14_a_clean_press_after_two_seconds_of_preview_starts_the_hold():
    rig = Rig().to_preview()
    assert rig.run(2.0, loops=1) == []
    assert rig.pedal(K.DOWN, clean=True) == (RequestJournal(JOB_A), Report("hold_started"))
    assert rig.gate.state is S.HOLDING


def test_row_15_a_clean_press_too_soon_after_the_preview_started_is_ignored():
    rig = Rig().to_preview()
    rig.run(1.9, loops=1)
    actions = rig.pedal(K.DOWN, clean=True)
    assert actions == (Report("hold_ignored", "The preview has only just started."),)
    assert rig.gate.state is S.PREVIEW


def test_row_15_a_clean_press_with_no_outline_traced_yet_is_ignored():
    not_traced = (Report("hold_ignored", "The red outline has not been traced yet."),)
    rig = Rig().to_preview()
    rig.run(3.0)  # ticks, but the link never says it is previewing
    assert rig.pedal(K.DOWN, clean=True) == not_traced

    rig = Rig().to_preview()
    rig.run(3.0, loops=0)  # previewing, but not one whole loop done
    assert rig.pedal(K.DOWN, clean=True) == not_traced

    rig = Rig().to_preview()
    rig.run(3.0, loops=1)
    rig.run(0.4)  # the last status is now 0.4 s old
    assert rig.pedal(K.DOWN, clean=True) == not_traced
    assert rig.gate.state is S.PREVIEW


def test_row_15_a_status_exactly_as_old_as_the_limit_still_counts():
    rig = Rig(replace(CFG, preview_status_max_age_s=0.5))
    rig.to_preview()
    rig.run(3.0, loops=1)
    rig.wait(0.5)
    assert rig.pedal(K.DOWN, clean=True) == (RequestJournal(JOB_A), Report("hold_started"))


def test_row_15_a_status_from_an_earlier_preview_does_not_count():
    # Even with a setting that lets a status stay good for seconds.
    rig = Rig(replace(CFG, preview_status_max_age_s=5.0))
    rig.to_preview()
    rig.run(3.0, loops=4)
    rig.pedal(K.TAP, clean=True)  # off
    rig.pedal(K.TAP, clean=True)  # on again: a new preview, nothing traced yet
    assert rig.gate.state is S.PREVIEW
    rig.run(2.0)
    actions = rig.pedal(K.DOWN, clean=True)
    assert actions == (Report("hold_ignored", "The red outline has not been traced yet."),)


def test_row_15_a_clean_press_during_the_warm_up_is_ignored():
    rig = Rig().to_armed()
    rig.run(50.0)
    rig.pedal(K.TAP, clean=True)
    rig.run(9.9, loops=1)  # 59.9 s after the controller appeared
    actions = rig.pedal(K.DOWN, clean=True)
    assert actions == (Report("hold_ignored", "The laser is still warming up."),)
    assert rig.gate.state is S.PREVIEW
    rig.pedal(K.UP)
    rig.run(0.1, loops=1)  # 60.0 s
    assert rig.pedal(K.DOWN, clean=True) == (RequestJournal(JOB_A), Report("hold_started"))


def test_row_15_a_press_that_is_not_clean_does_nothing_at_all():
    rig = Rig().to_preview()
    rig.run(3.0, loops=1)
    assert rig.pedal(K.DOWN, clean=False) == ()
    assert rig.gate.state is S.PREVIEW


def test_row_16_the_preview_times_out_after_preview_timeout_s_without_pedal_activity():
    rig = Rig().to_preview()
    assert rig.run(59.9, loops=1) == []
    assert rig.gate.state is S.PREVIEW
    actions = rig.run(0.1, loops=1)
    assert actions == [StopLink("preview timed out"), Report("preview_off", "timed out")]
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_A


def test_row_16_pedal_activity_restarts_the_preview_timeout():
    rig = Rig().to_preview()
    rig.run(40.0, loops=1)
    rig.pedal(K.DOWN, clean=False)
    rig.pedal(K.UP)
    assert rig.run(59.9, loops=1) == []
    assert rig.gate.state is S.PREVIEW


def test_row_17_journal_ready_for_this_job_is_remembered():
    # Changed for the owner's decision of 2026-11-16: the completed hold only asks for the
    # release; the release is what starts, with the journal's answer remembered from the hold.
    rig = Rig().to_holding()
    assert rig.send(JournalReady, job_digest=JOB_A) == ()
    assert rig.gate.state is S.HOLDING
    rig.run(2.0, loops=1)
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    start, _ = rig.pedal(K.UP, clean=True)
    assert isinstance(start, StartEngrave)


def test_row_17_journal_ready_for_another_job_does_not_count():
    # Changed for the owner's decision of 2026-11-16: the journal is judged at the release.
    rig = Rig().to_holding()
    assert rig.send(JournalReady, job_digest=JOB_B) == ()
    rig.run(2.0, loops=1)
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    assert rig.send(JournalReady, job_digest=JOB_B) == ()  # in RELEASING too
    actions = rig.pedal(K.UP, clean=True)
    assert actions == (Report("hold_cancelled", "The job was not recorded in time."),)
    assert rig.gate.state is S.PREVIEW


def test_row_17_the_journal_may_answer_after_the_hold_has_completed():
    # Added for the owner's decision of 2026-11-16: "judged at the release".
    rig = Rig().to_holding()
    rig.run(2.0, loops=1)
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    rig.run(0.5, loops=2)
    assert rig.send(JournalReady, job_digest=JOB_A) == ()
    assert rig.gate.state is S.RELEASING
    start, report = rig.pedal(K.UP, clean=True)
    assert isinstance(start, StartEngrave)
    assert report == Report("permit_issued")


@pytest.mark.parametrize("name", ["holding", "releasing"])
def test_row_18_journal_failed_cancels_the_hold_and_the_preview_carries_on(name):
    rig = RIGS[name]()
    actions = rig.send(JournalFailed)
    assert actions == (Report("hold_cancelled", "The job could not be recorded."),)
    assert rig.gate.state is S.PREVIEW
    if name == "releasing":  # a JournalReady before the failure no longer counts
        assert rig.send(JournalReady, job_digest=JOB_A) == ()
        assert rig.pedal(K.UP, clean=True) == ()
        assert rig.gate.state is S.PREVIEW


def test_row_19_preview_status_while_holding_is_remembered():
    # Changed for the owner's decision of 2026-11-16: the status is judged at the release.
    rig = Rig().to_holding()
    rig.send(JournalReady, job_digest=JOB_A)
    rig.run(2.0)  # ticks only: no status for 2 s
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    actions = rig.pedal(K.UP, clean=True)
    assert actions == (Report("hold_cancelled", "The preview stopped."),)
    assert rig.gate.state is S.PREVIEW


def test_row_19_preview_status_while_releasing_is_remembered():
    # Added for the owner's decision of 2026-11-16.
    rig = Rig().to_holding()
    rig.send(JournalReady, job_digest=JOB_A)
    rig.run(2.0)  # ticks only: the status is too old when the hold completes
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    rig.wait(0.1)
    assert rig.send(PreviewStatus, loops=4) == ()
    start, _ = rig.pedal(K.UP, clean=True)
    assert isinstance(start, StartEngrave)


def test_row_20_letting_go_early_cancels_the_hold_and_the_preview_carries_on():
    rig = Rig().to_holding()
    rig.run(1.0, loops=1)
    assert rig.pedal(K.UP) == (Report("hold_cancelled", "released early"),)
    assert rig.gate.state is S.PREVIEW
    assert rig.gate.job_digest == JOB_A


def test_row_21_the_completed_hold_issues_no_permit_and_asks_for_the_release():
    # Changed for the owner's decision of 2026-11-16. This test pinned that the completed
    # hold issued the permit and started the laser. A failing pedal cable can make a brief
    # contact and then a lasting one, which reads as a clean hold with nobody at the pedal;
    # the hold now only enters RELEASING and asks for the foot to lift.
    rig = Rig().to_holding()
    rig.send(JournalReady, job_digest=JOB_A)
    rig.run(2.0, loops=1)
    actions = rig.pedal(K.HOLD, clean=True)
    assert actions == (Report("hold_completed", "Lift your foot to engrave."),)
    assert rig.gate.state is S.RELEASING
    assert not any(isinstance(a, StartEngrave) for a in actions)
    assert rig.gate.job_digest == JOB_A
    forged = Permit(job_digest=JOB_A, issued_at=rig.now, nonce="0" * 32)
    assert rig.gate.redeem(forged, JOB_A, rig.now) is False


def test_row_22a_the_release_inside_the_window_issues_one_permit_and_starts():
    # Added for the owner's decision of 2026-11-16. The permit's age counts from the
    # release: its issued_at is the time the foot came up (the UP's own stamp), which the
    # monitor reports debounce_s later.
    rig = Rig().to_releasing()
    rig.run(1.0, loops=3)
    lifted_at = rig.now - 0.04
    actions = rig.pedal(K.UP, clean=True, at=lifted_at)
    assert rig.gate.state is S.STARTING
    start, report = actions
    assert report == Report("permit_issued")
    assert isinstance(start, StartEngrave)
    assert start.permit.job_digest == JOB_A
    assert start.permit.issued_at == lifted_at
    assert len(start.permit.nonce) == 32
    assert int(start.permit.nonce, 16) >= 0
    assert rig.gate.redeem(start.permit, JOB_A, rig.now) is True


def test_row_22a_the_release_just_inside_the_window_still_engraves():
    rig = Rig().to_releasing()
    rig.run(2.9, loops=3)
    rig.wait(0.099)  # 2.999 s after the hold completed, no tick since 2.9 s
    start, _ = rig.pedal(K.UP, clean=True)
    assert isinstance(start, StartEngrave)
    assert rig.gate.state is S.STARTING


def test_row_22b_a_release_at_the_end_of_the_window_or_later_fires_nothing():
    # Added for the owner's decision of 2026-11-16: the window's end reached counts as
    # passed, as every deadline of the gate does.
    # Changed for the verifiers' defect D3 of 2026-11-17: the release used to come after a
    # silence of the ticks of up to 60 s, which is now a stall (row 22d). The ticks run to
    # 0.1 s before the window ends, so that no tick ends it first; a release later than one
    # tick gap after that is the stall's, and fires nothing either.
    for late in (3.0, 3.001, 3.05):
        rig = Rig().to_releasing()
        rig.run(2.9, loops=3)
        rig.wait(late - 2.9)
        rig.send(PreviewStatus, loops=5)
        actions = rig.pedal(K.UP, clean=True)
        assert actions == (Report("hold_cancelled", HELD_TOO_LONG),), late
        assert rig.gate.state is S.PREVIEW
        assert rig.gate.job_digest == JOB_A
    for late in (4.0, 60.0):
        rig = Rig().to_releasing()
        rig.run(0.1, loops=3)
        rig.wait(late - 0.1)  # no tick
        rig.send(PreviewStatus, loops=5)
        actions = rig.pedal(K.UP, clean=True)
        assert actions == (StopLink("stalled"), Report("preview_off", STALLED_DURING_HOLD)), late
        assert rig.gate.state is S.ARMED
        assert rig.gate.job_digest == JOB_A


def test_row_22b_a_release_that_is_not_clean_fires_nothing():
    rig = Rig().to_releasing()
    rig.run(0.5, loops=3)
    actions = rig.pedal(K.UP, clean=False)
    assert actions == (Report("hold_cancelled", "The press was not a clean one."),)
    assert rig.gate.state is S.PREVIEW


def test_row_22c_the_window_ends_on_a_tick_and_the_red_outline_carries_on():
    # Added for the owner's decision of 2026-11-16: the foot stayed down. He is told he
    # held too long; he lifts and may hold again.
    rig = Rig().to_releasing()
    assert rig.run(2.9, loops=3) == []
    assert rig.gate.state is S.RELEASING
    assert rig.run(0.1, loops=3) == [Report("hold_cancelled", HELD_TOO_LONG)]
    assert rig.gate.state is S.PREVIEW
    assert rig.pedal(K.UP, clean=True) == ()  # the late release does nothing
    rig.run(1.0, loops=4)
    assert rig.pedal(K.DOWN, clean=True) == (RequestJournal(JOB_A), Report("hold_started"))
    rig.send(JournalReady, job_digest=JOB_A)
    rig.run(2.0, loops=5)
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    start, _ = rig.pedal(K.UP, clean=True)
    assert isinstance(start, StartEngrave)


def test_a_completed_hold_never_fires_however_long_the_pedal_stays_down():
    # Added for the owner's decision of 2026-11-16: a lasting short never releases. Ten
    # minutes of ticks and outline reports, with every pedal event but an UP, fire nothing.
    rig = Rig().to_releasing()
    out = rig.run(600.0, loops=3)
    for kind in (K.HOLD, K.DOWN, K.TAP, K.HOLD):
        out.extend(rig.pedal(kind, clean=True))
        out.extend(rig.run(5.0, loops=3))
    assert not any(isinstance(a, StartEngrave) for a in out)
    assert out[0] == Report("hold_cancelled", HELD_TOO_LONG)
    assert rig.gate.state not in (S.STARTING, S.ENGRAVING)


def test_row_22_a_hold_without_the_journal_is_cancelled_at_the_release():
    # Changed for the owner's decision of 2026-11-16: judged at the release.
    rig = Rig().to_holding()
    rig.run(2.0, loops=1)
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    actions = rig.pedal(K.UP, clean=True)
    assert actions == (Report("hold_cancelled", "The job was not recorded in time."),)
    assert rig.gate.state is S.PREVIEW


def test_row_22_a_hold_event_that_is_not_clean_is_cancelled():
    rig = Rig().to_holding()
    rig.send(JournalReady, job_digest=JOB_A)
    rig.run(2.0, loops=1)
    actions = rig.pedal(K.HOLD, clean=False)
    assert actions == (Report("hold_cancelled", "The press was not a clean one."),)
    assert rig.gate.state is S.PREVIEW


def test_row_22_after_a_cancelled_hold_the_next_hold_needs_its_own_journal_answer():
    # Changed for the owner's decision of 2026-11-16: the missing answer is found at the
    # release of the second hold.
    rig = Rig().to_holding()
    rig.send(JournalReady, job_digest=JOB_A)
    rig.run(1.0, loops=1)
    rig.pedal(K.UP)
    rig.run(1.0, loops=1)
    assert rig.pedal(K.DOWN, clean=True) == (RequestJournal(JOB_A), Report("hold_started"))
    rig.run(2.0, loops=1)
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    actions = rig.pedal(K.UP, clean=True)
    assert actions == (Report("hold_cancelled", "The job was not recorded in time."),)

    # And after a hold that ran past the window, the same.
    rig = Rig().to_releasing()
    rig.run(3.0, loops=1)
    assert rig.gate.state is S.PREVIEW
    rig.pedal(K.UP, clean=True)
    rig.run(1.0, loops=1)
    rig.pedal(K.DOWN, clean=True)
    rig.run(2.0, loops=1)
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    actions = rig.pedal(K.UP, clean=True)
    assert actions == (Report("hold_cancelled", "The job was not recorded in time."),)


def test_row_23_engrave_started_goes_engraving():
    rig = Rig().to_starting()
    rig.gate.redeem(rig.permit, JOB_A, rig.now)
    assert rig.send(EngraveStarted) == (Report("engrave_started"),)
    assert rig.gate.state is S.ENGRAVING


def test_row_24_engrave_refused_goes_back_to_armed():
    rig = Rig().to_starting()
    actions = rig.send(EngraveRefused, detail="The job changed.")
    assert actions == (StopLink("start refused"), Report("start_refused", "The job changed."))
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_A


def test_rows_25_to_27_any_press_after_the_release_stops_the_engraving():
    # Changed for the owner's decision of 2026-11-16. This test pinned that a DOWN while the
    # foot was still down from the hold did not stop the engraving. The laser now starts on
    # the release of the hold, so the pedal has come up already: the first press after it,
    # clean or not, stops the laser (row 27). Bounce at the release never reaches the gate
    # as a press: see the monitor's tests of a release with bounce.
    stopped = (StopLink("pedal"), Report("interrupted", "Stopped with the pedal."))

    rig = Rig().to_engraving()
    assert rig.pedal(K.DOWN) == stopped  # row 27, not clean
    assert rig.gate.state is S.SPENT

    rig = Rig().to_engraving()
    assert rig.pedal(K.UP) == ()  # row 26: a second UP changes nothing
    assert rig.pedal(K.DOWN, clean=True) == stopped  # row 27, clean
    assert rig.gate.state is S.SPENT

    rig = Rig().to_starting()
    assert rig.pedal(K.UP) == ()  # row 25
    rig.gate.redeem(rig.permit, JOB_A, rig.now)
    rig.send(EngraveStarted)
    assert rig.pedal(K.DOWN, clean=True) == stopped
    assert rig.gate.state is S.SPENT


def test_row_27_after_a_refused_start_the_next_engraving_needs_its_own_release():
    # Changed for the owner's decision of 2026-11-16. This test pinned that the pedal coming
    # up before a refused start was not counted for the next hold, whose foot was still down
    # when the laser started. Now every start follows its own release: after a refused start
    # nothing fires until a new tap, hold and release, and a press then stops the laser.
    rig = Rig().to_starting()
    rig.send(EngraveRefused, detail="not ready")
    assert rig.gate.state is S.ARMED
    assert rig.pedal(K.UP, clean=True) == ()
    assert rig.pedal(K.HOLD, clean=True) == ()
    rig.pedal(K.TAP, clean=True)
    rig.run(2.5, loops=1)
    rig.pedal(K.DOWN, clean=True)
    rig.send(JournalReady, job_digest=JOB_A)
    rig.run(2.0, loops=1)
    assert rig.pedal(K.HOLD, clean=True) == LIFT
    assert rig.gate.state is S.RELEASING
    start, _ = rig.pedal(K.UP, clean=True)
    assert rig.gate.redeem(start.permit, JOB_A, rig.now) is True
    rig.send(EngraveStarted)
    assert rig.gate.state is S.ENGRAVING
    stopped = (StopLink("pedal"), Report("interrupted", "Stopped with the pedal."))
    assert rig.pedal(K.DOWN) == stopped
    assert rig.gate.state is S.SPENT


@pytest.mark.parametrize("name", ["starting", "engraving"])
@pytest.mark.parametrize("kind", [K.LOST, K.SLOW])
@pytest.mark.parametrize("clean", [False, True])
def test_row_31b_a_pedal_that_cannot_be_read_while_the_laser_may_run_stops_the_job(
    name, kind, clean
):
    # Changed for the owner's ruling 9 of 2026-11-16, built on the designer's recommendation
    # (the owner said to go ahead with what is needed and has not confirmed it in so many
    # words). This was test_row_27_a_lost_reading_while_engraving_changes_nothing_by_itself:
    # a LOST changed nothing, and the next believable DOWN stopped the laser. With every
    # reading slowed past max_sample_gap_s no DOWN was ever believable, so a stop press was
    # never seen and the job ran to its end (the stall confirmation's p_deaf.py). A job that
    # cannot be stopped by the pedal must not keep running: LOST, or SLOW (readings more than
    # debounce_s apart for over half a second), stops it.
    rig = RIGS[name]()
    rig.wait(0.05)  # the ticks are coming: this is the pedal, not a stalled station
    actions = rig.pedal(kind, clean=clean)
    assert actions == (StopLink("pedal unreadable"), Report("interrupted", PEDAL_UNREADABLE))
    assert rig.gate.state is S.SPENT
    assert rig.gate.job_digest is None
    if rig.permit is not None:
        assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False
    # Nothing more happens: a press, a tap, a hold, a tick.
    for later in (K.DOWN, K.UP, K.TAP, K.HOLD, K.LOST, K.SLOW):
        assert rig.pedal(later, clean=True) == ()
    assert rig.run(1.0) == []
    assert rig.gate.state is S.SPENT


@pytest.mark.parametrize("name", ["starting", "engraving"])
def test_row_31b_after_a_silence_the_ticks_call_a_stall_the_sentence_is_the_stalls(name):
    # Added for the owner's ruling 9 of 2026-11-16: the pedal reading lost in a stall
    # longer than max_tick_gap_s reaches the gate before the next Tick (the laser loop feeds
    # the readings first); the job ends as row 33b would end it.
    rig = RIGS[name]()
    rig.wait(0.6)
    actions = rig.pedal(K.LOST)
    assert actions == (StopLink("stalled"), Report("interrupted", STALLED_WHILE_ENGRAVING))
    assert rig.gate.state is S.SPENT


@pytest.mark.parametrize("name", ["armed", "preview", "spent"])
def test_a_slow_pedal_outside_the_laser_running_and_the_hold_changes_nothing(name):
    # Added for the owner's ruling 9 of 2026-11-16: SLOW stops a job; elsewhere the screen
    # says the pedal cannot be read reliably (the laser loop's pedal_read_slowly) and LOST
    # keeps its own rows. Changed for the verifiers' defect D2 of 2026-11-17: HOLDING and
    # RELEASING left out here, see the next test.
    rig = RIGS[name]()
    before = (rig.gate.state, rig.gate.job_digest)
    assert rig.pedal(K.SLOW) == ()
    assert (rig.gate.state, rig.gate.job_digest) == before


@pytest.mark.parametrize("name", ["holding", "releasing"])
@pytest.mark.parametrize("clean", [False, True])
def test_a_slow_pedal_during_the_hold_ends_it_as_a_lost_reading_does(name, clean):
    # Added for the verifiers' defect D2 of 2026-11-17. SLOW in HOLDING or RELEASING was
    # dropped, and the monitor said it once a stretch: a slow stretch that began after the
    # hold ran through the release and the whole engraving (120 of 120 runs fired). Now it
    # ends the hold as LOST does (row 31): the red dot off, ARMED, and a sentence that says
    # what to do. The release that follows fires nothing.
    rig = RIGS[name]()
    rig.wait(0.05)
    actions = rig.pedal(K.SLOW, clean=clean)
    assert actions == (StopLink("pedal read slowly"), Report("preview_off", PEDAL_SLOW_IN_HOLD))
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_A
    assert rig.pedal(K.UP, clean=True) == ()
    assert rig.gate.state is S.ARMED


@pytest.mark.parametrize("clean", [False, True])
def test_a_hold_that_can_no_longer_complete_ends_at_once_and_the_red_dot_carries_on(clean):
    # Added for the verifiers' start attack D6 of 2026-11-17 (probe_keep_holding.py). A break
    # inside the press (a silence over debounce_s, or a reading up) means no HOLD can come.
    # The gate stayed in HOLDING: "Keep holding: 1 s" and the buzzer's ticks until the pedal
    # faulted as stuck at 10 s. Now the monitor's HOLD_LOST ends the hold at once, as a
    # cancelled hold: the red outline carries on, and he lifts and holds again.
    rig = Rig().to_holding()
    rig.run(0.5, loops=2)
    actions = rig.pedal(K.HOLD_LOST, clean=clean)
    assert actions == (Report("hold_cancelled", HOLD_BROKEN),)
    assert rig.gate.state is S.PREVIEW
    assert rig.gate.job_digest == JOB_A
    assert rig.pedal(K.UP, clean=True) == ()  # the late release does nothing
    assert rig.gate.state is S.PREVIEW


@pytest.mark.parametrize("name", ["armed", "preview", "releasing", "starting", "engraving"])
def test_a_lost_hold_outside_the_hold_changes_nothing(name):
    rig = RIGS[name]()
    before = (rig.gate.state, rig.gate.job_digest)
    rig.wait(0.05)
    assert rig.pedal(K.HOLD_LOST, clean=True) == ()
    assert (rig.gate.state, rig.gate.job_digest) == before


def test_a_release_with_no_tick_for_max_tick_gap_s_is_a_stall_and_fires_nothing():
    # Added for the verifiers' defect D3 of 2026-11-17 (model check, repro_gate.py part 2).
    # Row 22a did not look at the gap since the last Tick: a PreviewStatus and then a clean
    # UP 0.6 s after the last Tick gave StartEngrave, and only the next Tick stopped the
    # engraving. Ruling 7 now holds inside the gate: the release is a stall, as row 33 would
    # have said at a Tick, and nothing fires.
    rig = Rig().to_releasing()
    rig.run(0.3, loops=3)
    rig.wait(0.6)
    assert rig.send(PreviewStatus, loops=4) == ()
    actions = rig.pedal(K.UP, clean=True)
    assert actions == (StopLink("stalled"), Report("preview_off", STALLED_DURING_HOLD))
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_A


def test_a_release_with_no_tick_ever_fires_nothing():
    # Added for the verifiers' defect D3 of 2026-11-17: the explorers' shortest trace had no
    # Tick at all (Attached, local Offer, TAP, PreviewStatus, DOWN, JournalReady, HOLD, UP).
    cfg = replace(CFG, warmup_s=0.0)
    gate = Gate(cfg)
    t = 100.0
    gate.handle(Attached(t, fresh=True))
    gate.handle(Offer(t, JOB_A, "local"))
    gate.handle(Pedal(PedalEvent(K.TAP, t, clean=True)))
    t += cfg.min_preview_s
    gate.handle(PreviewStatus(t, 1))
    assert gate.handle(Pedal(PedalEvent(K.DOWN, t, clean=True)))[0] == RequestJournal(JOB_A)
    gate.handle(JournalReady(t, JOB_A))
    t += 2.0
    gate.handle(PreviewStatus(t, 3))
    assert gate.handle(Pedal(PedalEvent(K.HOLD, t, clean=True))) == LIFT
    t += 0.1
    gate.handle(PreviewStatus(t, 3))
    actions = gate.handle(Pedal(PedalEvent(K.UP, t, clean=True)))
    assert not any(isinstance(action, StartEngrave) for action in actions)
    assert gate.state is S.ARMED


@pytest.mark.parametrize(
    ("name", "expected", "state"),
    [
        ("preview", (StopLink("stalled"), Report("preview_off", "The station stalled.")), S.ARMED),
        ("holding", (StopLink("stalled"), Report("preview_off", STALLED_DURING_HOLD)), S.ARMED),
        ("releasing", (StopLink("stalled"), Report("preview_off", STALLED_DURING_HOLD)), S.ARMED),
        (
            "engraving",
            (StopLink("stalled"), Report("interrupted", STALLED_WHILE_ENGRAVING)),
            S.SPENT,
        ),
    ],
)
def test_a_tick_marked_stalled_is_a_stall_whatever_its_time(name, expected, state):
    # Added for the owner's ruling 7 of 2026-11-16: the laser loop marks the Tick after the
    # link caught a stall by its own guard (longer than its limit, shorter than the gate's
    # max_tick_gap_s). The gate's stall rows end the work at once, with their own sentences.
    rig = RIGS[name]()
    rig.wait(0.01)
    assert rig.gate.handle(Tick(rig.now, stalled=True)) == expected
    assert rig.gate.state is state


def test_a_tick_marked_stalled_spends_an_unredeemed_permit_as_row_33c_says():
    rig = Rig().to_starting()
    rig.wait(0.01)
    assert rig.gate.handle(Tick(rig.now, stalled=True)) == ()
    assert rig.gate.state is S.STARTING
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False
    assert rig.send(EngraveRefused, detail="refused") == (
        StopLink("start refused"),
        Report("start_refused", "refused"),
    )
    assert rig.gate.state is S.ARMED

    rig = Rig().to_starting()
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is True
    rig.wait(0.01)
    assert rig.gate.handle(Tick(rig.now, stalled=True)) == (
        StopLink("stalled"),
        Report("interrupted", STALLED_WHILE_ENGRAVING),
    )
    assert rig.gate.state is S.SPENT


@pytest.mark.parametrize("name", ["idle", "armed", "spent", "fault_pedal"])
def test_a_tick_marked_stalled_where_nothing_runs_is_an_ordinary_tick(name):
    one, two = RIGS[name](), RIGS[name]()
    one.wait(0.1)
    two.wait(0.1)
    assert one.gate.handle(Tick(one.now, stalled=True)) == two.gate.handle(Tick(two.now))
    assert one.gate.state is two.gate.state


@pytest.mark.parametrize(
    ("kind", "detail"),
    [(K.STUCK, "The pedal is stuck down."), (K.UNSTABLE, "The pedal signal is unstable.")],
)
def test_row_28_a_stuck_or_unstable_pedal_while_engraving_stops_and_faults(kind, detail):
    rig = Rig().to_engraving()
    actions = rig.pedal(kind)
    assert actions == (
        StopLink("pedal fault"),
        Report("interrupted", "The pedal is stuck down or unstable."),
        Report("fault", detail),
    )
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "pedal"


def test_row_29_engrave_finished_goes_spent():
    rig = Rig().to_engraving()
    assert rig.send(EngraveFinished) == (Report("done"),)
    assert rig.gate.state is S.SPENT
    assert rig.gate.job_digest is None


def test_row_30_a_lost_reading_while_armed_does_nothing():
    rig = Rig().to_armed()
    assert rig.pedal(K.LOST) == ()
    assert rig.gate.state is S.ARMED


@pytest.mark.parametrize("name", ["preview", "holding", "releasing"])
def test_row_31_a_lost_reading_ends_the_preview(name):
    rig = RIGS[name]()
    actions = rig.pedal(K.LOST)
    assert actions == (
        StopLink("pedal lost"),
        Report("preview_off", "The pedal reading was lost."),
    )
    assert rig.gate.state is S.ARMED
    assert rig.gate.job_digest == JOB_A


@pytest.mark.parametrize("name", ["armed", "preview", "holding", "releasing"])
@pytest.mark.parametrize(
    ("kind", "detail"),
    [(K.STUCK, "The pedal is stuck down."), (K.UNSTABLE, "The pedal signal is unstable.")],
)
def test_row_32_a_stuck_or_unstable_pedal_is_a_pedal_fault(name, kind, detail):
    rig = RIGS[name]()
    actions = rig.pedal(kind)
    expected = [Report("fault", detail)]
    if name != "armed":
        expected.insert(0, StopLink("pedal fault"))
    assert actions == tuple(expected)
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "pedal"
    assert rig.gate.job_digest is None


@pytest.mark.parametrize("name", ["preview", "holding", "releasing"])
def test_row_33_a_stalled_station_ends_the_preview(name):
    # Changed for the owner's ruling 7 of 2026-11-16: a stall from the press that began the
    # hold on refuses the start, and the operator is told to tap and hold again. In PREVIEW
    # the sentence is as before.
    rig = RIGS[name]()
    rig.wait(0.5)
    assert rig.send(Tick) == ()  # exactly max_tick_gap_s is not a stall
    rig.wait(0.6)
    actions = rig.send(Tick)
    detail = "The station stalled." if name == "preview" else STALLED_DURING_HOLD
    assert actions == (StopLink("stalled"), Report("preview_off", detail))
    assert rig.gate.state is S.ARMED
    assert rig.pedal(K.UP, clean=True) == ()  # a release after the stall fires nothing


def test_row_33_a_stall_in_releasing_wins_over_the_end_of_the_window():
    rig = Rig().to_releasing()
    rig.wait(3.5)  # the window has ended, and the ticks stopped for longer than 0.5 s
    assert rig.send(Tick) == (StopLink("stalled"), Report("preview_off", STALLED_DURING_HOLD))
    assert rig.gate.state is S.ARMED


def test_row_33_a_long_gap_between_ticks_does_not_matter_while_only_armed():
    rig = Rig().to_armed()
    rig.wait(30.0)
    assert rig.send(Tick) == ()
    assert rig.gate.state is S.ARMED


# Rows added after review (interlock D1, the designer's ruling 1 of 2026-11-16). Row 33
# covered PREVIEW and HOLDING only, so a laser thread that stalled in the middle of an
# engraving carried the job on by itself when it woke, and a stop press made during the
# stall was never seen. The laser loop now gives the gate its Tick before it pumps the link.

STALLED = (StopLink("stalled"), Report("interrupted", "The station stalled while engraving."))


def test_row_33b_a_stalled_station_stops_the_engraving_and_nothing_resumes():
    rig = Rig().to_engraving()
    rig.run(1.0)
    rig.wait(0.5)
    assert rig.send(Tick) == ()  # exactly max_tick_gap_s is not a stall
    rig.wait(0.6)
    assert rig.send(Tick) == STALLED
    assert rig.gate.state is S.SPENT
    assert rig.gate.job_digest is None
    # Nothing resumes by itself: whatever the link or the pedal says next.
    assert rig.send(EngraveStarted) == ()
    assert rig.send(EngraveFinished) == ()
    assert rig.pedal(K.TAP, clean=True) == ()
    assert rig.pedal(K.HOLD, clean=True) == ()
    assert rig.run(10.0) == []
    assert rig.gate.state is S.SPENT


def test_row_33b_a_stall_after_the_permit_was_redeemed_stops_the_start():
    rig = Rig().to_starting()
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is True
    rig.wait(0.6)
    assert rig.send(Tick) == STALLED
    assert rig.gate.state is S.SPENT
    assert rig.send(EngraveStarted) == ()  # too late: the start is over
    assert rig.gate.state is S.SPENT


def test_row_33b_a_stall_before_the_permit_was_redeemed_spends_the_permit():
    # The ruling names the redeemed case. Before redemption the link has sent nothing that
    # can emit, so the stall only spends the permit: the link's redeem then fails, the link
    # refuses the start, and row 24 takes the gate back to ARMED. A new tap and a new hold
    # are needed; nothing resumes by itself.
    rig = Rig().to_starting()
    rig.wait(0.6)
    assert rig.send(Tick) == ()
    assert rig.gate.state is S.STARTING
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False
    assert rig.send(EngraveRefused, detail="The pedal gate refused the permit.") == (
        StopLink("start refused"),
        Report("start_refused", "The pedal gate refused the permit."),
    )
    assert rig.gate.state is S.ARMED


def test_row_33b_a_tick_on_time_while_starting_or_engraving_changes_nothing():
    rig = Rig().to_starting()
    rig.wait(0.4)
    assert rig.send(Tick) == ()
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is True
    assert rig.send(EngraveStarted) == (Report("engrave_started"),)
    assert rig.run(5.0) == []
    assert rig.gate.state is S.ENGRAVING


# Rows added after review (interlock D7, the designer's ruling 2 of 2026-11-16): a stop
# press must never be lost, and the link's word that the engraving started is believed only
# for a permit it redeemed.

STOPPED_WITH_PEDAL = (StopLink("pedal"), Report("interrupted", "Stopped with the pedal."))


def test_row_25b_a_new_press_while_starting_stops_as_it_would_while_engraving():
    # Changed for the owner's decision of 2026-11-16. This test pinned that the hold's own
    # press, still down, was not a stop. STARTING now begins at the release, so the first
    # press in it, clean or not, is a new press and stops.
    rig = Rig().to_starting()
    assert rig.pedal(K.DOWN) == STOPPED_WITH_PEDAL  # clean or not
    assert rig.gate.state is S.SPENT
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False

    rig = Rig().to_starting()
    assert rig.pedal(K.UP) == ()  # row 25
    assert rig.pedal(K.DOWN, clean=True) == STOPPED_WITH_PEDAL
    assert rig.gate.state is S.SPENT
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False

    rig = Rig().to_starting()
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is True
    rig.pedal(K.UP)
    assert rig.pedal(K.DOWN, clean=True) == STOPPED_WITH_PEDAL
    assert rig.gate.state is S.SPENT
    assert rig.send(EngraveStarted) == ()
    assert rig.gate.state is S.SPENT


@pytest.mark.parametrize(
    ("kind", "detail"),
    [(K.STUCK, "The pedal is stuck down."), (K.UNSTABLE, "The pedal signal is unstable.")],
)
@pytest.mark.parametrize("redeemed", [False, True])
def test_row_28b_a_stuck_or_unstable_pedal_while_starting_stops_and_faults(kind, detail, redeemed):
    rig = Rig().to_starting()
    if redeemed:
        assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is True
    assert rig.pedal(kind) == (
        StopLink("pedal fault"),
        Report("interrupted", "The pedal is stuck down or unstable."),
        Report("fault", detail),
    )
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "pedal"
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False


NOT_PERMITTED = "The laser link said it had started without a permit from the pedal."


def test_row_23b_engrave_started_without_a_redeemed_permit_is_a_link_fault():
    expected = (
        StopLink("started without a permit"),
        Report("fault", NOT_PERMITTED),
        Report("interrupted", NOT_PERMITTED),
    )
    rig = Rig().to_starting()  # the permit is out and nobody has redeemed it
    assert rig.send(EngraveStarted) == expected
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "link"
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False

    rig = Rig().to_starting()  # a failed attempt spent the permit without redeeming it
    assert rig.gate.redeem(rig.permit, JOB_B, rig.now) is False
    assert rig.send(EngraveStarted) == expected
    assert rig.gate.state is S.FAULT


@pytest.mark.parametrize("name", ["armed", "preview", "holding", "releasing"])
def test_row_34_a_withdrawn_job_is_spent(name):
    rig = RIGS[name]()
    actions = rig.send(Withdraw, reason="cancelled by the owner")
    expected = [Report("withdrawn", "cancelled by the owner")]
    if name != "armed":
        expected.insert(0, StopLink("withdrawn"))
    assert actions == tuple(expected)
    assert rig.gate.state is S.SPENT
    assert rig.gate.job_digest is None


def test_row_35_a_pedal_fault_clears_once_the_pedal_has_been_up_for_pedal_fault_clear_s():
    rig = Rig().to_fault_pedal()
    assert rig.run(20.0) == []  # still down: no amount of waiting clears it
    rig.pedal(K.UP)
    assert rig.run(4.9) == []
    assert rig.gate.state is S.FAULT
    assert rig.run(0.1) == [Report("fault_cleared")]
    assert rig.gate.state is S.SPENT
    assert rig.gate.fault_kind is None


def test_row_35_more_trouble_from_the_pedal_restarts_the_wait():
    rig = Rig().to_armed()
    rig.pedal(K.UP)
    rig.pedal(K.UNSTABLE)  # a noisy line with the pedal up
    assert rig.gate.fault_kind == "pedal"
    rig.run(3.0)
    rig.pedal(K.UNSTABLE)
    assert rig.run(4.9) == []
    assert rig.run(0.1) == [Report("fault_cleared")]

    for kind in (K.LOST, K.DOWN, K.STUCK):
        rig = Rig().to_fault_pedal()
        rig.pedal(K.UP)
        rig.run(3.0)
        rig.pedal(kind)
        assert rig.run(10.0) == [], kind  # the pedal has not been seen up again
        assert rig.gate.state is S.FAULT


def test_row_36_a_link_fault_clears_only_by_the_laser_being_switched_off():
    rig = Rig().to_fault_link()
    rig.pedal(K.UP)
    assert rig.run(30.0) == []
    assert rig.send(Attached, fresh=True) == ()
    assert rig.send(Offer, job_digest=JOB_A, origin="local") == (
        Report("offer_refused", "The station has a fault."),
    )
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "link"
    assert rig.send(Detached) == (Report("detached"),)
    assert rig.gate.state is S.OFFLINE
    assert rig.gate.fault_kind is None


# Three things this package does that the contract's table does not list. Each is the
# safer of two readings, and each is reported to the contract's author.


@pytest.mark.parametrize("name", ["idle", "spent"])
@pytest.mark.parametrize("kind", [K.STUCK, K.UNSTABLE])
def test_extra_row_a_stuck_or_unstable_pedal_before_arming_is_a_pedal_fault_too(name, kind):
    # Otherwise a pedal that reads held down (a wrong polarity looks like this) would be
    # reported once, ignored, and the job armed afterwards with nobody the wiser.
    rig = RIGS[name]()
    actions = rig.pedal(kind)
    assert [type(a) for a in actions] == [Report]
    assert actions[0].kind == "fault"
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "pedal"
    assert rig.send(Offer, job_digest=JOB_A, origin="power_on")[0].kind == "offer_refused"
    assert rig.send(Offer, job_digest=JOB_A, origin="local")[0].kind == "offer_refused"
    assert rig.gate.state is S.FAULT


def test_extra_row_a_withdrawal_before_the_permit_is_redeemed_cancels_the_start():
    rig = Rig().to_starting()
    actions = rig.send(Withdraw, reason="cancelled by the owner")
    assert actions == (StopLink("withdrawn"), Report("withdrawn", "cancelled by the owner"))
    assert rig.gate.state is S.SPENT
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False


def test_extra_row_a_withdrawal_after_the_permit_is_redeemed_stops_the_start_too():
    # Changed after review (D1). This test once pinned the opposite: once the permit was
    # redeemed, a Withdraw in STARTING was ignored and not remembered, and if the link
    # then refused the start, row 24 armed the withdrawn job again and a new gesture got
    # a new permit. A Withdraw in STARTING now always ends the job and stops the link.
    rig = Rig().to_starting()
    assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is True
    actions = rig.send(Withdraw, reason="cancelled by the owner")
    assert actions == (StopLink("withdrawn"), Report("withdrawn", "cancelled by the owner"))
    assert rig.gate.state is S.SPENT
    assert rig.send(EngraveRefused, detail="refused") == ()
    assert rig.gate.state is S.SPENT
    assert rig.pedal(K.TAP, clean=True) == ()
    assert rig.gate.state is S.SPENT

    rig = Rig().to_starting()
    rig.gate.redeem(rig.permit, JOB_A, rig.now)
    rig.send(Withdraw, reason="cancelled by the owner")
    assert rig.send(EngraveStarted) == ()  # too late to start: the gate is spent
    assert rig.gate.state is S.SPENT


def test_extra_row_a_withdrawal_while_engraving_is_ignored():
    rig = Rig().to_engraving()
    assert rig.send(Withdraw, reason="cancelled by the owner") == ()
    assert rig.gate.state is S.ENGRAVING


def after_shutdown(gate: Gate, label: str) -> tuple[tuple, GateState]:
    """What one event does to a gate that has been shut down: the actions, and the state
    it is expected to leave the gate in."""
    if label == "Shutdown":
        return (StopLink("shutdown"),), gate.state
    if label == "Detached":
        return (Report("detached"),), S.OFFLINE
    return (), gate.state


@pytest.mark.parametrize("name", RIGS)
def test_after_shutdown_the_gate_gives_nothing_more(name):
    # Changed after review (D2). After Shutdown the gate once ignored every event,
    # Detached included, so it could never reach OFFLINE again: a dead end, against row 1
    # ("any | Detached | OFFLINE"). Detached still takes it OFFLINE (the interruption, if
    # any, was reported with the Shutdown); everything else is still refused.
    rig = RIGS[name]()
    rig.send(Shutdown)
    for dt in (0.0, 1.0, 100.0):
        rig.wait(dt)
        for label, event in alphabet(rig.now):
            gate = clone(rig.gate)
            expected, state = after_shutdown(gate, label)
            assert gate.handle(event) == expected, label
            assert gate.state is state, label
            if rig.permit is not None:
                assert gate.redeem(rig.permit, JOB_A, rig.now) is False
    if rig.permit is not None:
        assert rig.gate.redeem(rig.permit, JOB_A, rig.now) is False
    # Once OFFLINE, the shut-down gate stays there whatever comes.
    rig.gate.handle(Detached(rig.now))
    for label, event in alphabet(rig.now):
        rig.gate.handle(event)
        assert rig.gate.state is S.OFFLINE, label
        assert rig.gate.job_digest is None


# ------------------------------------- everything the table does not list (test 4)


@functools.lru_cache(maxsize=4096)
def alphabet(at: float) -> tuple[tuple[str, object], ...]:
    """Every event type, with each argument value that can matter."""
    events: list[tuple[str, object]] = [
        ("Attached(fresh)", Attached(at, fresh=True)),
        ("Attached(not fresh)", Attached(at, fresh=False)),
        ("Detached", Detached(at)),
        ("LinkFault", LinkFault(at, "no reply")),
        ("Tick", Tick(at)),
        # Added for the owner's ruling 7 of 2026-11-16: the laser loop's Tick after the
        # link caught a stall by its own guard.
        ("Tick(stalled)", Tick(at, stalled=True)),
        ("Withdraw", Withdraw(at, "cancelled")),
        ("PreviewStatus(0)", PreviewStatus(at, loops=0)),
        ("PreviewStatus(1)", PreviewStatus(at, loops=1)),
        ("JournalFailed", JournalFailed(at)),
        ("EngraveStarted", EngraveStarted(at)),
        ("EngraveRefused", EngraveRefused(at, "refused")),
        ("EngraveFinished", EngraveFinished(at)),
        ("Shutdown", Shutdown(at)),
    ]
    for digest, letter in ((JOB_A, "A"), (JOB_B, "B")):
        events.append((f"JournalReady({letter})", JournalReady(at, digest)))
        for origin in ("power_on", "local"):
            events.append((f"Offer({origin},{letter})", Offer(at, digest, origin)))
    for kind in PedalEventKind:
        for clean in (True, False):
            label = f"Pedal({kind.value},{'clean' if clean else 'not clean'})"
            events.append((label, Pedal(PedalEvent(kind, at, clean=clean))))
    return tuple(events)


def pedal_labels(*kinds: str) -> set[str]:
    return {f"Pedal({kind},{clean})" for kind in kinds for clean in ("clean", "not clean")}


OFFERS = {f"Offer({origin},{letter})" for origin in ("power_on", "local") for letter in "AB"}
ATTACHES = {"Attached(fresh)", "Attached(not fresh)"}
STATUSES = {"PreviewStatus(0)", "PreviewStatus(1)"}
JOURNAL = {"JournalReady(A)", "JournalReady(B)", "JournalFailed"}
TROUBLE = pedal_labels("stuck", "unstable")
EVERYWHERE = {"Detached", "Shutdown"}
EVERYWHERE_ATTACHED = EVERYWHERE | {"LinkFault"}
TICKS = {"Tick", "Tick(stalled)"}
"""A Tick marked stalled is a Tick: every row that takes a Tick takes it (added for the
owner's ruling 7 of 2026-11-16)."""
UNREADABLE = pedal_labels("lost", "slow")
"""Row 31b (the owner's ruling 9 of 2026-11-16): in STARTING and ENGRAVING a pedal that
cannot be read stops the job."""

# The contract's table as (state, event) pairs: an independent listing, written from
# the document and not from the code. Anything not here must do nothing.
LISTED: dict[str, set[str]] = {
    "offline": EVERYWHERE | ATTACHES,
    "idle": EVERYWHERE_ATTACHED | OFFERS | TICKS,
    "armed": EVERYWHERE_ATTACHED | TICKS | {"Withdraw"} | pedal_labels("tap", "lost") | TROUBLE,
    "preview": EVERYWHERE_ATTACHED
    | TICKS
    | {"Withdraw", "Pedal(down,clean)"}
    | STATUSES
    | pedal_labels("tap", "lost")
    | TROUBLE,
    # SLOW in HOLDING and RELEASING for the verifiers' defect D2 of 2026-11-17: it ends the
    # hold as LOST does.
    # HOLD_LOST in HOLDING for the verifiers' start attack D6 of 2026-11-17: a hold that can
    # no longer complete ends at once.
    "holding": EVERYWHERE_ATTACHED
    | TICKS
    | {"Withdraw"}
    | STATUSES
    | JOURNAL
    | pedal_labels("up", "hold", "lost", "slow", "hold_lost")
    | TROUBLE,
    # Added for the owner's decision of 2026-11-16 (fire on the release): the window and the
    # stall on Tick, the journal and the outline remembered, the release, and as in HOLDING
    # LOST, SLOW, STUCK, UNSTABLE and Withdraw. A DOWN, TAP or HOLD cannot come before the UP.
    "releasing": EVERYWHERE_ATTACHED
    | TICKS
    | {"Withdraw"}
    | STATUSES
    | JOURNAL
    | pedal_labels("up", "lost", "slow")
    | TROUBLE,
    # STARTING's Tick, DOWN and TROUBLE rows, and ENGRAVING's Tick row, were added after
    # review (interlock D1 and D7; the designer's rulings 1 and 2 of 2026-11-16). LOST and
    # SLOW in both (row 31b) for the owner's ruling 9 of 2026-11-16.
    "starting": EVERYWHERE_ATTACHED
    | TICKS
    | {"EngraveStarted", "EngraveRefused"}
    | pedal_labels("up", "down")
    | UNREADABLE
    | TROUBLE,
    "engraving": EVERYWHERE_ATTACHED
    | TICKS
    | {"EngraveFinished"}
    | pedal_labels("up", "down")
    | UNREADABLE
    | TROUBLE,
    "spent": EVERYWHERE_ATTACHED | OFFERS,
    "fault_pedal": EVERYWHERE_ATTACHED | TICKS,
    "fault_link": EVERYWHERE_ATTACHED,
}
# The rows this package adds (see the three tests above).
ADDED: dict[str, set[str]] = {"idle": TROUBLE, "spent": TROUBLE, "starting": {"Withdraw"}}

UNLISTED = [
    (name, label)
    for name in RIGS
    for label, _ in alphabet(0.0)
    if label not in LISTED[name] | ADDED.get(name, set())
]


def test_the_listing_covers_what_it_should():
    # 33 labels until the owner's rulings of 2026-11-16 added Tick(stalled) (ruling 7) and
    # Pedal(slow) clean and not clean (ruling 9); 38 since the verifiers' start attack D6 of
    # 2026-11-17 added Pedal(hold_lost) clean and not clean.
    labels = {label for label, _ in alphabet(0.0)}
    assert len(labels) == 38
    for name, listed in LISTED.items():
        assert listed <= labels, name
    assert len(UNLISTED) == len(RIGS) * 38 - sum(len(v) for v in LISTED.values()) - 9
    assert len(RIGS) == 11


@pytest.mark.parametrize(("name", "label"), UNLISTED)
def test_a_pair_the_table_does_not_list_does_nothing(name, label):
    rig = RIGS[name]()
    rig.wait(0.1)
    event = dict(alphabet(rig.now))[label]
    before = (rig.gate.state, rig.gate.fault_kind, rig.gate.job_digest, rig.gate.deadline())
    actions = rig.gate.handle(event)
    if label in OFFERS:
        # An offer is never silently dropped, and never replaces a job.
        assert len(actions) == 1
        assert actions[0].kind == "offer_refused"
        assert actions[0].detail
    else:
        assert actions == ()
    after = (rig.gate.state, rig.gate.fault_kind, rig.gate.job_digest, rig.gate.deadline())
    if label.startswith("Pedal(") and name in ("armed", "preview"):
        assert after[:3] == before[:3]  # pedal activity may push the timeout back
    else:
        assert after == before


def test_an_offer_can_never_replace_a_job_that_is_armed_or_beyond():
    for name in ("armed", "preview", "holding", "releasing", "starting", "engraving"):
        for origin in ("power_on", "local"):
            rig = RIGS[name]()
            actions = rig.send(Offer, job_digest=JOB_B, origin=origin)
            assert actions == (Report("offer_refused", "Another job is already armed."),)
            assert rig.gate.job_digest == JOB_A
            assert rig.gate.state is STATE_OF[name]


def test_an_offer_that_makes_no_sense_is_refused():
    rig = Rig().to_idle()
    for digest, origin in (("", "power_on"), (None, "local"), (JOB_A, "network"), (JOB_A, None)):
        actions = rig.send(Offer, job_digest=digest, origin=origin)
        assert actions == (Report("offer_refused", "The offer is not valid."),)
        assert rig.gate.state is S.IDLE


def test_an_unknown_event_does_nothing():
    rig = Rig().to_holding()
    assert rig.gate.handle(object()) == ()
    assert rig.gate.handle(None) == ()
    assert rig.gate.handle(Pedal("hold")) == ()  # not a pedal event at all
    assert rig.gate.state is S.HOLDING


# ------------------------------------------- the monitor and the gate together
#
# The real PedalMonitor feeding the real Gate, the way the laser thread will: a sample
# every 10 ms, a tick every 10 ms, and a stand-in link that does what the actions say.

U_, D_ = Level.UP, Level.DOWN


def session(foot: list[tuple[Level, float]], offer_at: float = 0.0) -> list[tuple[float, str, str]]:
    """Run a waveform of the foot, given as (level, seconds) pieces, through monitor and
    gate. Returns (time, report kind, detail) for every report, plus what the link did."""
    monitor = PedalMonitor(PedalConfig(bit=15, pressed_level=0, idle_word=0xFFFA))
    gate = Gate(CFG)
    log: list[tuple[float, str, str]] = []
    previewing_since: float | None = None
    journal_asked = False
    engraving_until: float | None = None

    def carry_out(actions, now: float) -> None:
        nonlocal previewing_since, journal_asked, engraving_until
        for action in actions:
            if isinstance(action, Report):
                log.append((now, action.kind, action.detail))
            elif isinstance(action, StartPreview):
                previewing_since = now
            elif isinstance(action, StopLink):
                previewing_since = None
                engraving_until = None
                log.append((now, "link stopped", action.reason))
            elif isinstance(action, RequestJournal):
                journal_asked = True
            elif isinstance(action, StartEngrave):
                previewing_since = None
                if gate.redeem(action.permit, action.permit.job_digest, now):
                    log.append((now, "laser on", ""))
                    engraving_until = now + 3.0
                    carry_out(gate.handle(EngraveStarted(now)), now)
                else:
                    carry_out(gate.handle(EngraveRefused(now, "bad permit")), now)

    carry_out(gate.handle(Attached(0.0, fresh=True)), 0.0)
    ends = []
    total = 0.0
    for level, seconds in foot:
        total += seconds
        ends.append((total, level))
    for step in range(round(total * 100)):
        now = step / 100.0
        if now >= offer_at and gate.state is S.IDLE:
            carry_out(gate.handle(Offer(now, JOB_A, "power_on")), now)
        level = next(lv for end, lv in ends if now < end)
        for event in monitor.sample(level, now):
            carry_out(gate.handle(Pedal(event)), now)
        carry_out(gate.handle(Tick(now)), now)
        if journal_asked:
            journal_asked = False
            carry_out(gate.handle(JournalReady(now, JOB_A)), now)
        if previewing_since is not None:  # one outline takes half a second
            loops = int((now - previewing_since) / 0.5)
            carry_out(gate.handle(PreviewStatus(now, loops)), now)
        if engraving_until is not None and now >= engraving_until:
            engraving_until = None
            carry_out(gate.handle(EngraveFinished(now)), now)
    return log


def test_an_ordinary_job_from_power_on_to_done():
    # Changed for the owner's decision of 2026-11-16: the laser comes on at the release
    # after the completed hold, not at the hold.
    log = session([(U_, 61.0), (D_, 0.15), (U_, 3.0), (D_, 2.5), (U_, 4.0)])
    assert [(kind, detail) for _, kind, detail in log] == [
        ("attached", ""),
        ("armed", ""),
        ("preview_on", ""),
        ("hold_started", ""),
        ("hold_completed", "Lift your foot to engrave."),
        # The gate's actions are carried out in order: StartEngrave, then the report.
        ("laser on", ""),
        ("engrave_started", ""),
        ("permit_issued", ""),
        ("done", ""),
    ]
    times = {kind: at for at, kind, _ in log}
    # The press began at 64.15 s. The hold completed 2 s after that; the foot lifted at
    # 66.65 s, and the laser came on once the release had lasted debounce_s, not before.
    assert times["hold_completed"] == pytest.approx(66.15, abs=0.011)
    assert times["laser on"] == pytest.approx(66.69, abs=0.011)
    assert times["laser on"] > 66.65


def test_a_foot_kept_down_past_the_release_window_fires_nothing_until_a_new_hold():
    # Added for the owner's decision of 2026-11-16.
    foot = [(U_, 61.0), (D_, 0.15), (U_, 3.0), (D_, 6.0), (U_, 1.0), (D_, 2.5), (U_, 4.0)]
    log = session(foot)
    assert [(kind, detail) for _, kind, detail in log][2:] == [
        ("preview_on", ""),
        ("hold_started", ""),
        ("hold_completed", "Lift your foot to engrave."),
        ("hold_cancelled", HELD_TOO_LONG),
        ("hold_started", ""),
        ("hold_completed", "Lift your foot to engrave."),
        ("laser on", ""),
        ("engrave_started", ""),
        ("permit_issued", ""),
        ("done", ""),
    ]
    times = {kind: at for at, kind, _ in log}
    assert times["laser on"] == pytest.approx(64.15 + 6.0 + 1.0 + 2.5 + 0.04, abs=0.011)


def test_tapping_the_preview_off_after_two_seconds_passes_through_the_hold_warning():
    # The gate cannot know a press is a tap until the foot comes up, so for the length
    # of the tap it warns as for a hold, and asks for the journal. Nothing fires.
    log = session([(U_, 61.0), (D_, 0.15), (U_, 3.0), (D_, 0.15), (U_, 1.0)])
    assert [(kind, detail) for _, kind, detail in log][2:] == [
        ("preview_on", ""),
        ("hold_started", ""),
        ("hold_cancelled", "released early"),
        ("link stopped", "preview off"),
        ("preview_off", ""),
    ]


def test_a_press_released_after_one_second_fires_nothing_and_the_preview_carries_on():
    log = session([(U_, 61.0), (D_, 0.15), (U_, 3.0), (D_, 1.0), (U_, 1.0)])
    assert [(kind, detail) for _, kind, detail in log][2:] == [
        ("preview_on", ""),
        ("hold_started", ""),
        ("hold_cancelled", "released early"),
    ]


def test_a_press_while_engraving_stops_the_laser():
    # Changed for the owner's decision of 2026-11-16: the hold completes, then the release
    # starts the laser.
    log = session([(U_, 61.0), (D_, 0.15), (U_, 3.0), (D_, 2.2), (U_, 1.0), (D_, 0.1), (U_, 1.0)])
    assert [(kind, detail) for _, kind, detail in log][4:] == [
        ("hold_completed", "Lift your foot to engrave."),
        ("laser on", ""),
        ("engrave_started", ""),
        ("permit_issued", ""),
        ("link stopped", "pedal"),
        ("interrupted", "Stopped with the pedal."),
    ]


def test_holding_during_the_warm_up_fires_nothing():
    log = session([(U_, 20.0), (D_, 0.15), (U_, 3.0), (D_, 3.0), (U_, 1.0)])
    kinds_seen = [kind for _, kind, _ in log]
    assert "laser on" not in kinds_seen
    assert kinds_seen[2:] == ["preview_on", "hold_ignored"]


def test_a_foot_on_the_pedal_at_power_on_never_fires_and_ends_in_a_pedal_fault():
    log = session([(D_, 75.0), (U_, 1.0)])
    kinds_seen = [kind for _, kind, _ in log]
    assert kinds_seen == ["attached", "armed", "fault"]
    assert log[-1] == (pytest.approx(10.0), "fault", "The pedal is stuck down.")


def test_a_job_offered_after_the_arm_window_is_never_armed_whatever_the_foot_does():
    foot = [(U_, 61.0), (D_, 0.15), (U_, 3.0), (D_, 2.5), (U_, 4.0)]
    log = session(foot, offer_at=40.0)
    assert [(kind, detail) for _, kind, detail in log] == [
        ("attached", ""),
        ("arm_window_closed", ""),
    ]


# ----------------------------------------------------------------------- deadline()


def test_deadline_in_idle_is_the_end_of_the_arm_window():
    rig = Rig().to_idle()
    assert rig.gate.deadline() == rig.now + 30.0


def test_deadline_in_armed_is_the_arm_timeout_counted_from_the_last_pedal_activity():
    rig = Rig().to_idle()
    rig.run(10.0)
    rig.send(Offer, job_digest=JOB_A, origin="power_on")
    assert rig.gate.deadline() == rig.now + 600.0
    rig.run(100.0)
    rig.pedal(K.DOWN)
    assert rig.gate.deadline() == rig.now + 600.0


def test_deadline_in_preview_is_the_preview_timeout():
    rig = Rig().to_preview()
    assert rig.gate.deadline() == rig.now + 60.0


def test_deadline_in_holding_is_the_moment_the_hold_completes():
    rig = Rig().to_holding()
    assert rig.gate.deadline() == rig.now + 2.0

    rig = Rig()
    rig.gate = Gate(CFG, hold_s=3.5)  # a station whose PedalConfig says 3.5 s
    rig.to_preview()
    rig.run(2.5, loops=1)
    # The pedal went down 60 ms before the monitor could say so.
    rig.gate.handle(Pedal(PedalEvent(K.DOWN, rig.now - 0.06, clean=True)))
    assert rig.gate.state is S.HOLDING
    assert rig.gate.deadline() == pytest.approx(rig.now - 0.06 + 3.5)


def test_deadline_in_releasing_is_the_end_of_the_release_window():
    # Added for the owner's decision of 2026-11-16.
    rig = Rig().to_releasing()
    completed = rig.now
    assert rig.gate.deadline() == completed + 3.0
    rig.run(1.0, loops=3)
    assert rig.gate.deadline() == completed + 3.0  # ticks and statuses do not move it

    rig = Rig()
    rig.gate = Gate(replace(CFG, release_window_s=0.5))
    rig.to_releasing()
    assert rig.gate.deadline() == rig.now + 0.5


@pytest.mark.parametrize(
    "name", ["offline", "starting", "engraving", "spent", "fault_pedal", "fault_link"]
)
def test_deadline_elsewhere_is_none(name):
    assert RIGS[name]().gate.deadline() is None


# ------------------------------------------------- times that arrive late or wrong


def test_rules_are_checked_against_the_latest_time_seen_not_a_stale_stamp():
    # A pedal event carries the time its press began, a little in the past. That must
    # not make the preview look older or the warm-up look longer than it is.
    rig = Rig().to_armed()
    rig.run(61.0)
    rig.pedal(K.TAP, clean=True)
    rig.run(1.9, loops=1)
    stamped_now = Pedal(PedalEvent(K.DOWN, rig.now, clean=True))
    stamped_earlier = Pedal(PedalEvent(K.DOWN, rig.now - 30.0, clean=True))
    assert rig.gate.handle(stamped_earlier)[0].kind == "hold_ignored"
    assert rig.gate.handle(stamped_now)[0].kind == "hold_ignored"
    assert rig.gate.state is S.PREVIEW

    # The same for the tap that starts the preview: the 2 s count from when the gate
    # switched the preview on, not from when the foot came up.
    rig = Rig().to_armed()
    rig.run(61.0)
    rig.gate.handle(Pedal(PedalEvent(K.TAP, rig.now - 30.0, clean=True)))
    assert rig.gate.state is S.PREVIEW
    rig.run(1.9, loops=1)
    assert rig.pedal(K.DOWN, clean=True)[0].kind == "hold_ignored"
    assert rig.gate.deadline() == rig.now + 60.0


def test_an_event_with_a_time_that_is_not_a_number_is_an_error_and_changes_nothing():
    rig = Rig().to_preview()
    rig.run(1.0, loops=1)
    for bad in (float("inf"), float("nan"), None, "now"):
        for event in (Tick(bad), PreviewStatus(bad, loops=5), Pedal(PedalEvent(K.TAP, bad))):
            with pytest.raises(ValueError, match="finite"):
                rig.gate.handle(event)
    assert rig.gate.state is S.PREVIEW
    actions = rig.pedal(K.DOWN, clean=True)  # the clock was not moved to infinity
    assert actions == (Report("hold_ignored", "The preview has only just started."),)


def test_an_event_stamped_earlier_than_the_last_one_is_handled_at_the_latest_time():
    rig = Rig().to_idle()
    rig.wait(29.0)
    rig.send(Tick)
    # Stamped 20 s ago, but the gate knows it is later than that: 29 s into the window.
    rig.gate.handle(Offer(rig.now - 20.0, JOB_A, "power_on"))
    assert rig.gate.state is S.ARMED
    assert rig.gate.deadline() == rig.now + 600.0


# ---------------------------------------------------- configuration floors (test 7)


def test_the_default_gate_settings_and_the_floors_themselves_are_accepted():
    GateConfig()
    GateConfig(
        min_preview_s=1.0,
        preview_timeout_s=300.0,
        permit_ttl_s=3.0,
        arm_window_s=120.0,
        arm_timeout_s=3600.0,
    )
    # Added for the owner's decision of 2026-11-16: the release window, 0.5 to 5.0 s.
    assert CFG.release_window_s == 3.0
    GateConfig(release_window_s=0.5)
    GateConfig(release_window_s=5.0)


@pytest.mark.parametrize(
    "change",
    [
        {"min_preview_s": 0.99},
        {"preview_timeout_s": 300.1},
        {"permit_ttl_s": 3.01},
        {"arm_window_s": 120.1},
        {"arm_timeout_s": 3600.1},
        {"release_window_s": 0.49},
        {"release_window_s": 5.01},
        {"release_window_s": 0.0},
        {"release_window_s": float("nan")},
    ],
    ids=[
        "min_preview_s",
        "preview_timeout_s",
        "permit_ttl_s",
        "arm_window_s",
        "arm_timeout_s",
        "release_window_s under 0.5",
        "release_window_s over 5.0",
        "release_window_s zero",
        "release_window_s not a number",
    ],
)
def test_each_gate_floor_raises_config_error(change):
    with pytest.raises(ConfigError):
        replace(CFG, **change)


def test_the_release_window_must_end_before_a_foot_kept_down_reads_as_stuck():
    # Added for the owner's decision of 2026-11-16: release_window_s < stuck_s - hold_s, so
    # a foot kept down after the hold is told "held too long" before it is a stuck pedal.
    Gate(CFG, hold_s=2.0, stuck_s=10.0)
    Gate(replace(CFG, release_window_s=1.9), hold_s=2.0, stuck_s=4.0)
    for window, hold, stuck in ((2.0, 2.0, 4.0), (3.0, 2.0, 5.0), (5.0, 1.0, 5.5)):
        with pytest.raises(ConfigError, match="release_window_s"):
            Gate(replace(CFG, release_window_s=window), hold_s=hold, stuck_s=stuck)
        with pytest.raises(ConfigError, match="release_window_s"):
            check_release_window(replace(CFG, release_window_s=window), hold_s=hold, stuck_s=stuck)
    check_release_window(CFG, hold_s=2.0, stuck_s=10.0)
    for bad in (float("nan"), float("inf"), 0.0, -1.0, "10"):
        with pytest.raises(ConfigError):
            Gate(CFG, stuck_s=bad)


@pytest.mark.parametrize(
    "change",
    [
        {"warmup_s": -1.0},
        {"local_rearm_s": float("nan")},
        {"max_tick_gap_s": 0.0},
        {"preview_status_max_age_s": 0.0},
        {"permit_ttl_s": 0.0},
        {"pedal_fault_clear_s": float("inf")},
        {"arm_window_s": "30"},
        {"preview_timeout_s": 1.5},  # shorter than min_preview_s: no hold could ever begin
    ],
)
def test_nonsense_gate_settings_raise_config_error(change):
    with pytest.raises(ConfigError):
        replace(CFG, **change)


# Limits added after review (interlock D8) for the real machine: the 5 s lockout between jobs
# (H10), the stall rule (H8) and the fresh-outline rule. Owner decision of 2026-11-30 made
# warmup_s configurable (0 to 300 s, recommended 15 s) instead of forcing a 60 s floor.
# They are not floors of GateConfig itself, because the exhaustive searches and the simulator's
# tests run the gate on deadlines of a second or two; the station's configuration applies them
# in hardware mode.


def test_the_hardware_limits_accept_the_defaults_and_the_limits_themselves():
    check_hardware_limits(CFG)
    check_hardware_limits(
        replace(
            CFG, warmup_s=15.0, local_rearm_s=5.0, max_tick_gap_s=0.5, preview_status_max_age_s=0.5
        )
    )
    check_hardware_limits(
        replace(
            CFG, warmup_s=0.0, local_rearm_s=5.0, max_tick_gap_s=0.5, preview_status_max_age_s=0.5
        )
    )


@pytest.mark.parametrize(
    "change",
    [
        {"local_rearm_s": 4.9},
        {"max_tick_gap_s": 0.51},
        {"preview_status_max_age_s": 0.51},
    ],
    ids=["local_rearm_s", "max_tick_gap_s", "preview_status_max_age_s"],
)
def test_each_hardware_limit_raises_config_error_naming_the_setting(change):
    with pytest.raises(ConfigError) as caught:
        check_hardware_limits(replace(CFG, **change))
    (name,) = change
    assert name in str(caught.value)


def test_a_gate_needs_a_checked_configuration():
    with pytest.raises(ConfigError):
        Gate({"warmup_s": 0})
    with pytest.raises(ConfigError):
        Gate(CFG, hold_s=float("nan"))


# -------------------------------------------------------- exhaustive search (test 5)
#
# The search drives the real Gate.handle. Time is a clock that moves in steps of one
# second; the deadlines of the search configurations are a few seconds each, so the
# clock lands before, on and after every one of them (first configuration), or just
# before and just after every one of them (second configuration, deadlines on the half
# second). From every configuration it tries: one second passing with no event, every
# event in `alphabet` stamped with the current time, and, when a permit is out, the
# link redeeming it rightly or wrongly.
#
# Two configurations are the same when the gate's own memory is the same once every
# remembered time is written as an age (how long ago), and every age that is past the
# longest deadline in the configuration is treated alike: nothing in the gate can tell
# two such ages apart. That makes the space finite without the search knowing which
# time is compared with which deadline. The claim is still checked on a sample of the
# configurations, by ageing each such time further and comparing every outcome.

SEARCH_CONFIGS = {
    "deadlines on the grid": GateConfig(
        arm_window_s=2.0,
        arm_timeout_s=3.0,
        warmup_s=3.0,
        min_preview_s=1.0,
        preview_timeout_s=2.0,
        preview_status_max_age_s=1.0,
        permit_ttl_s=1.0,
        local_rearm_s=2.0,
        max_tick_gap_s=1.0,
        pedal_fault_clear_s=2.0,
        release_window_s=2.0,  # added for the owner's decision of 2026-11-16
    ),
    "deadlines between grid points": GateConfig(
        arm_window_s=1.5,
        arm_timeout_s=3.5,
        warmup_s=2.5,
        min_preview_s=1.5,
        preview_timeout_s=2.5,
        preview_status_max_age_s=0.5,
        permit_ttl_s=0.5,
        local_rearm_s=1.5,
        # 1.5 s since the verifiers' defect D3 of 2026-11-17; it was 0.5 s. A release now needs
        # a Tick in max_tick_gap_s before it (row 22d), and on this search's one-second steps a
        # limit under a second made every Tick after a wait a stall: STARTING was reachable only
        # by paths with no Tick at all in the preview, which are the defect. 1.5 s still falls
        # between the grid points.
        max_tick_gap_s=1.5,
        pedal_fault_clear_s=1.5,
        release_window_s=1.5,  # added for the owner's decision of 2026-11-16
    ),
}

# RELEASING added for the owner's decision of 2026-11-16 (fire on the release).
JOB_STATES = {S.ARMED, S.PREVIEW, S.HOLDING, S.RELEASING, S.STARTING, S.ENGRAVING}
LIT = {S.PREVIEW, S.HOLDING, S.RELEASING, S.STARTING, S.ENGRAVING}  # the link is busy

# What the gate remembers for particular states only. In every other state that memory
# must be empty, so that nothing stale can satisfy a later condition. (The tick rhythm
# and the pedal's level are remembered in every state.)
BELONGS_TO = {
    "_job": JOB_STATES,
    "_activity_at": JOB_STATES,
    "_job_ended_at": set(S) - JOB_STATES,
    "_attached_at": set(S) - {S.OFFLINE},
    "_preview_since": {S.PREVIEW, S.HOLDING, S.RELEASING},
    "_status_at": {S.PREVIEW, S.HOLDING, S.RELEASING},
    "_status_loops": {S.PREVIEW, S.HOLDING, S.RELEASING},
    "_hold_started_at": {S.HOLDING},
    "_hold_completed_at": {S.RELEASING},
    "_journal_ready": {S.HOLDING, S.RELEASING},
    "_permit": {S.STARTING},
    "_redeemed": {S.STARTING},  # added after review (ruling 2): EngraveStarted needs it
    "_pedal_came_up": {S.STARTING, S.ENGRAVING},
    "_fault_kind": {S.FAULT},
}
NOT_MEMORY = {"_cfg", "_hold_s", "_clock"}  # settings, and the clock every event sets
AUDIT_EVERY = 40


class History(NamedTuple):
    """What the search remembers about the path, beside the gate's own memory."""

    tap_seen: bool = False  # a TAP since the red dot last went off
    after_job: str = "none"  # none, burned, detached, fresh: the power cycle after a job
    attached_at: float | None = None
    permit: Permit | None = None  # the last permit this path was given
    permit_live: bool = False  # ... and no one has tried to redeem it yet
    # Added after review (interlock D1 and D7, the designer's rulings 1 and 2):
    tick_at: float | None = None  # the previous Tick, by this search's own record
    redeemed: bool = False  # the link redeemed the permit of this STARTING
    stalled: bool = False  # a Tick came too late in this STARTING or ENGRAVING
    came_up: bool = False  # the pedal came up since the hold that issued the permit
    # Added for the owner's decision of 2026-11-16 (fire on the release):
    hold_at: float | None = None  # in RELEASING: when the hold completed, by this record
    held: bool = False  # a HOLD has been sent on this path (for restricted alphabets only)


Skip = Callable[[str, History], bool]
"""For a restricted search: whether to leave out the event of this label on this path."""


def clone(gate: Gate) -> Gate:
    twin = object.__new__(Gate)
    twin.__dict__.update(gate.__dict__)
    return twin


def past_every_deadline(cfg: GateConfig) -> float:
    """The first whole-second age that is past every deadline in the configuration."""
    return math.floor(max(getattr(cfg, field.name) for field in fields(cfg))) + 1.0


def plain(actions: tuple) -> tuple:
    """Actions with the permit's random nonce left out, so two runs can be compared."""
    return tuple(
        ("StartEngrave", a.permit.job_digest, a.permit.issued_at)
        if isinstance(a, StartEngrave)
        else a
        for a in actions
    )


class Search:
    def __init__(self, cfg: GateConfig, *, skip: Skip | None = None) -> None:
        """``skip``, added for the owner's decision of 2026-11-16: a restricted alphabet.
        The event of a label it returns True for is left out on that path."""
        self.cfg = cfg
        self.skip = skip
        first = Gate(cfg)
        self.names = sorted(set(vars(first)) - NOT_MEMORY)
        self.old = past_every_deadline(cfg)
        self.index: dict[tuple, int] = {}
        self.states: list[GateState] = []
        self.quiet_edges: list[list[int]] = []  # successors by anything but the pedal
        self.queue: deque[tuple[int, Gate, float, History]] = deque()
        self.transitions = 0
        self.permits_issued = 0
        self.redeemed = 0
        self.audited = 0
        self.stalls_while_emitting = 0
        self.releases_in_time = 0  # added for the owner's decision of 2026-11-16
        self.releases_too_late = 0
        self.releases_after_a_stall = 0  # added for the verifiers' defect D3 of 2026-11-17
        self.windows_ended_by_tick = 0
        self.fault_kinds: set[str] = set()
        self.add(first, 0.0, History())

    # -- the abstract key

    def key(self, gate: Gate, now: float, hist: History) -> tuple:
        parts: list[object] = []
        memory = vars(gate)
        assert set(memory) - NOT_MEMORY == set(self.names), "the gate grew or lost a field"
        for name in self.names:
            value = memory[name]
            if type(value) is float:
                value = min(now - value, self.old)
            elif type(value) is Permit:
                value = (value.job_digest, min(now - value.issued_at, self.old))
            else:
                # Anything else must be a plain value, or `clone` would share it.
                assert value is None or isinstance(value, (bool, int, str, GateState)), (
                    name,
                    value,
                )
            parts.append(value)
        age = None if hist.attached_at is None else min(now - hist.attached_at, self.old)
        tick = None if hist.tick_at is None else min(now - hist.tick_at, self.old)
        hold = None if hist.hold_at is None else min(now - hist.hold_at, self.old)
        return (
            *parts,
            hist.tap_seen,
            hist.after_job,
            age,
            hist.permit_live,
            tick,
            hist.redeemed,
            hist.stalled,
            hist.came_up,
            hold,
            hist.held,
        )

    def add(self, gate: Gate, now: float, hist: History) -> int:
        key = self.key(gate, now, hist)
        number = self.index.get(key)
        if number is None:
            number = len(self.index)
            self.index[key] = number
            self.states.append(gate.state)
            self.quiet_edges.append([])
            self.queue.append((number, gate, now, hist))
        return number

    # -- the search

    def run(self) -> None:
        while self.queue:
            number, gate, now, hist = self.queue.popleft()
            self.check_configuration(gate, now, hist)
            if number % AUDIT_EVERY == 0:
                self.audit_ages(gate, now, hist)

            # One second passes and nothing arrives.
            self.quiet_edges[number].append(self.add(gate, now + 1.0, hist))

            for label, event in alphabet(now):
                if self.skip is not None and self.skip(label, hist):
                    continue
                after = clone(gate)
                actions = after.handle(event)
                self.transitions += 1
                assert after._clock == now
                new_hist = self.check_transition(gate, hist, label, event, after, actions, now)
                if label == "Shutdown":
                    self.check_shut_down(gate, after, actions, now, hist)
                    continue
                successor = self.add(after, now, new_hist)
                if not isinstance(event, Pedal):
                    self.quiet_edges[number].append(successor)

            if gate.state is S.STARTING and hist.permit is not None:
                self.redeem_transitions(number, gate, now, hist)

    def redeem_transitions(self, number: int, gate: Gate, now: float, hist: History) -> None:
        permit = hist.permit
        in_time = now - permit.issued_at <= self.cfg.permit_ttl_s
        spent = hist._replace(permit_live=False)

        # The link redeems it as it should.
        after = clone(gate)
        result = after.redeem(permit, permit.job_digest, now)
        self.transitions += 1
        assert result is (hist.permit_live and in_time)
        assert not (result and hist.stalled)  # no chunk after a stall (ruling 1)
        self.redeemed += result
        assert after.redeem(permit, permit.job_digest, now) is False  # at most once
        assert after.state is S.STARTING
        redeemed = spent._replace(redeemed=hist.redeemed or result)
        self.quiet_edges[number].append(self.add(after, now, redeemed))

        # The link names the permit but gets the job wrong: refused, and the permit is spent.
        after = clone(gate)
        other = JOB_B if permit.job_digest == JOB_A else JOB_A
        self.transitions += 1
        assert after.redeem(permit, other, now) is False
        assert after.redeem(permit, permit.job_digest, now) is False
        self.quiet_edges[number].append(self.add(after, now, spent))

        # Attempts that must fail and must not use the permit up.
        after = clone(gate)
        forged = Permit(permit.job_digest, permit.issued_at, "0" * 32)
        assert after.redeem(forged, permit.job_digest, now) is False
        assert after.redeem(permit, permit.job_digest, now) is (hist.permit_live and in_time)
        # Too late, or stamped before it was issued.
        late = permit.issued_at + self.cfg.permit_ttl_s + 1.0
        assert clone(gate).redeem(permit, permit.job_digest, late) is False
        assert clone(gate).redeem(permit, permit.job_digest, permit.issued_at - 1.0) is False

    # -- the properties

    def check_configuration(self, gate: Gate, now: float, hist: History) -> None:
        state = gate.state
        assert (gate.job_digest is not None) == (state in JOB_STATES)
        assert (gate.fault_kind is not None) == (state is S.FAULT)
        if gate.fault_kind:
            self.fault_kinds.add(gate.fault_kind)
        with_deadline = (S.IDLE, S.ARMED, S.PREVIEW, S.HOLDING, S.RELEASING)
        assert (gate.deadline() is not None) == (state in with_deadline)
        if state is S.RELEASING:  # the end of the release window (added 2026-11-16)
            assert hist.hold_at is not None
            assert gate.deadline() == hist.hold_at + self.cfg.release_window_s
        assert hist.tap_seen == (state in LIT)
        for name, states in BELONGS_TO.items():
            assert state in states or not vars(gate)[name], (name, state)

        # No engraving within warmup_s of Attached.
        if state in (S.STARTING, S.ENGRAVING):
            assert hist.attached_at is not None
            assert now - hist.attached_at >= self.cfg.warmup_s

        # A permit is good in STARTING only.
        if hist.permit is not None and state is not S.STARTING:
            assert clone(gate).redeem(hist.permit, hist.permit.job_digest, now) is False
        if state is S.STARTING:
            assert hist.permit is not None

        # No dead end: switching the laser off always leads back to OFFLINE.
        off = clone(gate)
        off.handle(Detached(now))
        assert off.state is S.OFFLINE
        assert off.job_digest is None

    def check_transition(self, gate, hist, label, event, after, actions, now) -> History:
        was, state = gate.state, after.state
        pedal = event.event if isinstance(event, Pedal) else None
        kind = pedal.kind if pedal else None
        assert all(
            isinstance(a, (StartPreview, StopLink, RequestJournal, StartEngrave, Report))
            for a in actions
        )

        # Changed for the owner's decision of 2026-11-16 (fire on the release): StartEngrave
        # only for the clean release (Pedal(UP)) in RELEASING, inside the release window of
        # the hold that completed, and STARTING only that way. It was Pedal(HOLD) in HOLDING.
        starts = [a for a in actions if isinstance(a, StartEngrave)]
        in_window = hist.hold_at is not None and now - hist.hold_at < self.cfg.release_window_s
        # Added for the verifiers' defect D3 of 2026-11-17: no Tick in max_tick_gap_s before
        # the release (or none at all) is a stall, by this search's own record (row 22d).
        ticks_late = hist.tick_at is None or now - hist.tick_at > self.cfg.max_tick_gap_s
        if starts or (state is S.STARTING and was is not S.STARTING):
            assert len(starts) == 1
            assert kind is K.UP
            assert pedal.clean
            assert was is S.RELEASING
            assert state is S.STARTING
            assert in_window
            assert not ticks_late  # ruling 7, inside the gate (D3 of 2026-11-17)
            assert hist.tap_seen  # a TAP, a hold after it, and now its release
            assert starts[0].permit.job_digest == gate.job_digest
            assert starts[0].permit.issued_at == now == pedal.at  # counted from the release
            assert not any(isinstance(a, StopLink) for a in actions)
            self.releases_in_time += 1
        # A release after a silence of the ticks is a stall and fires nothing (D3 of
        # 2026-11-17): ARMED, the red dot off, and the stall's sentence.
        if was is S.RELEASING and kind is K.UP and ticks_late:
            assert not starts
            assert state is S.ARMED
            assert actions == (StopLink("stalled"), Report("preview_off", STALLED_DURING_HOLD))
            self.releases_after_a_stall += 1
        # A release at or after the end of the window fires nothing (added 2026-11-16).
        elif was is S.RELEASING and kind is K.UP and not in_window:
            assert not starts
            assert state is S.PREVIEW
            assert [type(a) for a in actions] == [Report]
            assert actions[0].kind == "hold_cancelled"
            if pedal.clean:
                assert actions[0].detail == HELD_TOO_LONG
            self.releases_too_late += 1
        if was is S.RELEASING and isinstance(event, Tick) and state is S.PREVIEW:
            assert not in_window  # the window ends on a Tick only once it has ended
            self.windows_ended_by_tick += 1
        # RELEASING only by a clean HOLD in HOLDING, with no permit (added 2026-11-16).
        if state is S.RELEASING and was is not S.RELEASING:
            assert was is S.HOLDING
            assert kind is K.HOLD
            assert pedal.clean
            assert actions == (Report("hold_completed", "Lift your foot to engrave."),)
        # HOLDING only by a clean DOWN in PREVIEW.
        if state is S.HOLDING and was is not S.HOLDING:
            assert was is S.PREVIEW
            assert kind is K.DOWN
            assert pedal.clean
            assert RequestJournal(gate.job_digest) in actions
        # PREVIEW only by a TAP in ARMED, or back from a cancelled hold.
        if state is S.PREVIEW and was is not S.PREVIEW:
            if was is S.ARMED:
                assert kind is K.TAP
                assert StartPreview(gate.job_digest) in actions
            elif was is S.HOLDING:
                # HOLD_LOST since the verifiers' start attack D6 of 2026-11-17.
                assert kind in (K.UP, K.HOLD, K.HOLD_LOST) or isinstance(event, JournalFailed)
                # The cancelled-hold rows leave the preview running.
                assert not any(isinstance(a, (StopLink, StartPreview)) for a in actions)
            else:
                assert was is S.RELEASING
                assert kind is K.UP or isinstance(event, (Tick, JournalFailed))
                assert not any(isinstance(a, (StopLink, StartPreview)) for a in actions)
        assert any(isinstance(a, StartPreview) for a in actions) == (
            was is S.ARMED and state is S.PREVIEW
        )
        # ENGRAVING only from STARTING, when the link says it started, and only once the link
        # has redeemed the permit (ruling 2, added after review).
        if state is S.ENGRAVING and was is not S.ENGRAVING:
            assert was is S.STARTING
            assert isinstance(event, EngraveStarted)
            assert hist.redeemed
        if isinstance(event, EngraveStarted) and was is S.STARTING and not hist.redeemed:
            assert state is S.FAULT
            assert after.fault_kind == "link"
            assert any(isinstance(a, StopLink) for a in actions)

        # A stall while emitting (interlock D1, ruling 1, added after review): a Tick more
        # than max_tick_gap_s after the previous one, by this search's own record, in
        # STARTING or ENGRAVING. (No previous Tick at all counts as a stall too: the safe
        # reading, as row 33 takes it.) Once the link may be sending chunks, the stall stops
        # it and ends the job; before redemption it spends the permit. Either way no further
        # chunk can be started: the gate never reaches ENGRAVING and the permit can never be
        # redeemed again, until a new gesture has issued a new permit.
        # A Tick marked stalled (the link caught a stall by its own guard) is a stall
        # whatever its time (added for the owner's ruling 7 of 2026-11-16).
        stalled_now = (
            isinstance(event, Tick)
            and was in (S.STARTING, S.ENGRAVING)
            and (
                event.stalled
                or hist.tick_at is None
                or now - hist.tick_at > self.cfg.max_tick_gap_s
            )
        )
        self.stalls_while_emitting += stalled_now
        if stalled_now and (was is S.ENGRAVING or hist.redeemed):
            assert state is S.SPENT
            assert actions == (
                StopLink("stalled"),
                Report("interrupted", "The station stalled while engraving."),
            )
        if stalled_now or hist.stalled:
            assert state is not S.ENGRAVING
            if hist.permit is not None:
                assert clone(after).redeem(hist.permit, hist.permit.job_digest, now) is False

        # A stop press is never lost (ruling 2, added after review): in STARTING as in
        # ENGRAVING, a DOWN after the pedal came up from the hold stops the laser, and a
        # stuck or unstable pedal stops it and faults. Since the owner's decision of
        # 2026-11-16 the laser starts on the release, so the pedal has always come up by
        # then, and every press in STARTING or ENGRAVING stops it.
        if was in (S.STARTING, S.ENGRAVING):
            assert hist.came_up
        if was in (S.STARTING, S.ENGRAVING) and kind is K.DOWN and hist.came_up:
            assert state is S.SPENT
            assert actions == (StopLink("pedal"), Report("interrupted", "Stopped with the pedal."))
        if was in (S.STARTING, S.ENGRAVING) and kind in (K.STUCK, K.UNSTABLE):
            assert state is S.FAULT
            assert after.fault_kind == "pedal"
            assert any(isinstance(a, StopLink) for a in actions)
        # A job that cannot be stopped by the pedal must not keep running (the owner's
        # ruling 9 of 2026-11-16): a LOST or SLOW reading in STARTING or ENGRAVING stops the
        # link and spends the job, with the stall's sentence when the ticks show a stall.
        if was in (S.STARTING, S.ENGRAVING) and kind in (K.LOST, K.SLOW):
            assert state is S.SPENT
            late = hist.tick_at is None or now - hist.tick_at > self.cfg.max_tick_gap_s
            assert actions == (
                (StopLink("stalled"), Report("interrupted", STALLED_WHILE_ENGRAVING))
                if late
                else (StopLink("pedal unreadable"), Report("interrupted", PEDAL_UNREADABLE))
            )
        # ARMED only by an Offer in IDLE or a local Offer, or back from the states above.
        if state is S.ARMED and was is not S.ARMED:
            if was in (S.PREVIEW, S.HOLDING, S.RELEASING):
                assert any(isinstance(a, StopLink) for a in actions)
            elif was is S.STARTING:
                assert isinstance(event, EngraveRefused)
            else:
                assert isinstance(event, Offer)
                assert was is S.IDLE or (was is S.SPENT and event.origin == "local")
                assert after.job_digest == event.job_digest
        # IDLE only by the laser being switched on fresh; OFFLINE only by it going away.
        if state is S.IDLE and was is not S.IDLE:
            assert was is S.OFFLINE
            assert isinstance(event, Attached)
            assert event.fresh
        if state is S.OFFLINE and was is not S.OFFLINE:
            assert isinstance(event, Detached)

        # The job digest never changes between ARMED and SPENT.
        if gate.job_digest is not None and after.job_digest is not None:
            assert after.job_digest == gate.job_digest

        # Every way out of the lit states stops the link, except the laser finishing by
        # itself or being switched off.
        if was in LIT and state not in LIT and not isinstance(event, (EngraveFinished, Detached)):
            assert any(isinstance(a, StopLink) for a in actions), label
        if isinstance(event, Shutdown):
            assert StopLink("shutdown") in actions
        # Leaving an engraving that has started, other than by finishing, is reported.
        if was is S.ENGRAVING and state is not S.ENGRAVING:
            told = "done" if isinstance(event, EngraveFinished) else "interrupted"
            assert any(isinstance(a, Report) and a.kind == told for a in actions)

        # History for the next configuration.
        tap_seen = state in LIT and (hist.tap_seen or kind is K.TAP)
        attached_at = hist.attached_at
        if isinstance(event, Attached) and was is S.OFFLINE:
            attached_at = now
        if state is S.OFFLINE:
            attached_at = None

        # After STARTING or ENGRAVING, ARMED again only through Detached, a fresh
        # Attached and an Offer, or through a local Offer. (EngraveRefused is the one
        # way back that the table allows: nothing was sent that could emit.)
        after_job = hist.after_job
        left_emitting = was in (S.STARTING, S.ENGRAVING) and state not in (S.STARTING, S.ENGRAVING)
        if left_emitting and not isinstance(event, EngraveRefused):
            after_job = "detached" if isinstance(event, Detached) else "burned"
        elif after_job == "burned" and isinstance(event, Detached):
            after_job = "detached"
        elif after_job == "detached" and isinstance(event, Attached) and event.fresh:
            after_job = "fresh"
        if state is S.ARMED and was not in JOB_STATES:
            local = isinstance(event, Offer) and event.origin == "local"
            assert local or after_job in ("none", "fresh"), (label, after_job)
            after_job = "none"

        permit, permit_live = hist.permit, hist.permit_live
        if starts:
            # At most one permit is outstanding: the one before can no longer be used.
            if permit is not None:
                assert permit.nonce != starts[0].permit.nonce
                assert clone(after).redeem(permit, permit.job_digest, now) is False
            permit, permit_live = starts[0].permit, True
            self.permits_issued += 1
        elif state is not S.STARTING or stalled_now:
            permit_live = False
        emitting = state in (S.STARTING, S.ENGRAVING)
        hold_at = hist.hold_at if state is S.RELEASING else None
        if state is S.RELEASING and was is not S.RELEASING:
            hold_at = now
        return History(
            tap_seen,
            after_job,
            attached_at,
            permit,
            permit_live,
            tick_at=now if isinstance(event, Tick) else hist.tick_at,
            redeemed=hist.redeemed and state is S.STARTING and not starts,
            stalled=(hist.stalled or stalled_now) and emitting and not starts,
            # Changed for the owner's decision of 2026-11-16: the release that issued the
            # permit is the pedal coming up.
            came_up=emitting
            and (
                bool(starts) or hist.came_up or (kind is K.UP and was in (S.STARTING, S.ENGRAVING))
            ),
            hold_at=hold_at,
            held=hist.held or (self.skip is not None and kind is K.HOLD),
        )

    def check_shut_down(self, gate, after, actions, now, hist) -> None:
        """After Shutdown the state is unchanged and nothing more can come out, except
        that Detached still goes OFFLINE (row 1; changed after review, D2)."""
        assert after.state is gate.state
        assert after.job_digest == gate.job_digest
        for label, event in alphabet(now) + alphabet(now + 1.0):
            closed = clone(after)
            expected, state = after_shutdown(closed, label)
            assert closed.handle(event) == expected, label
            assert closed.state is state, label
            if state is S.OFFLINE:
                assert closed.job_digest is None
            if hist.permit is not None:
                assert closed.redeem(hist.permit, hist.permit.job_digest, now) is False
        if hist.permit is not None:
            assert after.redeem(hist.permit, hist.permit.job_digest, now) is False

    def audit_ages(self, gate: Gate, now: float, hist: History) -> None:
        """Check the abstraction: a remembered time that is past every deadline can be
        any amount older without changing a single outcome."""
        memory = vars(gate)
        for name in self.names:
            value = memory[name]
            stamp = value.issued_at if type(value) is Permit else value
            if type(stamp) is not float or now - stamp < self.old:
                continue
            for older in (1.0, 50.0):
                twin = clone(gate)
                if type(value) is Permit:
                    twin.__dict__[name] = replace(value, issued_at=stamp - older)
                else:
                    twin.__dict__[name] = stamp - older
                assert self.key(twin, now, hist) == self.key(gate, now, hist)
                for label, event in alphabet(now):
                    one, two = clone(gate), clone(twin)
                    assert plain(one.handle(event)) == plain(two.handle(event)), (name, label)
                    assert self.key(one, now, hist) == self.key(two, now, hist), (name, label)
            self.audited += 1

    def quiet_reach(self, start_states: set[GateState]) -> set[GateState]:
        """Every state reachable from the given ones without one event from the pedal."""
        todo = [n for n, state in enumerate(self.states) if state in start_states]
        reached = set(todo)
        while todo:
            for successor in self.quiet_edges[todo.pop()]:
                if successor not in reached:
                    reached.add(successor)
                    todo.append(successor)
        return {self.states[n] for n in reached}


@pytest.mark.slow
@pytest.mark.parametrize("name", SEARCH_CONFIGS)
def test_exhaustive_search_of_the_real_gate(name):
    search = Search(SEARCH_CONFIGS[name])
    search.run()

    print(
        f"\ninterlock search [{name}]: {len(search.index)} configurations, "
        f"{search.transitions} transitions, {search.permits_issued} permits issued, "
        f"{search.redeemed} redeemed, {search.audited} age audits"
    )

    # The search went everywhere: every state, both faults, and all the way to the beam.
    assert set(search.states) == set(GateState)
    assert search.fault_kinds == {"pedal", "link"}
    assert search.permits_issued > 0
    assert search.redeemed > 0
    assert search.audited > 0
    assert search.stalls_while_emitting > 0  # the stall rows were reached (ruling 1)
    # The release window was met on every side (the owner's decision of 2026-11-16).
    assert search.releases_in_time > 0
    assert search.releases_too_late > 0
    assert search.releases_after_a_stall > 0  # added for the verifiers' defect D3 of 2026-11-17
    if search.cfg.max_tick_gap_s >= 1.0:
        # With max_tick_gap_s under the search's one-second step, every Tick after time has
        # passed is a stall, and the stall row wins over the end of the window.
        assert search.windows_ended_by_tick > 0
    assert len(search.index) > 10_000

    # No sequence of events that the pedal did not cause reaches PREVIEW, HOLDING,
    # STARTING or ENGRAVING from ARMED, or from anywhere else outside them.
    quiet = search.quiet_reach({S.ARMED})
    assert quiet.isdisjoint(LIT)
    assert S.OFFLINE in quiet
    assert search.quiet_reach(set(GateState) - LIT).isdisjoint(LIT)
    # And the check can tell: with the pedal, the same search does get there.
    assert search.quiet_reach({S.PREVIEW}) >= {S.PREVIEW, S.ARMED, S.OFFLINE}


# Restricted alphabets, added for the owner's decision of 2026-11-16 (fire on the release).
# The same search and every check above, with some pedal events left out. None of these may
# ever give a permit.


def _no_release_after_a_hold(label: str, hist: History) -> bool:
    """The pedal never comes up once a hold has completed: a lasting short."""
    return hist.held and label.startswith("Pedal(up,")


def _taps_only(label: str, hist: History) -> bool:
    return label.startswith("Pedal(") and not label.startswith("Pedal(tap,")


def _no_tap(label: str, hist: History) -> bool:
    return label.startswith("Pedal(tap,")


RESTRICTED: dict[str, tuple[Skip, set[GateState]]] = {
    # name: (what is left out, states the search must still reach)
    "the pedal never comes up after a hold": (
        _no_release_after_a_hold,
        {S.PREVIEW, S.HOLDING, S.RELEASING},
    ),
    "taps alone": (_taps_only, {S.PREVIEW}),
    "no tap": (_no_tap, {S.ARMED}),
}


@pytest.mark.slow
@pytest.mark.parametrize("config", SEARCH_CONFIGS)
@pytest.mark.parametrize("restriction", RESTRICTED)
def test_exhaustive_search_with_a_restricted_pedal_never_fires(restriction, config):
    skip, reached = RESTRICTED[restriction]
    search = Search(SEARCH_CONFIGS[config], skip=skip)
    search.run()
    print(
        f"\ninterlock search [{config}, {restriction}]: {len(search.index)} configurations, "
        f"{search.transitions} transitions, {search.permits_issued} permits issued"
    )
    states = set(search.states)
    assert reached <= states
    assert search.permits_issued == 0
    assert search.redeemed == 0
    assert states.isdisjoint({S.STARTING, S.ENGRAVING})


def test_offline_clears_pedal_up_history_so_fault_at_next_power_on_needs_its_own_up():
    """Regression: _enter(OFFLINE) must clear _pedal_up_since and _last_tick_at. Otherwise an
    UP seen before power-off let an UNSTABLE burst at the next power-on refresh _pedal_up_since
    and auto-clear FAULT ('pedal') 5 s later without ever seeing the pedal UP again."""
    rig = Rig().to_idle()
    rig.pedal(K.UP, clean=True)
    rig.send(Detached)
    assert rig.gate.state is S.OFFLINE

    rig.wait(10.0)
    rig.send(Attached, fresh=True)
    assert rig.gate.state is S.IDLE
    rig.pedal(K.UNSTABLE)
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "pedal"

    # 10 s of ticks without any UP event must never clear the pedal fault.
    rig.run(10.0)
    assert rig.gate.state is S.FAULT
    assert rig.gate.fault_kind == "pedal"

    # Once the pedal actually comes UP cleanly and stays quiet for 5 s, it clears to SPENT.
    rig.pedal(K.UP, clean=True)
    rig.run(5.1)
    assert rig.gate.state is S.SPENT
