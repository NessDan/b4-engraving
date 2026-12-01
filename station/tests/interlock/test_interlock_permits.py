"""Permits: the single-use permission to engrave, and where it can be made.
Contract: docs/superpowers/specs/contracts/interlock.md, tests 6 and 8.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import laserstation
from laserstation.interlock.machine import (
    Attached,
    EngraveRefused,
    EngraveStarted,
    Gate,
    GateConfig,
    GateState,
    JournalReady,
    Offer,
    Pedal,
    PreviewStatus,
    Report,
    StartEngrave,
    Tick,
    Withdraw,
)
from laserstation.interlock.pedal import PedalEvent, PedalEventKind
from laserstation.model import Permit

K = PedalEventKind
JOB = "a" * 64
OTHER_JOB = "b" * 64
CFG = GateConfig()


class Bench:
    """A gate driven along the one path that ends in a permit."""

    def __init__(self) -> None:
        self.gate = Gate(CFG)
        self._ms = 50_000
        self.gate.handle(Attached(self.now, fresh=True))
        self.gate.handle(Offer(self.now, JOB, "power_on"))
        self.run(61.0)  # the warm-up

    @property
    def now(self) -> float:
        return self._ms / 1000.0

    def wait(self, seconds: float) -> None:
        self._ms += round(seconds * 1000)

    def run(self, seconds: float, previewing: bool = False) -> None:
        for _ in range(round(seconds * 10)):
            self.wait(0.1)
            self.gate.handle(Tick(self.now))
            if previewing:
                self.gate.handle(PreviewStatus(self.now, loops=1))

    def pedal(self, kind: PedalEventKind):
        return self.gate.handle(Pedal(PedalEvent(kind, self.now, clean=True)))

    def tap_and_hold(self) -> Permit:
        """Tap, look for 2.5 s, then press and hold for 2 s, and lift the foot half a
        second later. Returns the permit.

        Changed for the owner's decision of 2026-11-16: the laser fires on the release
        after the completed hold. The HOLD issues no permit; the release does."""
        self.pedal(K.TAP)
        self.run(2.5, previewing=True)
        self.pedal(K.DOWN)
        self.gate.handle(JournalReady(self.now, JOB))
        self.run(2.0, previewing=True)
        assert self.pedal(K.HOLD) == (Report("hold_completed", "Lift your foot to engrave."),)
        assert self.gate.state is GateState.RELEASING
        self.run(0.5, previewing=True)
        start, report = self.pedal(K.UP)
        assert isinstance(start, StartEngrave)
        assert report == Report("permit_issued")
        assert self.gate.state is GateState.STARTING
        return start.permit


def test_the_right_permit_for_the_right_job_in_time_redeems_once():
    bench = Bench()
    permit = bench.tap_and_hold()
    assert permit.job_digest == JOB
    assert permit.issued_at == bench.now
    assert len(permit.nonce) == 32
    assert bench.gate.redeem(permit, JOB, bench.now) is True


def test_a_wrong_digest_is_refused_and_spends_the_permit():
    bench = Bench()
    permit = bench.tap_and_hold()
    assert bench.gate.redeem(permit, OTHER_JOB, bench.now) is False
    # A failed attempt that names the outstanding permit uses it up.
    assert bench.gate.redeem(permit, JOB, bench.now) is False


def test_a_permit_rewritten_for_another_job_is_refused():
    bench = Bench()
    permit = bench.tap_and_hold()
    rewritten = replace(permit, job_digest=OTHER_JOB)
    assert bench.gate.redeem(rewritten, OTHER_JOB, bench.now) is False
    assert bench.gate.redeem(permit, JOB, bench.now) is False  # same nonce: spent

    # The other way round: the right job is named, but the permit says another.
    bench = Bench()
    permit = bench.tap_and_hold()
    assert bench.gate.redeem(replace(permit, job_digest=OTHER_JOB), JOB, bench.now) is False
    assert bench.gate.redeem(permit, JOB, bench.now) is False


def test_a_stale_permit_is_refused():
    bench = Bench()
    permit = bench.tap_and_hold()
    bench.wait(1.001)  # permit_ttl_s is 1.0
    assert bench.gate.redeem(permit, JOB, bench.now) is False
    assert bench.gate.redeem(permit, JOB, permit.issued_at) is False  # and it is spent


def test_a_permit_is_good_up_to_and_including_its_time_to_live():
    bench = Bench()
    permit = bench.tap_and_hold()
    assert bench.gate.redeem(permit, JOB, permit.issued_at + CFG.permit_ttl_s) is True


def test_a_permit_cannot_be_redeemed_before_it_was_issued_or_at_no_time_at_all():
    for when in (-0.5, float("nan"), float("inf")):
        bench = Bench()
        permit = bench.tap_and_hold()
        assert bench.gate.redeem(permit, JOB, permit.issued_at + when) is False


def test_a_permit_with_a_later_issue_time_written_into_it_is_refused():
    bench = Bench()
    permit = bench.tap_and_hold()
    bench.wait(5.0)
    refreshed = replace(permit, issued_at=bench.now)
    assert bench.gate.redeem(refreshed, JOB, bench.now) is False


def test_a_replayed_permit_is_refused():
    bench = Bench()
    permit = bench.tap_and_hold()
    assert bench.gate.redeem(permit, JOB, bench.now) is True
    assert bench.gate.redeem(permit, JOB, bench.now) is False
    assert bench.gate.redeem(replace(permit), JOB, bench.now) is False  # an equal copy


def test_a_forged_nonce_is_refused_and_does_not_spend_the_real_permit():
    bench = Bench()
    permit = bench.tap_and_hold()
    for nonce in ("f" * 32, "", permit.nonce.upper() + "0", None):
        forged = Permit(JOB, permit.issued_at, nonce)
        assert bench.gate.redeem(forged, JOB, bench.now) is False
    assert bench.gate.redeem(permit, JOB, bench.now) is True


def test_things_that_are_not_permits_are_refused():
    bench = Bench()
    permit = bench.tap_and_hold()
    for thing in (None, permit.nonce, (JOB, permit.issued_at, permit.nonce), object()):
        assert bench.gate.redeem(thing, JOB, bench.now) is False
    assert bench.gate.redeem(permit, JOB, bench.now) is True


def test_no_permit_exists_before_the_hold_completes():
    bench = Bench()
    made_up = Permit(JOB, bench.now, "0" * 32)
    assert bench.gate.redeem(made_up, JOB, bench.now) is False  # ARMED
    bench.pedal(K.TAP)
    bench.run(2.5, previewing=True)
    assert bench.gate.redeem(made_up, JOB, bench.now) is False  # PREVIEW
    bench.pedal(K.DOWN)
    assert bench.gate.state is GateState.HOLDING
    assert bench.gate.redeem(made_up, JOB, bench.now) is False  # HOLDING
    # Added for the owner's decision of 2026-11-16: the completed hold makes no permit
    # either; only the release does.
    bench.gate.handle(JournalReady(bench.now, JOB))
    bench.run(2.0, previewing=True)
    bench.pedal(K.HOLD)
    assert bench.gate.state is GateState.RELEASING
    assert bench.gate.redeem(made_up, JOB, bench.now) is False  # RELEASING


def test_a_permit_redeemed_in_the_wrong_state_is_refused():
    # The link said it started without redeeming. Changed after review (interlock D7, the
    # designer's ruling 2 of 2026-11-16): that once took the gate to ENGRAVING; it is now a
    # link fault. Either way the permit can no longer be redeemed.
    bench = Bench()
    permit = bench.tap_and_hold()
    bench.gate.handle(EngraveStarted(bench.now))
    assert bench.gate.state is GateState.FAULT
    assert bench.gate.fault_kind == "link"
    assert bench.gate.redeem(permit, JOB, bench.now) is False

    # Engraving: the permit was redeemed, and cannot be redeemed again.
    bench = Bench()
    permit = bench.tap_and_hold()
    assert bench.gate.redeem(permit, JOB, bench.now) is True
    bench.gate.handle(EngraveStarted(bench.now))
    assert bench.gate.state is GateState.ENGRAVING
    assert bench.gate.redeem(permit, JOB, bench.now) is False

    # Back in ARMED: the link refused to start.
    bench = Bench()
    permit = bench.tap_and_hold()
    bench.gate.handle(EngraveRefused(bench.now, "not ready"))
    assert bench.gate.state is GateState.ARMED
    assert bench.gate.redeem(permit, JOB, bench.now) is False


def test_a_permit_redeemed_after_a_withdraw_is_refused():
    # Withdrawn while the permit was out and not yet redeemed.
    bench = Bench()
    permit = bench.tap_and_hold()
    bench.gate.handle(Withdraw(bench.now, "cancelled by the owner"))
    assert bench.gate.state is GateState.SPENT
    assert bench.gate.redeem(permit, JOB, bench.now) is False

    # Withdrawn after the link refused the start.
    bench = Bench()
    permit = bench.tap_and_hold()
    bench.gate.handle(EngraveRefused(bench.now, "not ready"))
    bench.gate.handle(Withdraw(bench.now, "cancelled by the owner"))
    assert bench.gate.state is GateState.SPENT
    assert bench.gate.redeem(permit, JOB, bench.now) is False


def test_a_withdraw_during_the_hold_means_no_permit_is_ever_issued():
    bench = Bench()
    bench.pedal(K.TAP)
    bench.run(2.5, previewing=True)
    bench.pedal(K.DOWN)
    bench.gate.handle(JournalReady(bench.now, JOB))
    bench.run(1.0, previewing=True)
    bench.gate.handle(Withdraw(bench.now, "cancelled by the owner"))
    bench.run(1.0, previewing=True)
    assert bench.pedal(K.HOLD) == ()
    assert bench.gate.state is GateState.SPENT

    # Added for the owner's decision of 2026-11-16: withdrawn after the hold completed and
    # before the release, the release gives no permit either.
    bench = Bench()
    bench.pedal(K.TAP)
    bench.run(2.5, previewing=True)
    bench.pedal(K.DOWN)
    bench.gate.handle(JournalReady(bench.now, JOB))
    bench.run(2.0, previewing=True)
    bench.pedal(K.HOLD)
    assert bench.gate.state is GateState.RELEASING
    bench.gate.handle(Withdraw(bench.now, "cancelled by the owner"))
    assert bench.pedal(K.UP) == ()
    assert bench.gate.state is GateState.SPENT


def test_two_permits_from_two_runs_are_different_and_only_the_second_is_good():
    bench = Bench()
    first = bench.tap_and_hold()
    bench.gate.handle(EngraveRefused(bench.now, "not ready"))
    bench.run(1.0)
    second = bench.tap_and_hold()
    assert first.nonce != second.nonce
    assert bench.gate.redeem(first, JOB, bench.now) is False
    assert bench.gate.redeem(replace(first, issued_at=second.issued_at), JOB, bench.now) is False
    assert bench.gate.redeem(second, JOB, bench.now) is True


def test_a_permit_from_one_gate_is_no_good_at_another():
    here, there = Bench(), Bench()
    permit_here = here.tap_and_hold()
    permit_there = there.tap_and_hold()
    assert there.gate.redeem(permit_here, JOB, there.now) is False
    assert there.gate.redeem(permit_there, JOB, there.now) is True


def test_nonces_do_not_repeat():
    nonces = set()
    for _ in range(50):
        permit = Bench().tap_and_hold()
        assert int(permit.nonce, 16) >= 0
        nonces.add(permit.nonce)
    assert len(nonces) == 50


# ------------------------------------------------------------ a static check (test 8)

PACKAGE = Path(laserstation.__file__).parent
MACHINE = PACKAGE / "interlock" / "machine.py"


def calls_named(tree: ast.AST, name: str) -> list[ast.Call]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = node.func
            called = getattr(target, "id", None) or getattr(target, "attr", None)
            if called == name:
                found.append(node)
    return found


def test_permit_is_constructed_only_inside_interlock_machine():
    makers = {}
    aliases = []
    copies = []
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        made = calls_named(tree, "Permit")
        if made:
            makers[path] = len(made)
        for node in ast.walk(tree):
            # Importing Permit under another name would hide a construction from this test.
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                aliases += [
                    (path, alias.asname)
                    for alias in node.names
                    if alias.name.split(".")[-1] == "Permit"
                    and alias.asname not in (None, "Permit")
                ]
        # dataclasses.replace(permit, ...) makes a new permit too.
        for call in calls_named(tree, "replace"):
            if "permit" in ast.unparse(call).lower():
                copies.append((path, call.lineno))
    assert makers == {MACHINE: 1}
    assert aliases == []
    assert copies == []


def test_the_static_check_can_see_a_construction():
    tree = ast.parse(
        "from laserstation import model\np = model.Permit('d', 0.0, 'n')\nq = Permit()"
    )
    assert len(calls_named(tree, "Permit")) == 2
