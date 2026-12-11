"""Tests for laserstation.jobs.planner: artwork and a material profile in, a laser plan out.

What the planner writes is burned into metal at the power and speed it says, so the small
cases are worked by hand and compared exactly.

The hand case used throughout: a 2 mm square on the face, FACE x 35..37, y 25..27, hatched
at 0.5 mm, angle 0, both directions, 50 % power, 1000 mm/s, 45 kHz.

- Hatch lines lie at y = (k + 0.5) * 0.5: y = 25.25 (k = 50), 25.75 (51), 26.25 (52) and
  26.75 (53). Odd lines run right to left.
- The default jig maps FACE (x, y) to FIELD (x - 40, 30.5 - y). So the four lines are
  (-5, 5.25) -> (-3, 5.25), (-3, 4.75) -> (-5, 4.75), (-5, 4.25) -> (-3, 4.25) and
  (-3, 3.75) -> (-5, 3.75).
- Marked: 4 lines of 2 mm = 8 mm.
- Jumps: from the field centre to (-5, 5.25) is 7.25 mm (5, 5.25, 7.25 is a right
  triangle: 25 + 27.5625 = 52.5625); three 0.5 mm steps between lines; and from (-5, 3.75)
  back to the centre is 6.25 mm (3.75, 5, 6.25). 15 mm in all.
- Time: 8 mm / 1000 mm/s + 15 mm / 2000 mm/s = 0.008 + 0.0075 = 0.0155 s.
- Dose: 20 W x 50 / 100 / (1000 mm/s x 0.5 mm) = 10 / 500 = 0.02 J/mm2.
- Preview: the square's corners (35, 25), (37, 25), (37, 27), (35, 27) map to (-5, 5.5),
  (-3, 5.5), (-3, 3.5), (-5, 3.5).
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import math

import pytest

from laserstation.errors import ArtworkError, PlanError
from laserstation.geometry import FaceToField, Region, hatch
from laserstation.jobs.planner import (
    MAX_PATH_POINTS,
    PlanLimits,
    assemble_plan,
    check_plan,
    hatch_dose,
    line_energy,
    make_plan,
    pass_dose,
    plan_digest,
    plan_from_json,
    plan_to_json,
)
from laserstation.lmc.compiler import compile_mark
from laserstation.lmc.verify import verify_mark
from laserstation.model import (
    Artwork,
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    FilledPath,
    JigCalibration,
    Job,
    JobState,
    LaserParams,
    MarkLimits,
    MarkPath,
    MaterialProfile,
    PassSpec,
    PlanPass,
)

# ------------------------------------------------------------------------- fixtures

FILL = LaserParams(power_pct=50.0, speed_mm_s=1000.0, frequency_khz=45.0)
HATCH = PassSpec(name="fill", kind="hatch", params=FILL, line_spacing_mm=0.5)
OUTLINE = PassSpec(
    name="outline",
    kind="contour",
    params=LaserParams(power_pct=40.0, speed_mm_s=500.0, frequency_khz=30.0),
)

JOB = Job(
    id="j_test0001",
    attempt=1,
    source="backend",
    kind="order",
    label="TAG",
    order_ref="R-1",
    material="gold",
    artwork_sha256="0" * 64,
    state=JobState.QUEUED,
    created_at="2026-11-15T00:00:00Z",
)

SQUARE = ((35.0, 25.0), (37.0, 25.0), (37.0, 27.0), (35.0, 27.0))

HAND_LINES = [
    ((-5.0, 5.25), (-3.0, 5.25)),
    ((-3.0, 4.75), (-5.0, 4.75)),
    ((-5.0, 4.25), (-3.0, 4.25)),
    ((-3.0, 3.75), (-5.0, 3.75)),
]
HAND_PREVIEW = ((-5.0, 5.5), (-3.0, 5.5), (-3.0, 3.5), (-5.0, 3.5))


def profile(*passes, name="gold", calibrated=True):
    return MaterialProfile(
        name=name,
        display_name=name.title(),
        lamp="gold",
        led_rgb=(1.0, 0.8, 0.2),
        calibrated=calibrated,
        passes=tuple(passes),
    )


def artwork(*rings, width=80.0, height=61.0):
    return Artwork(width, height, tuple(FilledPath((ring,)) for ring in rings), "0" * 64)


def plan_of(*passes, rings=(SQUARE,), jig=None, field=None, limits=None, job=JOB):
    return make_plan(
        job,
        artwork(*rings),
        profile(*passes),
        jig or JigCalibration(),
        field or FieldCalibration(),
        limits or PlanLimits(),
    )


def with_params(spec, **changes):
    return dataclasses.replace(spec, params=dataclasses.replace(spec.params, **changes))


def points_of(plan_pass):
    return [path.points for path in plan_pass.paths]


# --------------------------------------------------------------- the hand case, hatch


def test_hatch_lines_of_the_tiny_square_are_the_hand_computed_field_lines():
    plan = plan_of(HATCH)

    assert len(plan.passes) == 1
    assert points_of(plan.passes[0]) == HAND_LINES


def test_each_hatch_line_is_its_own_two_point_path():
    plan = plan_of(HATCH)

    assert all(len(path.points) == 2 for path in plan.passes[0].paths)


def test_pass_carries_the_profile_name_and_parameters():
    plan = plan_of(HATCH)

    assert plan.passes[0].name == "fill"
    assert plan.passes[0].params == FILL


def test_lengths_time_and_bounds_of_the_tiny_square():
    plan = plan_of(HATCH)

    assert plan.mark_length_mm == 8.0
    assert plan.jump_length_mm == 15.0
    assert plan.est_seconds == pytest.approx(0.0155, abs=1e-12)
    assert plan.bounds_mm == (-5.0, 3.75, -3.0, 5.25)


def test_time_uses_the_jump_speed_of_the_limits():
    plan = plan_of(HATCH, limits=PlanLimits(jump_speed_mm_s=1000.0))

    assert plan.est_seconds == pytest.approx(8.0 / 1000.0 + 15.0 / 1000.0, abs=1e-12)


def test_dose_of_the_tiny_square():
    assert hatch_dose(HATCH, PlanLimits()) == 0.02
    assert hatch_dose(HATCH, PlanLimits(rated_power_w=30.0)) == pytest.approx(0.03, abs=1e-15)


def test_preview_is_the_engravings_face_bounding_box_mapped_to_the_field():
    plan = plan_of(HATCH)

    assert plan.preview == HAND_PREVIEW


def test_plan_names_the_job_and_material():
    plan = plan_of(HATCH)

    assert (plan.job_id, plan.attempt, plan.material) == ("j_test0001", 1, "gold")


def test_digest_of_the_plan_is_plan_digest_of_its_passes_and_preview():
    plan = plan_of(HATCH)

    assert plan.digest == plan_digest(plan.passes, plan.preview)
    assert len(plan.digest) == 64


def test_hatch_lines_keep_the_order_geometry_returns_them_in():
    # A 45 degree hatch of a ring with a hole: many pieces per line, both directions.
    outer = ((10.0, 15.0), (20.0, 15.0), (20.0, 25.0), (10.0, 25.0))
    hole = ((12.0, 17.0), (18.0, 17.0), (18.0, 23.0), (12.0, 23.0))
    art = Artwork(80.0, 61.0, (FilledPath((outer, hole), "evenodd"),), "0" * 64)
    spec = PassSpec("fill", "hatch", FILL, line_spacing_mm=0.3, angle_deg=45.0)
    jig = JigCalibration(rotation_deg=30.0, centre_mm=(1.0, -2.0))

    plan = make_plan(JOB, art, profile(spec), jig, FieldCalibration(), PlanLimits())

    to_field = FaceToField(jig)
    expected = [
        to_field.points(segment)
        for segment in hatch(Region.from_artwork(art), 0.3, 45.0, bidirectional=True)
    ]
    assert points_of(plan.passes[0]) == expected


def test_one_way_hatch_runs_every_line_the_same_way():
    plan = plan_of(dataclasses.replace(HATCH, bidirectional=False))

    assert points_of(plan.passes[0]) == [
        ((-5.0, 5.25), (-3.0, 5.25)),
        ((-5.0, 4.75), (-3.0, 4.75)),
        ((-5.0, 4.25), (-3.0, 4.25)),
        ((-5.0, 3.75), (-3.0, 3.75)),
    ]


# -------------------------------------------------------------------------- contours


def test_contour_of_the_tiny_square_is_one_closed_path():
    # Region.contours gives the square as (35, 25), (35, 27), (37, 27), (37, 25).
    plan = plan_of(OUTLINE)

    assert points_of(plan.passes[0]) == [
        ((-5.0, 5.5), (-5.0, 3.5), (-3.0, 3.5), (-3.0, 5.5), (-5.0, 5.5)),
    ]
    assert plan.mark_length_mm == 8.0
    assert plan.jump_length_mm == pytest.approx(2.0 * math.hypot(5.0, 5.5), abs=1e-12)
    # 8 mm at 500 mm/s, plus the jumps at 2000 mm/s.
    assert plan.est_seconds == pytest.approx(8.0 / 500.0 + plan.jump_length_mm / 2000.0)


def test_every_ring_of_a_shape_with_a_hole_is_its_own_closed_path():
    outer = ((10.0, 15.0), (20.0, 15.0), (20.0, 25.0), (10.0, 25.0))
    hole = ((12.0, 17.0), (18.0, 17.0), (18.0, 23.0), (12.0, 23.0))
    art = Artwork(80.0, 61.0, (FilledPath((outer, hole), "evenodd"),), "0" * 64)

    plan = make_plan(JOB, art, profile(OUTLINE), JigCalibration(), FieldCalibration())

    paths = points_of(plan.passes[0])
    assert len(paths) == 2
    assert all(path[0] == path[-1] for path in paths)
    # 40 mm round the outside, 24 mm round the hole.
    assert plan.mark_length_mm == 64.0


def circle(points, radius=10.0, centre=(40.0, 30.5)):
    return tuple(
        (
            centre[0] + radius * math.cos(2.0 * math.pi * i / points),
            centre[1] + radius * math.sin(2.0 * math.pi * i / points),
        )
        for i in range(points)
    )


def test_a_long_contour_is_split_into_pieces_of_at_most_200_points():
    # 450 corners, closed: 451 points. Pieces of 200 points that share their end points
    # cover 1..200, 200..399 and 399..451: 200, 200 and 53 points.
    plan = plan_of(OUTLINE, rings=(circle(450),))

    pieces = points_of(plan.passes[0])
    assert MAX_PATH_POINTS == 200
    assert [len(piece) for piece in pieces] == [200, 200, 53]


def test_each_contour_piece_starts_where_the_last_one_ended():
    plan = plan_of(OUTLINE, rings=(circle(450),))

    pieces = points_of(plan.passes[0])
    for before, after in itertools.pairwise(pieces):
        assert after[0] == before[-1]
    # Joined again, the pieces are the closed ring, mapped to the field.
    joined = list(pieces[0]) + [point for piece in pieces[1:] for point in piece[1:]]
    ring = Region.from_artwork(artwork(circle(450))).contours()[0]
    assert joined == list(FaceToField(JigCalibration()).points((*ring, ring[0])))


def test_split_contours_add_no_jump_between_pieces():
    plan = plan_of(OUTLINE, rings=(circle(450),))

    start = plan.passes[0].paths[0].points[0]
    # Out to the ring and back from the same point: nothing else.
    assert plan.jump_length_mm == pytest.approx(2.0 * math.hypot(*start), abs=1e-9)


def test_passes_come_in_the_profile_order():
    plan = plan_of(HATCH, OUTLINE)

    assert [plan_pass.name for plan_pass in plan.passes] == ["fill", "outline"]
    assert plan.mark_length_mm == 16.0


def test_jumps_cross_from_one_pass_to_the_next():
    plan = plan_of(HATCH, OUTLINE)

    # Hatch as before up to (-5, 3.75); then to the contour's start (-5, 5.5), round it,
    # and from (-5, 5.5) back to the centre.
    expected = 7.25 + 1.5 + 1.75 + math.hypot(5.0, 5.5)
    assert plan.jump_length_mm == pytest.approx(expected, abs=1e-12)


# ------------------------------------------------------------------------ rotated jig


def test_jig_turned_a_quarter_maps_every_point_by_hand():
    # Turned 90 degrees and centred at (1, 2): FIELD = (1 - uy, 2 + ux), where
    # u = (x - 40, 30.5 - y). FACE (35, 25.25) is u = (-5, 5.25), so FIELD (-4.25, -3).
    jig = JigCalibration(rotation_deg=90.0, centre_mm=(1.0, 2.0))

    plan = plan_of(HATCH, OUTLINE, jig=jig)

    assert points_of(plan.passes[0]) == [
        ((-4.25, -3.0), (-4.25, -1.0)),
        ((-3.75, -1.0), (-3.75, -3.0)),
        ((-3.25, -3.0), (-3.25, -1.0)),
        ((-2.75, -1.0), (-2.75, -3.0)),
    ]
    assert points_of(plan.passes[1]) == [
        ((-4.5, -3.0), (-2.5, -3.0), (-2.5, -1.0), (-4.5, -1.0), (-4.5, -3.0)),
    ]
    assert plan.preview == ((-4.5, -3.0), (-4.5, -1.0), (-2.5, -1.0), (-2.5, -3.0))
    assert plan.bounds_mm == (-4.5, -3.0, -2.5, -1.0)
    assert plan.mark_length_mm == 16.0


# ----------------------------------------------------------------- the profile itself


def test_profile_not_yet_calibrated_is_planned_all_the_same():
    # Whether an uncalibrated profile may engrave is the station's decision, not the
    # planner's.
    calibrated = plan_of(HATCH)
    uncalibrated = make_plan(
        JOB,
        artwork(SQUARE),
        profile(HATCH, calibrated=False),
        JigCalibration(),
        FieldCalibration(),
    )

    assert uncalibrated == calibrated


def test_profile_with_no_passes_is_refused():
    with pytest.raises(PlanError, match="no passes"):
        plan_of()


def test_profile_for_another_material_is_refused():
    with pytest.raises(PlanError, match="black"):
        make_plan(
            JOB, artwork(SQUARE), profile(HATCH, name="black"), JigCalibration(), FieldCalibration()
        )


def test_pass_of_an_unknown_kind_is_refused():
    with pytest.raises(PlanError, match="kind"):
        plan_of(dataclasses.replace(HATCH, kind="raster"))


def test_pulse_width_is_refused_on_this_source():
    with pytest.raises(PlanError, match="pulse width"):
        plan_of(with_params(HATCH, pulse_width_ns=100))


# --------------------------------------------------------------------- laser limits


@pytest.mark.parametrize(
    ("change", "limit"),
    [
        ({"power_pct": 9.9}, "min_power_pct"),
        ({"power_pct": 100.5}, "max_power_pct"),
        ({"frequency_khz": 29.0}, "min_frequency_khz"),
        ({"frequency_khz": 60.5}, "max_frequency_khz"),
    ],
)
@pytest.mark.parametrize("spec", [HATCH, OUTLINE])
def test_power_and_frequency_outside_the_limits_are_refused_naming_the_limit(spec, change, limit):
    value = next(iter(change.values()))

    with pytest.raises(PlanError, match=limit) as refused:
        plan_of(with_params(spec, **change))

    assert repr(value) in str(refused.value)


@pytest.mark.parametrize(
    "change",
    [{"power_pct": 10.0}, {"power_pct": 100.0}, {"frequency_khz": 30.0}, {"frequency_khz": 60.0}],
)
def test_power_and_frequency_on_the_limits_are_allowed(change):
    plan = plan_of(with_params(OUTLINE, **change))

    assert plan.passes[0].params == dataclasses.replace(OUTLINE.params, **change)


def test_power_limit_can_be_lowered_locally():
    with pytest.raises(PlanError, match="max_power_pct"):
        plan_of(HATCH, limits=PlanLimits(max_power_pct=45.0))


@pytest.mark.parametrize("speed", [0.0, -0.0, -1000.0, math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("spec", [HATCH, OUTLINE])
def test_speed_that_is_not_a_positive_finite_number_is_refused(spec, speed):
    with pytest.raises(PlanError, match="speed"):
        plan_of(with_params(spec, speed_mm_s=speed))


@pytest.mark.parametrize("field", ["power_pct", "frequency_khz"])
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_power_or_frequency_that_is_not_finite_is_refused(field, value):
    with pytest.raises(PlanError, match="finite"):
        plan_of(with_params(HATCH, **{field: value}))


@pytest.mark.parametrize("value", [True, "50", None])
def test_laser_parameter_that_is_not_a_number_is_refused(value):
    with pytest.raises(PlanError, match="power"):
        plan_of(with_params(HATCH, power_pct=value))


@pytest.mark.parametrize("spacing", [0.0, -0.0, -0.5, 0.004, 5.5, math.nan, math.inf, "0.5"])
def test_hatch_spacing_outside_the_hatch_range_is_refused(spacing):
    with pytest.raises(PlanError, match="spacing"):
        plan_of(dataclasses.replace(HATCH, line_spacing_mm=spacing))


@pytest.mark.parametrize("angle", [math.nan, math.inf, "45"])
def test_hatch_angle_that_is_not_a_finite_number_is_refused(angle):
    with pytest.raises(PlanError, match="angle"):
        plan_of(dataclasses.replace(HATCH, angle_deg=angle))


def test_hatch_direction_flag_must_be_true_or_false():
    with pytest.raises(PlanError, match="direction"):
        plan_of(dataclasses.replace(HATCH, bidirectional="no"))


def test_dose_on_the_limit_is_allowed():
    plan = plan_of(HATCH, limits=PlanLimits(max_dose_j_mm2=0.02))

    assert len(plan.passes[0].paths) == 4


def test_dose_above_the_limit_is_refused_naming_the_limit_and_the_dose():
    with pytest.raises(PlanError, match="max_dose_j_mm2") as refused:
        plan_of(HATCH, limits=PlanLimits(max_dose_j_mm2=0.0199))

    assert "0.02" in str(refused.value)
    assert "0.0199" in str(refused.value)


def test_dose_of_the_hottest_g1_cell_is_exactly_the_default_limit():
    # Report 06, grid G1: 100 % at 500 mm/s and 0.04 mm is 1.0 J/mm2, the top of the grid.
    hottest = PassSpec(
        "fill", "hatch", LaserParams(100.0, 500.0, 30.0), line_spacing_mm=0.04, angle_deg=45.0
    )

    assert hatch_dose(hottest, PlanLimits()) == 1.0
    plan_of(hottest)


def test_dose_just_over_the_default_limit_is_refused():
    # 100 % at 480 mm/s and 0.04 mm: 20 / 19.2 = 1.0417 J/mm2.
    hot = PassSpec("fill", "hatch", LaserParams(100.0, 480.0, 30.0), line_spacing_mm=0.04)

    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        plan_of(hot)


def test_dose_scales_with_the_rated_power():
    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        plan_of(HATCH, limits=PlanLimits(rated_power_w=20.0, max_dose_j_mm2=0.02 * 0.999))
    plan_of(HATCH, limits=PlanLimits(rated_power_w=19.0, max_dose_j_mm2=0.02 * 0.999))


def test_every_pass_is_checked_not_only_the_first():
    with pytest.raises(PlanError, match="outline"):
        plan_of(HATCH, with_params(OUTLINE, power_pct=5.0))


@pytest.mark.parametrize("field", ["power_pct", "speed_mm_s", "frequency_khz"])
@pytest.mark.parametrize("huge", [10**400, 10**5000], ids=["401 digits", "5001 digits"])
def test_a_whole_number_too_large_for_a_float_is_a_plan_error(field, huge):
    # Python will not even write out a whole number of more than 4300 digits, so the
    # message must not try to.
    with pytest.raises(PlanError, match="finite"):
        plan_of(with_params(HATCH, **{field: huge}))


@pytest.mark.parametrize(
    "spec",
    [
        dataclasses.replace(HATCH, line_spacing_mm=10**5000),
        dataclasses.replace(HATCH, angle_deg=10**5000),
        dataclasses.replace(HATCH, bidirectional=10**5000),
        dataclasses.replace(HATCH, kind=10**5000),
        dataclasses.replace(HATCH, name=10**5000),
    ],
)
def test_a_pass_value_too_long_to_write_out_is_a_plan_error(spec):
    with pytest.raises(PlanError):
        plan_of(spec)


def test_a_limit_too_long_to_write_out_is_a_plan_error():
    with pytest.raises(PlanError, match="max_seconds"):
        plan_of(HATCH, limits=PlanLimits(max_seconds=10**5000))
    with pytest.raises(PlanError, match="max_paths"):
        plan_of(HATCH, limits=PlanLimits(max_paths=-(10**5000)))


def test_speed_and_spacing_whose_product_underflows_are_a_plan_error():
    # With a speed floor this low, 1e-323 mm/s x 0.005 mm comes out as 0.0. No dose can be
    # worked out from that, so the pass is refused instead of divided by zero.
    spec = PassSpec("fill", "hatch", LaserParams(50.0, 1e-323, 45.0), line_spacing_mm=0.005)

    with pytest.raises(PlanError, match="speed"):
        plan_of(spec, limits=PlanLimits(min_speed_mm_s=1e-323))


# ---------------------------------------------------------------- energy on each line


def test_line_energy_is_rated_power_times_power_over_speed():
    # 20 W x 40 % / 500 mm/s = 0.016 J on each millimetre of line.
    assert line_energy(OUTLINE.params, PlanLimits()) == 0.016
    assert line_energy(FILL, PlanLimits(rated_power_w=30.0)) == 0.015


def test_contour_on_the_line_energy_limit_is_allowed():
    # 20 W x 100 % / 500 mm/s = 0.04 J/mm, the default limit: G1's hottest cell.
    plan = plan_of(with_params(OUTLINE, power_pct=100.0, speed_mm_s=500.0))

    assert plan.passes[0].params.speed_mm_s == 500.0


def test_contour_over_the_line_energy_limit_is_refused_naming_the_limit():
    # 20 W x 100 % / 400 mm/s = 0.05 J/mm.
    with pytest.raises(PlanError, match="max_line_energy_j_mm") as refused:
        plan_of(with_params(OUTLINE, power_pct=100.0, speed_mm_s=400.0))

    assert "'outline'" in str(refused.value)
    assert "0.05" in str(refused.value)


def test_hatch_lines_wider_apart_than_the_beam_are_held_to_the_line_energy_limit():
    # 100 % at 40 mm/s with lines 0.5 mm apart is 1.0 J/mm2 by the hatch formula, but each
    # line gets 0.5 J on every millimetre.
    spec = PassSpec("fill", "hatch", LaserParams(100.0, 40.0, 45.0), line_spacing_mm=0.5)
    assert hatch_dose(spec, PlanLimits()) == 1.0

    with pytest.raises(PlanError, match="max_line_energy_j_mm"):
        plan_of(spec)


def test_line_energy_limit_is_the_local_one():
    plan_of(OUTLINE, limits=PlanLimits(max_line_energy_j_mm=0.016))

    with pytest.raises(PlanError, match="max_line_energy_j_mm"):
        plan_of(OUTLINE, limits=PlanLimits(max_line_energy_j_mm=0.015))


@pytest.mark.parametrize(
    ("speed", "limit"), [(9.99, "min_speed_mm_s"), (20_000.5, "max_speed_mm_s")]
)
@pytest.mark.parametrize("spec", [HATCH, OUTLINE])
def test_speed_outside_what_the_controller_runs_is_refused_naming_the_limit(spec, speed, limit):
    with pytest.raises(PlanError, match=limit) as refused:
        plan_of(with_params(spec, speed_mm_s=speed))

    assert repr(speed) in str(refused.value)


def test_speeds_on_the_ends_of_the_range_are_allowed():
    # 10 % at 10 mm/s is 0.2 J/mm, so the slow end needs a looser line energy limit.
    slow = with_params(OUTLINE, power_pct=10.0, speed_mm_s=10.0)

    plan_of(slow, limits=PlanLimits(max_line_energy_j_mm=0.2))
    plan_of(with_params(OUTLINE, speed_mm_s=20_000.0))


# ----------------------------------------------------- passes that mark the same place


def test_passes_that_mark_the_same_place_are_held_to_the_dose_limit_together():
    # Two hatch passes over the same square at 0.6 J/mm2 each: 1.2 J/mm2 where both mark.
    first = PassSpec("first", "hatch", LaserParams(60.0, 500.0, 45.0), line_spacing_mm=0.04)
    second = dataclasses.replace(first, name="second", angle_deg=90.0)
    assert pass_dose(first, PlanLimits()) == 0.6

    with pytest.raises(PlanError, match="max_dose_j_mm2") as refused:
        plan_of(first, second)

    assert "1.2" in str(refused.value)


def test_an_outline_counts_as_a_line_one_spot_wide_on_top_of_the_hatch():
    # Hatch: 20 W x 50 % / (500 mm/s x 0.04 mm) = 0.5 J/mm2. Outline: 20 W x 100 % / 1000
    # mm/s = 0.02 J/mm, over a line max_line_energy_j_mm / max_dose_j_mm2 = 0.04 mm wide:
    # 0.5 J/mm2. Together exactly the limit; a hotter outline is refused.
    fill = PassSpec("fill", "hatch", LaserParams(50.0, 500.0, 45.0), line_spacing_mm=0.04)
    outline = with_params(OUTLINE, power_pct=100.0, speed_mm_s=1000.0)
    assert pass_dose(fill, PlanLimits()) == 0.5
    assert pass_dose(outline, PlanLimits()) == 0.5

    plan_of(fill, outline)
    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        plan_of(fill, with_params(outline, speed_mm_s=990.0))


def test_a_pass_that_ends_up_with_no_line_still_counts_toward_the_total():
    # Lines 5 mm apart miss the 2 mm square, but the profile is refused all the same: the
    # total belongs to the profile, whatever the artwork.
    wide = PassSpec("wide", "hatch", LaserParams(100.0, 500.0, 45.0), line_spacing_mm=5.0)
    fill = PassSpec("fill", "hatch", LaserParams(50.0, 500.0, 45.0), line_spacing_mm=0.04)

    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        plan_of(wide, fill)


# ------------------------------------------------------------ size and time limits


def test_mark_length_on_the_limit_is_allowed_and_above_it_refused():
    plan_of(HATCH, limits=PlanLimits(max_mark_length_mm=8.0))

    with pytest.raises(PlanError, match="max_mark_length_mm") as refused:
        plan_of(HATCH, limits=PlanLimits(max_mark_length_mm=7.9))

    assert "8.0" in str(refused.value)


def test_path_count_on_the_limit_is_allowed_and_above_it_refused():
    plan_of(HATCH, limits=PlanLimits(max_paths=4))

    with pytest.raises(PlanError, match="max_paths") as refused:
        plan_of(HATCH, limits=PlanLimits(max_paths=3))

    assert "4" in str(refused.value)


def test_path_count_adds_up_every_pass():
    with pytest.raises(PlanError, match="max_paths"):
        plan_of(HATCH, OUTLINE, limits=PlanLimits(max_paths=4))


def test_time_above_the_limit_is_refused():
    plan_of(HATCH, limits=PlanLimits(max_seconds=0.016))

    with pytest.raises(PlanError, match="max_seconds"):
        plan_of(HATCH, limits=PlanLimits(max_seconds=0.015))


def test_time_limit_counts_the_jumps():
    # Marking alone takes 0.008 s; with the jumps 0.0155 s.
    with pytest.raises(PlanError, match="max_seconds"):
        plan_of(HATCH, limits=PlanLimits(max_seconds=0.01))


@pytest.mark.parametrize(
    "limits",
    [
        PlanLimits(max_seconds=math.nan),
        PlanLimits(max_seconds=0.0),
        PlanLimits(max_mark_length_mm=math.nan),
        PlanLimits(max_mark_length_mm=-1.0),
        PlanLimits(max_paths=0),
        PlanLimits(max_paths=4.5),
        PlanLimits(max_paths=True),
        PlanLimits(max_power_pct=math.nan),
        PlanLimits(max_power_pct=150.0),
        PlanLimits(min_power_pct=0.0),
        PlanLimits(min_power_pct=math.nan),
        PlanLimits(min_power_pct=60.0, max_power_pct=50.0),
        PlanLimits(min_frequency_khz=math.nan),
        PlanLimits(max_frequency_khz=math.inf),
        PlanLimits(min_frequency_khz=0.0),
        PlanLimits(min_frequency_khz=50.0, max_frequency_khz=40.0),
        PlanLimits(max_dose_j_mm2=math.nan),
        PlanLimits(max_dose_j_mm2=math.inf),
        PlanLimits(max_dose_j_mm2=0.0),
        PlanLimits(rated_power_w=math.nan),
        PlanLimits(rated_power_w=0.0),
        PlanLimits(jump_speed_mm_s=math.nan),
        PlanLimits(jump_speed_mm_s=0.0),
        PlanLimits(max_seconds="300"),
        PlanLimits(max_line_energy_j_mm=math.nan),
        PlanLimits(max_line_energy_j_mm=0.0),
        PlanLimits(max_line_energy_j_mm=10**400),
        PlanLimits(min_speed_mm_s=0.0),
        PlanLimits(min_speed_mm_s=-10.0),
        PlanLimits(min_speed_mm_s=math.inf),
        PlanLimits(max_speed_mm_s=math.nan),
        PlanLimits(min_speed_mm_s=500.0, max_speed_mm_s=400.0),
    ],
)
def test_limits_that_cannot_be_checked_against_refuse_every_plan(limits):
    with pytest.raises(PlanError, match="limit"):
        plan_of(HATCH, limits=limits)


# -------------------------------------------------------------------------- windows


def test_point_outside_the_field_window_is_refused_naming_the_window():
    field = FieldCalibration(window_mm=(-4.0, -10.0, 10.0, 10.0))

    with pytest.raises(PlanError, match="field window") as refused:
        plan_of(HATCH, field=field)

    assert "-5.0" in str(refused.value)


def test_every_mark_point_is_checked_not_only_the_preview_corners():
    # The preview covers every mark point of a plan that make_plan builds, so this needs
    # assemble_plan with a FACE box that leaves a point out: FACE x 90 is FIELD x 50.
    face_passes = [("fill", FILL, [((35.0, 25.0), (37.0, 25.0)), ((35.0, 26.0), (90.0, 26.0))])]

    with pytest.raises(PlanError, match="Pass 'fill' has a point"):
        assemble_plan(
            JOB,
            "gold",
            face_passes,
            face_bounds=(35.0, 25.0, 37.0, 27.0),
            jig=JigCalibration(),
            field=FieldCalibration(),
            limits=PlanLimits(),
        )


@pytest.mark.parametrize(
    ("params", "limit"),
    [
        (LaserParams(5.0, 1000.0, 45.0), "min_power_pct"),
        (LaserParams(50.0, 1000.0, 70.0), "max_frequency_khz"),
        (LaserParams(50.0, 0.0, 45.0), "speed"),
        (LaserParams(50.0, math.nan, 45.0), "speed"),
    ],
)
def test_assemble_plan_checks_the_laser_settings_again(params, limit):
    # Whoever calls assemble_plan, no plan leaves it with settings outside the limits.
    face_passes = [("fill", params, [((35.0, 25.0), (37.0, 25.0))])]

    with pytest.raises(PlanError, match=limit):
        assemble_plan(
            JOB,
            "gold",
            face_passes,
            face_bounds=(35.0, 25.0, 37.0, 27.0),
            jig=JigCalibration(),
            field=FieldCalibration(),
            limits=PlanLimits(),
        )


def test_preview_corner_outside_the_field_window_is_refused():
    # Every hatch point has y at most 5.25; the preview's top corners are at y = 5.5.
    field = FieldCalibration(window_mm=(-10.0, -10.0, 10.0, 5.4))

    with pytest.raises(PlanError, match="field window"):
        plan_of(HATCH, field=field)


def test_window_edge_is_inside():
    field = FieldCalibration(window_mm=(-5.0, 3.5, -3.0, 5.5))

    plan = plan_of(HATCH, OUTLINE, field=field)

    assert plan.bounds_mm == (-5.0, 3.5, -3.0, 5.5)


def test_field_window_follows_the_jig_position():
    # Centred at x = 49, the square lands at FIELD x 44..46; the window ends at 45.
    jig = JigCalibration(centre_mm=(49.0, 0.0))

    with pytest.raises(PlanError, match="field window"):
        plan_of(HATCH, jig=jig)


@pytest.mark.parametrize(
    "window",
    [(math.nan, -45.0, 45.0, 45.0), (-45.0, -45.0, math.inf, 45.0), (45.0, -45.0, -45.0, 45.0)],
)
def test_field_window_that_is_not_a_finite_box_is_refused(window):
    with pytest.raises(PlanError, match="field window"):
        plan_of(HATCH, field=FieldCalibration(window_mm=window))


def test_artwork_outside_the_engrave_window_is_an_artwork_error():
    # The window starts at x = 2 on the face.
    left = ((1.5, 25.0), (3.5, 25.0), (3.5, 27.0), (1.5, 27.0))

    with pytest.raises(ArtworkError, match="engrave window"):
        plan_of(HATCH, rings=(left,))


def test_artwork_touching_the_engrave_window_edge_is_allowed():
    corner = ((2.0, 9.0), (4.0, 9.0), (4.0, 11.0), (2.0, 11.0))

    plan = plan_of(HATCH, rings=(corner,))

    assert plan.preview[0] == (-38.0, 21.5)


def test_engrave_window_comes_from_the_jig():
    jig = JigCalibration(engrave_window_mm=(36.0, 9.0, 78.0, 52.0))

    with pytest.raises(ArtworkError, match="engrave window"):
        plan_of(HATCH, jig=jig)


@pytest.mark.parametrize(
    "window",
    [
        (math.nan, 9.0, 78.0, 52.0),
        (2.0, 9.0, 78.0, math.inf),
        (40.0, 9.0, 30.0, 52.0),
        (-1.0, 9.0, 78.0, 52.0),
        (2.0, 9.0, 81.0, 52.0),
        (2.0, 9.0, 78.0, 62.0),
    ],
)
def test_engrave_window_that_is_not_a_finite_box_on_the_face_is_refused(window):
    with pytest.raises(PlanError, match="engrave window"):
        plan_of(HATCH, jig=JigCalibration(engrave_window_mm=window))


@pytest.mark.parametrize(
    "jig", [JigCalibration(rotation_deg=math.nan), JigCalibration(centre_mm=(math.inf, 0.0))]
)
def test_jig_that_is_not_finite_is_refused(jig):
    with pytest.raises(PlanError, match="jig"):
        plan_of(HATCH, jig=jig)


def test_empty_artwork_is_an_artwork_error():
    with pytest.raises(ArtworkError, match="nothing to engrave"):
        plan_of(HATCH, rings=())


def test_artwork_too_thin_for_any_hatch_line_is_an_artwork_error():
    # 0.2 mm tall, between the lines y = 25.25 and y = 25.75.
    sliver = ((35.0, 25.3), (37.0, 25.3), (37.0, 25.5), (35.0, 25.5))

    with pytest.raises(ArtworkError, match="nothing"):
        plan_of(HATCH, rings=(sliver,))


def test_artwork_for_another_face_size_is_refused():
    with pytest.raises(ArtworkError, match="face"):
        make_plan(
            JOB,
            artwork(SQUARE, width=83.0),
            profile(HATCH),
            JigCalibration(),
            FieldCalibration(),
        )


def test_artwork_with_a_coordinate_that_is_not_finite_is_an_artwork_error():
    bad = ((35.0, 25.0), (math.nan, 25.0), (37.0, 27.0), (35.0, 27.0))

    with pytest.raises(ArtworkError):
        plan_of(HATCH, rings=(bad,))


# --------------------------------------------------------------------- determinism


def test_two_runs_give_byte_identical_plans():
    def run():
        outer = ((10.0, 15.0), (20.0, 15.0), (20.0, 25.0), (10.0, 25.0))
        hole = ((12.0, 17.0), (18.0, 17.0), (18.0, 23.0), (12.0, 23.0))
        art = Artwork(80.0, 61.0, (FilledPath((outer, hole), "evenodd"),), "0" * 64)
        spec = PassSpec("fill", "hatch", FILL, line_spacing_mm=0.05, angle_deg=45.0)
        jig = JigCalibration(rotation_deg=33.0, centre_mm=(0.5, -1.25))
        return plan_to_json(
            make_plan(JOB, art, profile(spec, OUTLINE), jig, FieldCalibration(), PlanLimits())
        )

    assert run() == run()


# ------------------------------------------------------------------------ the digest


def canonical_number(value):
    return repr(round(float(value), 4) + 0.0)


def test_digest_is_sha256_of_the_documented_canonical_form():
    passes = (
        PlanPass(
            "fill",
            LaserParams(50.0, 1000.0, 45.0),
            (MarkPath(((-5.0, 5.25), (-3.0, 5.25))), MarkPath(((-3.0, 4.75), (-5.0, 4.75)))),
        ),
        PlanPass("out", LaserParams(40.0, 500.0, 30.0), (MarkPath(((1.23456, 2.0), (3.0, 4.0))),)),
    )
    preview = ((-5.0, 5.5), (-3.0, 5.5), (-3.0, 3.5), (-5.0, 3.5))
    # Written out by hand from the docstring of plan_digest.
    canonical = (
        "laserstation plan digest 1\n"
        'pass\t"fill"\t50.0\t1000.0\t45.0\tnone\n'
        "path\t-5.0\t5.25\t-3.0\t5.25\n"
        "path\t-3.0\t4.75\t-5.0\t4.75\n"
        'pass\t"out"\t40.0\t500.0\t30.0\tnone\n'
        "path\t1.2346\t2.0\t3.0\t4.0\n"
        "preview\t-5.0\t5.5\t-3.0\t5.5\t-3.0\t3.5\t-5.0\t3.5\n"
    ).encode("ascii")

    assert plan_digest(passes, preview) == hashlib.sha256(canonical).hexdigest()


def test_digest_writes_every_number_as_repr_of_round_4():
    assert canonical_number(1.23456) == "1.2346"
    assert canonical_number(1200) == "1200.0"
    assert canonical_number(-0.0) == "0.0"


def hand_passes():
    return (
        PlanPass("fill", FILL, (MarkPath(((-5.0, 5.25), (-3.0, 5.25))),)),
        PlanPass("out", LaserParams(40.0, 500.0, 30.0), (MarkPath(((1.0, 2.0), (3.0, 4.0))),)),
    )


def test_digest_changes_with_any_coordinate_parameter_order_name_or_preview():
    passes = hand_passes()
    base = plan_digest(passes, HAND_PREVIEW)
    moved_point = (
        PlanPass("fill", FILL, (MarkPath(((-5.0, 5.2501), (-3.0, 5.25))),)),
        passes[1],
    )
    other_power = (
        dataclasses.replace(passes[0], params=dataclasses.replace(FILL, power_pct=50.0001)),
        passes[1],
    )
    other_speed = (
        dataclasses.replace(passes[0], params=dataclasses.replace(FILL, speed_mm_s=1001.0)),
        passes[1],
    )
    other_frequency = (
        dataclasses.replace(passes[0], params=dataclasses.replace(FILL, frequency_khz=46.0)),
        passes[1],
    )
    renamed = (dataclasses.replace(passes[0], name="Fill"), passes[1])
    reversed_paths = (
        PlanPass("fill", FILL, (MarkPath(((-3.0, 5.25), (-5.0, 5.25))),)),
        passes[1],
    )
    moved_preview = ((-5.0, 5.5), (-3.0, 5.5), (-3.0, 3.5), (-5.0, 3.4999))
    variants = [
        plan_digest(moved_point, HAND_PREVIEW),
        plan_digest(other_power, HAND_PREVIEW),
        plan_digest(other_speed, HAND_PREVIEW),
        plan_digest(other_frequency, HAND_PREVIEW),
        plan_digest(renamed, HAND_PREVIEW),
        plan_digest(reversed_paths, HAND_PREVIEW),
        plan_digest((passes[1], passes[0]), HAND_PREVIEW),
        plan_digest(passes, moved_preview),
        plan_digest(passes, HAND_PREVIEW[1:] + HAND_PREVIEW[:1]),
        plan_digest(passes[:1], HAND_PREVIEW),
    ]

    assert base not in variants
    assert len(set(variants)) == len(variants)


def test_digest_tells_paths_apart_from_passes():
    # The same points split differently between paths must not collide.
    one_path = (PlanPass("fill", FILL, (MarkPath(((0.0, 0.0), (1.0, 0.0), (2.0, 0.0))),)),)
    two_paths = (
        PlanPass(
            "fill",
            FILL,
            (MarkPath(((0.0, 0.0), (1.0, 0.0))), MarkPath(((1.0, 0.0), (2.0, 0.0)))),
        ),
    )

    assert plan_digest(one_path, HAND_PREVIEW) != plan_digest(two_paths, HAND_PREVIEW)


def test_digest_is_the_same_for_equal_numbers_written_differently():
    passes = hand_passes()
    as_ints = (
        PlanPass("fill", LaserParams(50, 1000, 45), (MarkPath(((-5, 5.25), (-3, 5.25))),)),
        passes[1],
    )
    negative_zero = ((-0.0, 5.5), (3.0, 5.5), (3.0, -0.0), (-0.0, -0.0))
    positive_zero = ((0.0, 5.5), (3.0, 5.5), (3.0, 0.0), (0.0, 0.0))
    tiny_negative = ((-0.00001, 5.5), (3.0, 5.5), (3.0, -0.00004), (0.0, 0.0))

    assert plan_digest(as_ints, HAND_PREVIEW) == plan_digest(passes, HAND_PREVIEW)
    assert plan_digest(passes, negative_zero) == plan_digest(passes, positive_zero)
    assert plan_digest(passes, tiny_negative) == plan_digest(passes, positive_zero)
    assert plan_digest(
        (PlanPass("p", FILL, (MarkPath(((-0.0, 0.0), (1.0, 0.0))),)),), HAND_PREVIEW
    ) == plan_digest((PlanPass("p", FILL, (MarkPath(((0.0, 0.0), (1.0, 0.0))),)),), HAND_PREVIEW)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_digest_refuses_a_number_that_is_not_finite(bad):
    passes = (PlanPass("fill", FILL, (MarkPath(((bad, 0.0), (1.0, 0.0))),)),)

    with pytest.raises(PlanError, match="finite"):
        plan_digest(passes, HAND_PREVIEW)
    with pytest.raises(PlanError, match="finite"):
        plan_digest(hand_passes(), ((bad, 0.0), (1.0, 0.0), (1.0, 1.0)))


# ------------------------------------------------------------------------------ JSON


def mixed_plan():
    return plan_of(HATCH, OUTLINE, jig=JigCalibration(rotation_deg=30.0, centre_mm=(0.5, 1.0)))


def test_json_round_trip_is_exact():
    plan = mixed_plan()

    again = plan_from_json(plan_to_json(plan))

    assert again == plan
    assert plan_to_json(again) == plan_to_json(plan)


def test_json_round_trip_keeps_every_float_bit_for_bit():
    plan = mixed_plan()

    again = plan_from_json(plan_to_json(plan))

    def floats(p):
        values = [v for pp in p.passes for path in pp.paths for pt in path.points for v in pt]
        values += [v for pt in p.preview for v in pt]
        values += [*p.bounds_mm, p.mark_length_mm, p.jump_length_mm, p.est_seconds]
        return [(type(v), v.hex()) for v in values]

    assert floats(again) == floats(plan)


def test_json_is_compact_ascii_and_carries_the_digest():
    plan = mixed_plan()

    data = plan_to_json(plan)

    assert isinstance(data, bytes)
    data.decode("ascii")
    assert b"\n" not in data
    assert b" " not in data
    assert json.loads(data)["digest"] == plan.digest


def test_json_of_a_plan_whose_digest_is_wrong_is_refused():
    plan = dataclasses.replace(mixed_plan(), digest="0" * 64)

    with pytest.raises(PlanError, match="digest"):
        plan_to_json(plan)


def test_tampered_digest_is_refused():
    data = plan_to_json(mixed_plan())
    digest = json.loads(data)["digest"]
    tampered = data.replace(
        digest.encode(), ("f" if digest[0] != "f" else "e").encode() + digest[1:].encode()
    )

    with pytest.raises(PlanError, match="digest"):
        plan_from_json(tampered)


def test_tampered_coordinate_is_refused():
    plan = plan_of(HATCH)
    data = plan_to_json(plan)
    assert data.count(b"[-5.0,5.25]") == 1
    tampered = data.replace(b"[-5.0,5.25]", b"[-5.0,5.75]")

    with pytest.raises(PlanError, match="digest"):
        plan_from_json(tampered)


def test_tampered_power_is_refused():
    data = plan_to_json(plan_of(HATCH))
    tampered = data.replace(b'"power_pct":50.0', b'"power_pct":90.0')
    assert tampered != data

    with pytest.raises(PlanError, match="digest"):
        plan_from_json(tampered)


def test_tampered_lengths_are_refused():
    data = plan_to_json(plan_of(HATCH))
    tampered = data.replace(b'"mark_length_mm":8.0', b'"mark_length_mm":7.0')
    assert tampered != data

    with pytest.raises(PlanError, match="length"):
        plan_from_json(tampered)


def test_tampered_bounds_are_refused():
    data = plan_to_json(plan_of(HATCH))
    tampered = data.replace(
        b'"bounds_mm":[-5.0,3.75,-3.0,5.25]', b'"bounds_mm":[-5.0,3.75,-3.0,5.0]'
    )
    assert tampered != data

    with pytest.raises(PlanError, match="bounds"):
        plan_from_json(tampered)


def reencode(document):
    return json.dumps(document, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def test_plan_json_is_plain_compact_json():
    data = plan_to_json(mixed_plan())

    assert reencode(json.loads(data)) == data


def test_estimate_shorter_than_the_marking_alone_is_refused():
    # Marking alone takes 8 mm / 1000 mm/s = 0.008 s.
    document = json.loads(plan_to_json(plan_of(HATCH)))
    document["est_seconds"] = 0.001

    with pytest.raises(PlanError, match="time"):
        plan_from_json(reencode(document))


def test_unknown_key_is_refused():
    document = json.loads(plan_to_json(plan_of(HATCH)))
    document["power_override"] = 100.0

    with pytest.raises(PlanError, match="power_override"):
        plan_from_json(reencode(document))


def test_unknown_key_inside_a_pass_is_refused():
    document = json.loads(plan_to_json(plan_of(HATCH)))
    document["passes"][0]["params"]["dwell_ms"] = 5.0

    with pytest.raises(PlanError, match="dwell_ms"):
        plan_from_json(reencode(document))


@pytest.mark.parametrize("key", ["digest", "passes", "preview", "est_seconds", "attempt"])
def test_missing_key_is_refused(key):
    document = json.loads(plan_to_json(plan_of(HATCH)))
    del document[key]

    with pytest.raises(PlanError, match=key):
        plan_from_json(reencode(document))


@pytest.mark.parametrize("literal", [b"NaN", b"Infinity", b"-Infinity", b"1e999"])
def test_numbers_that_are_not_finite_are_refused(literal):
    data = plan_to_json(plan_of(HATCH)).replace(b"[-5.0,5.25]", b"[-5.0," + literal + b"]")

    with pytest.raises(PlanError):
        plan_from_json(data)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("attempt",), "1"),
        (("attempt",), True),
        (("attempt",), 1.0),
        (("attempt",), 0),
        (("job_id",), 7),
        (("material",), None),
        (("passes", 0, "params", "power_pct"), "50"),
        (("passes", 0, "params", "power_pct"), 50),
        (("passes", 0, "params", "power_pct"), True),
        (("passes", 0, "params", "pulse_width_ns"), 100),
        (("passes", 0, "paths", 0), [[-5.0, 5.25]]),
        (("passes", 0, "paths", 0, 0), [-5.0, 5.25, 0.0]),
        (("passes", 0, "paths", 0, 0), {"x": -5.0, "y": 5.25}),
        (("passes", 0, "paths"), {}),
        (("passes",), []),
        (("preview",), [[0.0, 0.0]]),
        (("digest",), "0" * 63),
        (("digest",), "Z" * 64),
    ],
)
def test_wrong_types_and_shapes_are_refused(path, value):
    document = json.loads(plan_to_json(plan_of(HATCH)))
    target = document
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    with pytest.raises(PlanError):
        plan_from_json(reencode(document))


def test_duplicate_key_is_refused():
    data = plan_to_json(plan_of(HATCH))
    duplicated = data.replace(b'{"format"', b'{"attempt":2,"format"', 1)
    assert duplicated != data

    with pytest.raises(PlanError, match="attempt"):
        plan_from_json(duplicated)


def test_bytes_that_are_not_ascii_are_refused():
    data = plan_to_json(plan_of(HATCH)).replace(b'"j_test0001"', '"j_tést"'.encode())

    with pytest.raises(PlanError):
        plan_from_json(data)


def test_bytes_not_written_by_plan_to_json_are_refused_even_when_equivalent():
    document = json.loads(plan_to_json(plan_of(HATCH)))
    pretty = json.dumps(document, indent=1).encode("ascii")

    with pytest.raises(PlanError, match="exact form"):
        plan_from_json(pretty)


@pytest.mark.parametrize("data", [b"", b"[]", b"null", b"{}", b"not json", "{}"])
def test_garbage_is_refused(data):
    with pytest.raises(PlanError):
        plan_from_json(data)


def test_path_longer_than_200_points_is_refused():
    long_path = tuple((float(i) / 100.0, 0.0) for i in range(201))
    passes = (PlanPass("p", FILL, (MarkPath(long_path),)),)
    preview = ((0.0, 0.0), (2.0, 0.0), (2.0, 1.0), (0.0, 1.0))
    plan = CompiledPlan(
        job_id="j",
        attempt=1,
        material="gold",
        passes=passes,
        preview=preview,
        bounds_mm=(0.0, 0.0, 2.0, 0.0),
        mark_length_mm=2.0,
        jump_length_mm=4.0,
        est_seconds=1.0,
        digest=plan_digest(passes, preview),
    )

    with pytest.raises(PlanError, match="200"):
        plan_to_json(plan)


def test_plan_with_nothing_to_mark_is_refused():
    plan = dataclasses.replace(
        plan_of(HATCH),
        passes=(PlanPass("fill", FILL, ()),),
    )
    plan = dataclasses.replace(plan, digest=plan_digest(plan.passes, plan.preview))

    with pytest.raises(PlanError, match="nothing"):
        plan_to_json(plan)


# ------------------------------------------------- check_plan: the station's own check
#
# The worker child makes the plan and is not trusted (station-addendum, section 4). These
# plans are whole and self-consistent, so plan_from_json takes them, but each breaks a limit.

STATION = PlanLimits()
FIELD = FieldCalibration()

# What a child with a bug or a wrong setting might have planned under.
LOOSE = PlanLimits(
    min_power_pct=1.0,
    min_frequency_khz=1.0,
    max_frequency_khz=100.0,
    max_dose_j_mm2=100.0,
    max_line_energy_j_mm=100.0,
    min_speed_mm_s=0.001,
    max_speed_mm_s=1e6,
)


def lines_across(spacing, x0=35.0, x1=37.0, points=2):
    """Lines across the 2 mm square's height, ``spacing`` apart, each of ``points`` points."""
    count = round(2.0 / spacing)
    return [
        tuple(
            (x0 + (x1 - x0) * n / (points - 1), 25.0 + spacing * (k + 0.5)) for n in range(points)
        )
        for k in range(count)
    ]


