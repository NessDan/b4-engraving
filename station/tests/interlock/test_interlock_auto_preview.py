"""Tests for gate auto_preview mode: always-on red outline; pedal only fires and stops."""

from __future__ import annotations

from laserstation.interlock import (
    Attached,
    EngraveStarted,
    Gate,
    GateConfig,
    GateState,
    JournalReady,
    Offer,
    Pedal,
    PedalEvent,
    PedalEventKind,
    PreviewStatus,
    Report,
    StartEngrave,
    StartPreview,
    StopLink,
    Tick,
)

JOB = "a" * 64
K = PedalEventKind
S = GateState


def auto_gate(warmup_s: float = 15.0) -> Gate:
    cfg = GateConfig(warmup_s=warmup_s, auto_arm=True, auto_preview=True)
    return Gate(cfg)


def test_offer_in_auto_preview_starts_red_outline_immediately() -> None:
    gate = auto_gate(warmup_s=15.0)
    gate.handle(Attached(0.0, fresh=True))
    actions = gate.handle(Offer(1.0, JOB, "power_on"))

    assert gate.state is S.PREVIEW
    assert gate.job_digest == JOB
    assert any(isinstance(a, StartPreview) and a.job_digest == JOB for a in actions)
    kinds = [a.kind for a in actions if isinstance(a, Report)]
    assert kinds == ["armed", "preview_on"]
    assert gate.deadline() is None


def test_local_offer_from_spent_starts_red_outline_immediately() -> None:
    gate = auto_gate(warmup_s=15.0)
    gate.handle(Attached(0.0, fresh=False))
    assert gate.state is S.SPENT

    actions = gate.handle(Offer(1.0, JOB, "local"))
    assert gate.state is S.PREVIEW
    assert any(isinstance(a, StartPreview) and a.job_digest == JOB for a in actions)
    assert gate.deadline() is None


def test_tap_never_turns_off_preview_and_preview_never_times_out() -> None:
    gate = auto_gate(warmup_s=15.0)
    gate.handle(Attached(0.0, fresh=True))
    gate.handle(Tick(1.0))
    gate.handle(Offer(1.0, JOB, "power_on"))
    assert gate.state is S.PREVIEW

    # Keep ticks within max_tick_gap_s (0.5 s) up to t = 5.0, then tap.
    t = 1.0
    while t < 5.0:
        t = round(t + 0.25, 4)
        gate.handle(Tick(t))
    tap_actions = gate.handle(Pedal(PedalEvent(K.TAP, 5.0, clean=True)))
    assert gate.state is S.PREVIEW
    assert not any(isinstance(a, StopLink) for a in tap_actions)

    # Ticking well past preview_timeout_s (60 s -> 500 s) keeps preview running endlessly.
    for _ in range(2000):
        t = round(t + 0.25, 4)
        out = gate.handle(Tick(t))
        assert gate.state is S.PREVIEW
        assert not any(isinstance(a, StopLink) for a in out)
    assert gate.deadline() is None


def test_warmup_blocks_hold_without_firing_and_hold_plus_lift_fires_after_warmup() -> None:
    gate = auto_gate(warmup_s=15.0)
    gate.handle(Attached(0.0, fresh=True))
    gate.handle(Tick(1.0))
    gate.handle(Offer(1.0, JOB, "power_on"))

    # Keep ticks fresh during warm-up and press at t = 10 s (still warming up).
    t = 1.0
    while t < 10.0:
        t = round(t + 0.2, 4)
        gate.handle(Tick(t))
        gate.handle(PreviewStatus(t, loops=5))
    early = gate.handle(Pedal(PedalEvent(K.DOWN, 10.0, clean=True)))
    assert gate.state is S.PREVIEW
    assert any(
        isinstance(a, Report) and a.kind == "hold_ignored" and "warming up" in a.detail
        for a in early
    )
    assert not any(isinstance(a, StartEngrave) for a in early)

    # Advance cleanly past 15 s warm-up.
    while t < 16.0:
        t = round(t + 0.2, 4)
        gate.handle(Tick(t))
        gate.handle(PreviewStatus(t, loops=20))

    # Clean 2 s hold + lift fires once.
    gate.handle(Pedal(PedalEvent(K.DOWN, 16.0, clean=True)))
    assert gate.state is S.HOLDING
    gate.handle(JournalReady(16.1, JOB))
    t = 16.2
    while t < 18.0:
        gate.handle(Tick(t))
        gate.handle(PreviewStatus(t, loops=25))
        t = round(t + 0.2, 4)
    gate.handle(Tick(18.0))
    gate.handle(PreviewStatus(18.0, loops=26))
    gate.handle(Pedal(PedalEvent(K.HOLD, 18.0, clean=True, held_s=2.0)))
    assert gate.state is S.RELEASING
    gate.handle(Tick(18.2))
    gate.handle(PreviewStatus(18.2, loops=27))
    fire = gate.handle(Pedal(PedalEvent(K.UP, 18.4, clean=True, held_s=2.4)))
    assert gate.state is S.STARTING
    permits = [a.permit for a in fire if isinstance(a, StartEngrave)]
    assert len(permits) == 1
    assert gate.redeem(permits[0], JOB, 18.45) is True
    gate.handle(EngraveStarted(18.5))
    assert gate.state is S.ENGRAVING

    # Pressing pedal during ENGRAVING still emergency-stops immediately.
    stop_actions = gate.handle(Pedal(PedalEvent(K.DOWN, 19.0, clean=False)))
    assert gate.state is S.SPENT
    assert any(isinstance(a, StopLink) for a in stop_actions)
