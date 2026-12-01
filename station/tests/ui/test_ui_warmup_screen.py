"""Tests for Mini PiTFT warm-up screen: WARMING UP headline, countdown bar, no NOT ENGRAVED."""

from __future__ import annotations

from PIL import ImageChops

from laserstation.interlock import GateState
from laserstation.laserloop import LoopSnapshot
from laserstation.lmc.link import LinkMode
from laserstation.model import Job, JobState, MaterialProfile, StationMode, StationStatus
from laserstation.stationd import Live, screen_page
from laserstation.ui import display as display_module
from laserstation.ui.display import (
    LANDSCAPE_SIZE,
    render_small_frame,
    small_instruction,
    small_status_line,
)

MATERIALS = {
    "gold": MaterialProfile("gold", "Gold anodized", "gold", (1.0, 0.6, 0.0), True, ()),
}


def sample_job() -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label="AB",
        order_ref="web",
        material="gold",
        artwork_sha256="0" * 64,
        state=JobState.PREVIEWING,
        created_at="2026-11-30T00:00:00Z",
    )


def test_warmup_screen_shows_warming_up_even_when_pedal_pressed_during_warmup() -> None:
    status = StationStatus(
        mode=StationMode.PREVIEW,
        message="Not yet: the laser is warming up, so let go and hold again after the wait.",
        job=sample_job(),
        laser_connected=True,
        warming_up=True,
        seconds_left=11.2,
        notice="Not yet: the laser is warming up, so let go and hold again after the wait.",
    )
    assert small_instruction(status, MATERIALS) == "WARMING UP"
    line = small_status_line(status)
    assert "RED BOX ON" in line
    assert "12 S" in line

    # Layout has a real countdown bar and frames visibly shrink as seconds_left drops.
    layout = display_module._small_layout(status, LANDSCAPE_SIZE, MATERIALS)
    assert layout.bar is not None
    f_start = render_small_frame(status, "now", materials=MATERIALS, warmup_s=15.0)
    f_low = render_small_frame(
        StationStatus(
            mode=StationMode.PREVIEW,
            message="",
            job=sample_job(),
            laser_connected=True,
            warming_up=True,
            seconds_left=2.0,
        ),
        "now",
        materials=MATERIALS,
        warmup_s=15.0,
    )
    assert ImageChops.difference(f_start, f_low).getbbox() is not None


def test_pedal_fault_still_overrides_warmup_headline() -> None:
    status = StationStatus(
        mode=StationMode.PREVIEW,
        message="",
        job=sample_job(),
        laser_connected=True,
        warming_up=True,
        pedal_ignored=True,
        seconds_left=10.0,
    )
    assert small_instruction(status, MATERIALS) == "LASER OFF AND ON"


def test_screen_page_uses_real_warmup_countdown_not_preview_timeout() -> None:
    base = StationStatus(
        mode=StationMode.PREVIEW,
        message="",
        job=sample_job(),
        laser_connected=True,
        warming_up=True,
        seconds_left=12.0,
        notice="Not yet: the laser is warming up, so let go and hold again after the wait.",
    )
    # Even if snapshot.deadline were 60 s ahead, screen_page must show warmup_left_s.
    snap = LoopSnapshot(
        heartbeat=10.0,
        gate_state=GateState.PREVIEW,
        fault_kind=None,
        job_digest="a" * 64,
        deadline=70.0,
        seconds_left=60.0,
        link_mode=LinkMode.PREVIEW,
        progress=None,
        warmup_left_s=10.0,
        stopped=False,
    )
    shown = screen_page(Live(base, snap, None, None, now=10.2), late_s=1.0)
    assert isinstance(shown, StationStatus)
    assert shown.warming_up is True
    assert shown.seconds_left == 9.8

    # The instant warmup_left_s hits 0, warming_up becomes False and stale warmup notice is cleared.
    snap_done = LoopSnapshot(
        heartbeat=20.0,
        gate_state=GateState.PREVIEW,
        fault_kind=None,
        job_digest="a" * 64,
        deadline=None,
        seconds_left=None,
        link_mode=LinkMode.PREVIEW,
        progress=None,
        warmup_left_s=0.0,
        stopped=False,
    )
    ready = screen_page(Live(base, snap_done, None, None, now=20.0), late_s=1.0)
    assert isinstance(ready, StationStatus)
    assert ready.warming_up is False
    assert ready.notice == ""
    assert small_instruction(ready, MATERIALS) == "RED BOX ON"
    assert small_status_line(ready)[0] == "HOLD, THEN LIFT"