def loose_plan(*face_passes, jig=None, field=None):
    return assemble_plan(
        JOB,
        "gold",
        list(face_passes),
        face_bounds=(35.0, 25.0, 37.0, 27.0),
        jig=jig or JigCalibration(),
        field=field or FIELD,
        limits=LOOSE,
    )


def remade(plan, passes, jump_speed=2000.0):
    """``plan`` with other passes and every figure worked out again by the rules in the
    planner's docstring, in the same order, so the result is self-consistent."""
    points = [point for plan_pass in passes for path in plan_pass.paths for point in path.points]
    mark = jump = seconds = 0.0
    at = (0.0, 0.0)
    for plan_pass in passes:
        length = 0.0
        for path in plan_pass.paths:
            jump += math.dist(at, path.points[0])
            for start, end in itertools.pairwise(path.points):
                length += math.dist(start, end)
            at = path.points[-1]
        mark += length
        seconds += length / plan_pass.params.speed_mm_s
    jump += math.dist(at, (0.0, 0.0))
    return dataclasses.replace(
        plan,
        passes=tuple(passes),
        bounds_mm=(
            min(x for x, _ in points),
            min(y for _, y in points),
            max(x for x, _ in points),
            max(y for _, y in points),
        ),
        mark_length_mm=mark,
        jump_length_mm=jump,
        est_seconds=seconds + jump / jump_speed,
        digest=plan_digest(passes, plan.preview),
    )


