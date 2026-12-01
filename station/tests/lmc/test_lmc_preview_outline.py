"""Tests for box + design outline red preview across planner, compiler, verifier, and station."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

from laserstation.errors import PlanError
from laserstation.geometry.profile import ProfileLimits, parse_profile_svg
from laserstation.jobs.planner import (
    MAX_PREVIEW_CONTOUR_JUMPS,
    PlanLimits,
    check_plan,
    make_plan,
    plan_from_json,
    plan_to_json,
)
from laserstation.lmc import compiler, verify
from laserstation.lmc.opcodes import LIST_PREVIEW
from laserstation.lmc.packets import iter_packet
from laserstation.model import (
    ControllerSettings,
    FieldCalibration,
    JigCalibration,
    Job,
    JobState,
    LaserParams,
    MaterialProfile,
    PassSpec,
)
from laserstation.station import (
    _check_inside_engrave_window,
    _check_marks_inside_outline,
    _effective_controller,
)

JIG = JigCalibration(
    face_width_mm=90.0,
    face_height_mm=90.0,
    centre_mm=(0.0, 0.0),
    rotation_deg=0.0,
    engrave_window_mm=(1.0, 1.0, 89.0, 89.0),
)
FIELD = FieldCalibration()
LIMITS = PlanLimits()
SETTINGS = ControllerSettings(preview_outline=True)
PROFILE = MaterialProfile(
    name="gold",
    display_name="Gold",
    lamp="gold",
    led_rgb=(1.0, 0.7, 0.0),
    calibrated=True,
    passes=(PassSpec("fill", "hatch", LaserParams(50.0, 1200.0, 45.0), line_spacing_mm=0.1),),
)
JOB = Job(
    id="j1",
    attempt=1,
    source="local",
    kind="order",
    label="AB",
    order_ref="",
    material="gold",
    artwork_sha256="0" * 64,
    state=JobState.QUEUED,
    created_at="2026-11-30T00:00:00Z",
)
WINDOW = ProfileLimits(
    face_width_mm=JIG.face_width_mm,
    face_height_mm=JIG.face_height_mm,
    engrave_window_mm=JIG.engrave_window_mm,
)


def svg_doc(body: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90" '
        f'data-engraving-profile="1">{body}</svg>\n'
    ).encode("ascii")


def diamond_and_o_svg() -> bytes:
    # A diamond + a hollow square ring (simulates two characters like "AO")
    diamond = '<path d="M20 45 L30 30 L40 45 L30 60 Z"/>'
    ring = '<path fill-rule="evenodd" d="M50 30 H70 V60 H50 Z M55 35 H65 V55 H55 Z"/>'
    return svg_doc(diamond + ring)


def test_box_plus_outline_plans_roundtrips_compiles_and_verifies() -> None:
    artwork = parse_profile_svg(diamond_and_o_svg(), WINDOW)
    plan = make_plan(JOB, artwork, PROFILE, JIG, FIELD, LIMITS)

    # Bounding box is kept AND design contours (diamond + ring exterior + hole) are present.
    assert len(plan.preview) == 4
    assert len(plan.preview_contours) == 3
    assert sum(len(r) + 1 for r in plan.preview_contours) <= MAX_PREVIEW_CONTOUR_JUMPS

    # Strict JSON round-trip preserves contours and digest.
    raw = plan_to_json(plan)
    reloaded = plan_from_json(raw)
    assert reloaded == plan
    check_plan(reloaded, LIMITS, FIELD)
    _check_marks_inside_outline(reloaded)
    _check_inside_engrave_window(reloaded, JIG, FIELD)

    # Compile and independently verify box + contours preview.
    preview_job = compiler.compile_preview(reloaded, FIELD, SETTINGS)
    report = verify.verify_preview(preview_job, FIELD, SETTINGS, plan=reloaded)
    assert report.marks == 0
    assert report.jumps > 8

    # Only preview-safe non-emitting opcodes anywhere in preview bytes.
    for chunk in preview_job.chunks:
        for packet in chunk.packets:
            for opcode, _ in iter_packet(packet):
                assert opcode in LIST_PREVIEW

    # Verifier strictly distinguishes preview_outline=True vs False.
    box_only_settings = replace(SETTINGS, preview_outline=False)
    with pytest.raises(PlanError):
        verify.verify_preview(preview_job, FIELD, box_only_settings, plan=reloaded)

    box_only_job = compiler.compile_preview(reloaded, FIELD, box_only_settings)
    verify.verify_preview(box_only_job, FIELD, box_only_settings, plan=reloaded)
    with pytest.raises(PlanError):
        verify.verify_preview(box_only_job, FIELD, SETTINGS, plan=reloaded)


def test_plain_rectangle_skips_redundant_contours_and_keeps_stream_mode() -> None:
    rect_svg = svg_doc('<path d="M30 25 L45 25 L45 35 L30 35 Z"/>')
    plan = make_plan(JOB, parse_profile_svg(rect_svg, WINDOW), PROFILE, JIG, FIELD, LIMITS)
    assert plan.preview_contours == ()
    assert b"preview_contours" not in plan_to_json(plan)

    stream_settings = replace(SETTINGS, preview_mode="stream", preview_speed_mm_s=1000.0)
    preview_job = compiler.compile_preview(plan, FIELD, stream_settings)
    assert len(preview_job.chunks) == 4
    verify.verify_preview(preview_job, FIELD, stream_settings, plan=plan)


def test_dense_multi_shape_artwork_simplifies_within_packet_budget() -> None:
    # 36 octagonal shapes in a 6x6 grid (simulates intricate artwork or dense text)
    parts: list[str] = []
    for r in range(6):
        for c in range(6):
            cx, cy, rad = 15.0 + c * 11.0, 15.0 + r * 11.0, 3.5
            pts = [
                (
                    cx + rad * math.cos(2 * math.pi * k / 12),
                    cy + rad * math.sin(2 * math.pi * k / 12),
                )
                for k in range(12)
            ]
            d = "M" + " L".join(f"{x:.2f} {y:.2f}" for x, y in pts) + " Z"
            parts.append(f'<path d="{d}"/>')
    plan = make_plan(
        JOB, parse_profile_svg(svg_doc("".join(parts)), WINDOW), PROFILE, JIG, FIELD, LIMITS
    )

    assert len(plan.preview_contours) >= 1
    assert sum(len(r) + 1 for r in plan.preview_contours) <= MAX_PREVIEW_CONTOUR_JUMPS
    preview_job = compiler.compile_preview(plan, FIELD, SETTINGS)
    verify.verify_preview(preview_job, FIELD, SETTINGS, plan=plan)


def test_tampered_contour_outside_bounding_box_is_refused() -> None:
    artwork = parse_profile_svg(diamond_and_o_svg(), WINDOW)
    plan = make_plan(JOB, artwork, PROFILE, JIG, FIELD, LIMITS)
    bad_ring = ((40.0, 40.0), (42.0, 40.0), (41.0, 42.0))
    tampered = replace(plan, preview_contours=(bad_ring,))
    with pytest.raises(PlanError, match="outside the red bounding box"):
        _check_marks_inside_outline(tampered)


def test_preview_tolerance_and_outline_toggle_compile_and_verify() -> None:
    # A 48-point circle gives different vertex counts for Fast (0.6 mm) vs Detailed (0.12 mm).
    pts = [
        (45.0 + 18.0 * math.cos(2 * math.pi * k / 48), 45.0 + 18.0 * math.sin(2 * math.pi * k / 48))
        for k in range(48)
    ]
    circle_svg = svg_doc('<path d="M' + " L".join(f"{x:.2f} {y:.2f}" for x, y in pts) + ' Z"/>')
    artwork = parse_profile_svg(circle_svg, WINDOW)

    box_only_plan = make_plan(JOB, artwork, PROFILE, JIG, FIELD, LIMITS, preview_outline=False)
    assert box_only_plan.preview_contours == ()
    fast_settings = replace(SETTINGS, preview_speed_mm_s=6000.0, preview_outline=False)
    box_preview = compiler.compile_preview(box_only_plan, FIELD, fast_settings)
    # SafeLink verifies with base station settings (preview_outline=True, speed=3000): must pass.
    verify.verify_preview(box_preview, FIELD, SETTINGS, plan=box_only_plan)

    fast_plan = make_plan(JOB, artwork, PROFILE, JIG, FIELD, LIMITS, preview_tolerance_mm=0.6)
    detailed_plan = make_plan(JOB, artwork, PROFILE, JIG, FIELD, LIMITS, preview_tolerance_mm=0.12)
    fast_pts = sum(len(r) for r in fast_plan.preview_contours)
    detailed_pts = sum(len(r) for r in detailed_plan.preview_contours)
    assert 0 < fast_pts < detailed_pts

    fast_outline_settings = replace(SETTINGS, preview_speed_mm_s=6000.0, preview_outline=True)
    fast_preview = compiler.compile_preview(fast_plan, FIELD, fast_outline_settings)
    verify.verify_preview(fast_preview, FIELD, SETTINGS, plan=fast_plan)


def test_station_effective_controller_overlays_preview_and_respects_station_cap() -> None:
    base_on = ControllerSettings(preview_speed_mm_s=1000.0, preview_outline=True)
    tuned = _effective_controller(base_on, '{"speed_mm_s":6000,"outline":false,"tolerance_mm":0.6}')
    assert tuned.preview_speed_mm_s == 6000.0
    assert tuned.preview_outline is False
    assert tuned.preview_tolerance_mm == 0.6
    # Non-preview settings stay identical.
    assert tuned.jump_speed_mm_s == base_on.jump_speed_mm_s
    assert tuned.max_chunk_s == base_on.max_chunk_s

    # Station-level preview_outline=False cannot be turned on by a job.
    base_off = ControllerSettings(preview_speed_mm_s=1000.0, preview_outline=False)
    capped = _effective_controller(base_off, '{"speed_mm_s":5000,"outline":true}')
    assert capped.preview_speed_mm_s == 5000.0
    assert capped.preview_outline is False