def test_check_plan_accepts_the_plans_make_plan_makes():
    hottest = PassSpec(
        "fill", "hatch", LaserParams(100.0, 500.0, 30.0), line_spacing_mm=0.04, angle_deg=45.0
    )
    half = PassSpec("fill", "hatch", LaserParams(50.0, 500.0, 45.0), line_spacing_mm=0.04)
    plans = [
        plan_of(HATCH),
        plan_of(HATCH, OUTLINE),
        mixed_plan(),
        plan_of(hottest),
        plan_of(hottest, jig=JigCalibration(rotation_deg=33.0, centre_mm=(0.5, -1.25))),
        plan_of(half, with_params(OUTLINE, power_pct=100.0, speed_mm_s=1000.0)),
    ]

    for plan in plans:
        check_plan(plan, STATION, FIELD)
        check_plan(plan_from_json(plan_to_json(plan)), STATION, FIELD)


def test_remade_gives_back_the_same_plan():
    plan = plan_of(HATCH, OUTLINE)

    assert remade(plan, plan.passes) == plan


@pytest.mark.parametrize(
    ("params", "limit"),
    [
        (LaserParams(5.0, 1000.0, 45.0), "min_power_pct"),
        (LaserParams(50.0, 1000.0, 20.0), "min_frequency_khz"),
        (LaserParams(50.0, 1000.0, 80.0), "max_frequency_khz"),
        (LaserParams(50.0, 5.0, 45.0), "min_speed_mm_s"),
        (LaserParams(50.0, 30_000.0, 45.0), "max_speed_mm_s"),
        (LaserParams(50.0, 200.0, 45.0), "max_line_energy_j_mm"),
    ],
)
def test_check_plan_refuses_settings_outside_the_limits(params, limit):
    plan = loose_plan(("fill", params, lines_across(0.5)))
    plan_from_json(plan_to_json(plan))

    with pytest.raises(PlanError, match=limit):
        check_plan(plan, STATION, FIELD)


def test_check_plan_refuses_power_above_the_limit():
    plan = plan_of(HATCH)
    hot = dataclasses.replace(plan.passes[0], params=dataclasses.replace(FILL, power_pct=60.0))

    with pytest.raises(PlanError, match="max_power_pct"):
        check_plan(remade(plan, [hot]), PlanLimits(max_power_pct=55.0), FIELD)


def test_check_plan_measures_the_spacing_of_a_hatch_from_its_lines():
    # 50 % at 1000 mm/s is 0.01 J/mm. Lines 0.005 mm apart make that 2.0 J/mm2; lines
    # 0.01 mm apart make exactly the limit, 1.0.
    dense = loose_plan(("fill", FILL, lines_across(0.005)))

    with pytest.raises(PlanError, match="max_dose_j_mm2") as refused:
        check_plan(dense, STATION, FIELD)

    assert "'fill'" in str(refused.value)
    check_plan(loose_plan(("fill", FILL, lines_across(0.01))), STATION, FIELD)


def test_check_plan_measures_lines_drawn_as_paths_of_several_points():
    dense = loose_plan(("fill", FILL, lines_across(0.005, points=3)))

    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        check_plan(dense, STATION, FIELD)


def test_check_plan_measures_a_hatch_on_a_turned_jig():
    jig = JigCalibration(rotation_deg=30.0, centre_mm=(1.0, -2.0))

    check_plan(loose_plan(("fill", FILL, lines_across(0.01)), jig=jig), STATION, FIELD)
    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        check_plan(loose_plan(("fill", FILL, lines_across(0.005)), jig=jig), STATION, FIELD)


def test_check_plan_refuses_a_hatch_line_marked_twice():
    plan = plan_of(HATCH)
    fill = plan.passes[0]
    doubled = remade(plan, [dataclasses.replace(fill, paths=(*fill.paths, fill.paths[2]))])
    plan_from_json(plan_to_json(doubled))

    with pytest.raises(PlanError, match="on top of each other"):
        check_plan(doubled, STATION, FIELD)


def test_check_plan_refuses_a_line_that_runs_back_over_itself():
    plan = plan_of(HATCH)
    fill = plan.passes[0]
    there_and_back = MarkPath(((-5.0, 5.25), (-3.0, 5.25), (-5.0, 5.25)))
    forged = remade(plan, [dataclasses.replace(fill, paths=(there_and_back, *fill.paths[1:]))])

    with pytest.raises(PlanError, match="on top of each other"):
        check_plan(forged, STATION, FIELD)


HOT = LaserParams(60.0, 500.0, 45.0)  # 0.024 J/mm; with lines 0.04 mm apart 0.6 J/mm2


def test_check_plan_adds_up_passes_that_mark_the_same_place():
    plan = loose_plan(("first", HOT, lines_across(0.04)), ("second", HOT, lines_across(0.04)))

    with pytest.raises(PlanError, match="max_dose_j_mm2") as refused:
        check_plan(plan, STATION, FIELD)

    assert "'first'" in str(refused.value)
    assert "'second'" in str(refused.value)


def test_check_plan_does_not_add_up_passes_that_mark_apart():
    # Like test-grid cells: the second square starts 0.5 mm right of the first.
    apart = loose_plan(
        ("first", HOT, lines_across(0.04)),
        ("second", HOT, lines_across(0.04, x0=37.5, x1=39.5)),
    )
    check_plan(apart, STATION, FIELD)

    # 0.05 mm apart, the marks are taken to overlap.
    close = loose_plan(
        ("first", HOT, lines_across(0.04)),
        ("second", HOT, lines_across(0.04, x0=37.05, x1=39.05)),
    )
    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        check_plan(close, STATION, FIELD)


def test_check_plan_refuses_marks_outside_the_field_window():
    # Centred at FIELD x = 60, the square's marks are at x 55..57, outside 45.
    wide = FieldCalibration(window_mm=(-100.0, -100.0, 100.0, 100.0))
    plan = loose_plan(
        ("fill", FILL, lines_across(0.5)), jig=JigCalibration(centre_mm=(60.0, 0.0)), field=wide
    )

    with pytest.raises(PlanError, match="field window"):
        check_plan(plan, STATION, FIELD)


def test_check_plan_refuses_marks_outside_the_field_window_with_the_preview_inside():
    # The preview is the 2 mm square, inside the window; one line runs on to FACE x 90,
    # which is FIELD x 50, past 45.
    wide = FieldCalibration(window_mm=(-100.0, -100.0, 100.0, 100.0))
    plan = loose_plan(
        ("fill", FILL, [((35.0, 25.25), (37.0, 25.25)), ((35.0, 26.0), (90.0, 26.0))]), field=wide
    )
    for corner in plan.preview:
        assert -45.0 <= corner[0] <= 45.0
        assert -45.0 <= corner[1] <= 45.0

    with pytest.raises(PlanError, match="marks across"):
        check_plan(plan, STATION, FIELD)


def test_assemble_plan_runs_the_stations_check_on_what_it_makes():
    # Each pass keeps every limit alone, but both mark the same lines at 0.6 J/mm2: the
    # child refuses the plan itself, with the same check the station runs.
    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        assemble_plan(
            JOB,
            "gold",
            [("first", HOT, lines_across(0.04)), ("second", HOT, lines_across(0.04))],
            face_bounds=(35.0, 25.0, 37.0, 27.0),
            jig=JigCalibration(),
            field=FIELD,
            limits=STATION,
        )
    with pytest.raises(PlanError, match="on top of each other"):
        assemble_plan(
            JOB,
            "gold",
            [("fill", FILL, lines_across(0.5) * 2)],
            face_bounds=(35.0, 25.0, 37.0, 27.0),
            jig=JigCalibration(),
            field=FIELD,
            limits=STATION,
        )


def test_check_plan_refuses_a_preview_corner_outside_the_field_window():
    # Every hatch point has y at most 5.25; the preview's top corners are at y = 5.5.
    field = FieldCalibration(window_mm=(-10.0, -10.0, 10.0, 5.4))

    with pytest.raises(PlanError, match="preview"):
        check_plan(plan_of(HATCH), STATION, field)


def test_check_plan_holds_the_size_and_time_limits():
    plan = plan_of(HATCH, OUTLINE)  # 5 paths, 16 mm of line

    check_plan(plan, PlanLimits(max_paths=5, max_mark_length_mm=16.0), FIELD)
    with pytest.raises(PlanError, match="max_paths"):
        check_plan(plan, PlanLimits(max_paths=4), FIELD)
    with pytest.raises(PlanError, match="max_mark_length_mm"):
        check_plan(plan, PlanLimits(max_mark_length_mm=15.9), FIELD)
    with pytest.raises(PlanError, match="max_seconds"):
        check_plan(plan, PlanLimits(max_seconds=plan.est_seconds * 0.99), FIELD)


def test_check_plan_works_the_time_out_again_with_the_stations_jump_speed():
    # The plan marks for 0.008 s and jumps 15 mm: 0.0155 s at 2000 mm/s.
    plan = plan_of(HATCH)

    with pytest.raises(PlanError, match="jump speed"):
        check_plan(dataclasses.replace(plan, est_seconds=0.008), STATION, FIELD)
    with pytest.raises(PlanError, match="jump speed"):
        check_plan(dataclasses.replace(plan, est_seconds=0.0155 + 1e-12), STATION, FIELD)
    # A station that jumps at 1000 mm/s needs 0.023 s for the same plan.
    with pytest.raises(PlanError, match="jump speed"):
        check_plan(plan, PlanLimits(jump_speed_mm_s=1000.0), FIELD)


def test_check_plan_refuses_limits_and_windows_it_cannot_check_against():
    plan = plan_of(HATCH)

    with pytest.raises(PlanError, match="limit"):
        check_plan(plan, PlanLimits(max_seconds=math.nan), FIELD)
    with pytest.raises(PlanError, match="field window"):
        check_plan(plan, STATION, FieldCalibration(window_mm=(math.nan, 0.0, 1.0, 1.0)))


def test_check_plan_refuses_what_is_not_a_whole_plan():
    with pytest.raises(PlanError):
        check_plan("plan", STATION, FIELD)
    with pytest.raises(PlanError, match="digest"):
        check_plan(dataclasses.replace(plan_of(HATCH), digest="0" * 64), STATION, FIELD)


def test_large_field_contour_splits_long_paths_so_compile_mark_fits_one_second_chunks():
    jig = JigCalibration(
        face_width_mm=200.0,
        face_height_mm=200.0,
        engrave_window_mm=(2.0, 2.0, 198.0, 198.0),
    )
    field = FieldCalibration(
        field_size_mm=225.0,
        swap_xy=True,
        window_mm=(-100.0, -100.0, 100.0, 100.0),
    )
    limits = PlanLimits(max_seconds=300.0, max_line_energy_j_mm=0.2, max_dose_j_mm2=5.0)
    mark_limits = MarkLimits(max_power_pct=100.0, max_seconds=300.0)
    ctrl = ControllerSettings(
        dialect="ezcad",
        laser_on_delay_us=-300,
        laser_off_delay_us=100,
        polygon_delay_us=100,
        end_delay_us=300,
        open_mo_delay_ms=8.0,
        jump_delay=50,
        jump_speed_mm_s=2000.0,
        speed_tick_ms=1.28,
        max_chunk_s=1.0,
    )

    # Case 1: 120-vertex star-like ring (~1,400 mm perimeter, under 200 points) at 800 mm/s
    star = tuple(
        (
            100.0 + (85.0 if i % 2 == 0 else 45.0) * math.cos(2.0 * math.pi * i / 120),
            100.0 + (85.0 if i % 2 == 0 else 45.0) * math.sin(2.0 * math.pi * i / 120),
        )
        for i in range(120)
    )
    star_art = Artwork(
        face_width_mm=200.0,
        face_height_mm=200.0,
        paths=(FilledPath(rings=(star,)),),
        sha256="c" * 64,
    )
    star_pass = PassSpec("outline", "contour", LaserParams(24.0, 800.0, 40.0))
    star_plan = make_plan(JOB, star_art, profile(star_pass), jig, field, limits)
    assert len(star_plan.passes[0].paths) > 1
    star_job = compile_mark(star_plan, field, ctrl)
    verify_mark(star_job, star_plan, field, ctrl, mark_limits)

    # Case 2: 180 mm square at 200 mm/s (each straight edge alone is 0.9 s -> subdivided cleanly)
    square = ((10.0, 10.0), (190.0, 10.0), (190.0, 190.0), (10.0, 190.0))
    square_art = Artwork(
        face_width_mm=200.0,
        face_height_mm=200.0,
        paths=(FilledPath(rings=(square,)),),
        sha256="d" * 64,
    )
    slow_pass = PassSpec("slow-outline", "contour", LaserParams(20.0, 200.0, 40.0))
    slow_plan = make_plan(JOB, square_art, profile(slow_pass), jig, field, limits)
    assert len(slow_plan.passes[0].paths) >= 8
    slow_job = compile_mark(slow_plan, field, ctrl)
    verify_mark(slow_job, slow_plan, field, ctrl, mark_limits)
