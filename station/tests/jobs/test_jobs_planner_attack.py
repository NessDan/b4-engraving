"""Attack tests for laserstation.jobs.planner and laserstation.jobs.testgrid.

Written by a second agent that did not write the code, to find plans the contracts forbid
and wrong plans made from good inputs. Where it can, every check here is worked out
independently of the code under test:

- FACE to FIELD and back with this file's own matrices, not ``geometry.FaceToField``;
- inside or outside the artwork with this file's own winding-number test on the artwork's
  raw rings, not ``geometry.Region``;
- completeness of the hatch with shapely line intersections, line by line;
- times, lengths and doses by hand.

Some tests here failed on purpose: each failing test was a defect, reported by its name.
None is skipped or marked xfail. The defects (D1 to D8) have since been fixed; where the fix
had to change what a test expected, the test's docstring says what changed and why.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import math
import os
import random
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
import shapely
import shapely.affinity

from laserstation.errors import ArtworkError, PlanError
from laserstation.geometry import Region, text_width
from laserstation.geometry.profile import ProfileLimits, parse_profile_svg
from laserstation.jobs import planner
from laserstation.jobs.planner import (
    PlanLimits,
    assemble_plan,
    make_plan,
    plan_digest,
    plan_from_json,
    plan_to_json,
)
from laserstation.jobs.testgrid import (
    LABEL_GAP_MM,
    LABEL_HEIGHT_MM,
    GridAxis,
    GridSpec,
    grid_spec_from_json,
    grid_spec_to_json,
    make_test_grid,
)
from laserstation.model import (
    Artwork,
    CompiledPlan,
    FieldCalibration,
    FilledPath,
    JigCalibration,
    Job,
    JobState,
    LaserParams,
    MarkPath,
    MaterialProfile,
    PassSpec,
    PlanPass,
)

STATION = Path(__file__).resolve().parents[2]
SRC = STATION / "src"

SPOT_MM = 0.05
"""Research 06, section 4: one pass draws a line about one spot wide, about 0.05 mm."""

# --------------------------------------------------------------------------- inputs

FILL = LaserParams(power_pct=50.0, speed_mm_s=1200.0, frequency_khz=45.0)
HATCH45 = PassSpec(name="fill", kind="hatch", params=FILL, line_spacing_mm=0.04, angle_deg=45.0)
OUTLINE = PassSpec(
    name="outline",
    kind="contour",
    params=LaserParams(power_pct=40.0, speed_mm_s=800.0, frequency_khz=45.0),
)
# The hand case of the planner's own tests: a 2 mm square hatched at 0.5 mm.
HATCH05 = PassSpec(
    name="fill",
    kind="hatch",
    params=LaserParams(power_pct=50.0, speed_mm_s=1000.0, frequency_khz=45.0),
    line_spacing_mm=0.5,
)
OUTLINE500 = PassSpec(
    name="outline",
    kind="contour",
    params=LaserParams(power_pct=40.0, speed_mm_s=500.0, frequency_khz=30.0),
)
SQUARE = ((35.0, 25.0), (37.0, 25.0), (37.0, 27.0), (35.0, 27.0))
HAND_CORNERS = {(-5.0, 5.5), (-3.0, 5.5), (-3.0, 3.5), (-5.0, 3.5)}

JOB = Job(
    id="j_attack01",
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
GRID_JOB = dataclasses.replace(JOB, id="local-grid-attack", source="local", kind="test")

GRID_BASE = PassSpec(
    name="cell",
    kind="hatch",
    params=LaserParams(power_pct=50.0, speed_mm_s=1200.0, frequency_khz=30.0),
    line_spacing_mm=0.04,
    angle_deg=45.0,
)
GRID_LABEL = PassSpec(
    name="labels",
    kind="contour",
    params=LaserParams(power_pct=50.0, speed_mm_s=1200.0, frequency_khz=45.0),
)
G1_SPEC = GridSpec(
    grid_id="G1-ATTACK",
    rows=GridAxis("speed_mm_s", (500.0, 800.0, 1200.0, 2000.0, 3000.0, 5000.0)),
    columns=GridAxis("power_pct", (20.0, 40.0, 60.0, 80.0, 100.0)),
    base=GRID_BASE,
    label=GRID_LABEL,
)


def profile(*passes: PassSpec) -> MaterialProfile:
    return MaterialProfile(
        name="gold",
        display_name="Gold",
        lamp="gold",
        led_rgb=(1.0, 0.8, 0.2),
        calibrated=True,
        passes=tuple(passes),
    )


def artwork(*rings, fill_rule="nonzero", width=80.0, height=61.0) -> Artwork:
    return Artwork(width, height, tuple(FilledPath((ring,), fill_rule) for ring in rings), "0" * 64)


def plan_of(*passes, rings=(SQUARE,), jig=None, field=None, limits=None) -> CompiledPlan:
    return make_plan(
        JOB,
        artwork(*rings),
        profile(*passes),
        jig or JigCalibration(),
        field or FieldCalibration(),
        limits or PlanLimits(),
    )


def with_params(spec: PassSpec, **changes) -> PassSpec:
    return dataclasses.replace(spec, params=dataclasses.replace(spec.params, **changes))


def grid(spec=G1_SPEC, *, job=GRID_JOB, jig=None, field=None, limits=None) -> CompiledPlan:
    return make_test_grid(
        job, spec, jig or JigCalibration(), field or FieldCalibration(), limits or PlanLimits()
    )


def rectangle(x0, y0, x1, y1):
    return ((x0, y0), (x1, y0), (x1, y1), (x0, y1))


# ------------------------------------------------- this file's own geometry, not the code's

_RIGHT_ANGLES = {0: (1.0, 0.0), 90: (0.0, 1.0), 180: (-1.0, 0.0), 270: (0.0, -1.0)}


def cos_sin(degrees: float) -> tuple[float, float]:
    if float(degrees).is_integer() and int(degrees) % 90 == 0:
        return _RIGHT_ANGLES[int(degrees) % 360]
    radians = math.radians(degrees)
    return math.cos(radians), math.sin(radians)


def face_to_field(jig: JigCalibration, points: np.ndarray) -> np.ndarray:
    """The contract's FACE to FIELD map, written out again here."""
    c, s = cos_sin(jig.rotation_deg)
    ux = points[:, 0] - jig.face_width_mm / 2.0
    uy = -(points[:, 1] - jig.face_height_mm / 2.0)
    return np.column_stack((ux * c - uy * s + jig.centre_mm[0], ux * s + uy * c + jig.centre_mm[1]))


def field_to_face(jig: JigCalibration, points: np.ndarray) -> np.ndarray:
    """The inverse: FIELD back to FACE."""
    c, s = cos_sin(jig.rotation_deg)
    dx = points[:, 0] - jig.centre_mm[0]
    dy = points[:, 1] - jig.centre_mm[1]
    ux = dx * c + dy * s
    uy = -dx * s + dy * c
    return np.column_stack((ux + jig.face_width_mm / 2.0, jig.face_height_mm / 2.0 - uy))


def field_affine(jig: JigCalibration) -> list[float]:
    """The same map as shapely's [a, b, d, e, xoff, yoff]."""
    c, s = cos_sin(jig.rotation_deg)
    w, h = jig.face_width_mm / 2.0, jig.face_height_mm / 2.0
    cx, cy = jig.centre_mm
    return [c, s, s, -c, cx - c * w - s * h, cy - s * w + c * h]


def segments_of(plan_pass: PlanPass) -> np.ndarray:
    """Every marked segment of a pass, as an (n, 2, 2) array in FIELD mm."""
    pairs = [
        (start, end) for path in plan_pass.paths for start, end in itertools.pairwise(path.points)
    ]
    return np.array(pairs, dtype=float).reshape(-1, 2, 2)


def _edges(art: Artwork, path: FilledPath | None = None) -> tuple[np.ndarray, np.ndarray]:
    paths = art.paths if path is None else (path,)
    starts = [point for p in paths for ring in p.rings for point in ring]
    ends = [point for p in paths for ring in p.rings for point in (*ring[1:], ring[0])]
    return np.array(starts, dtype=float), np.array(ends, dtype=float)


def _winding_and_crossings(points, starts, ends, chunk=128):
    winding = np.zeros(len(points), dtype=np.int64)
    crossings = np.zeros(len(points), dtype=np.int64)
    x1, y1, x2, y2 = starts[:, 0], starts[:, 1], ends[:, 0], ends[:, 1]
    for i in range(0, len(points), chunk):
        px = points[i : i + chunk, 0:1]
        py = points[i : i + chunk, 1:2]
        side = (x2 - x1) * (py - y1) - (px - x1) * (y2 - y1)
        up = (y1 <= py) & (y2 > py) & (side > 0.0)
        down = (y1 > py) & (y2 <= py) & (side < 0.0)
        winding[i : i + chunk] = up.sum(axis=1) - down.sum(axis=1)
        crossings[i : i + chunk] = up.sum(axis=1) + down.sum(axis=1)
    return winding, crossings


def _distance_to_edges(points, starts, ends, chunk=128):
    best = np.full(len(points), np.inf)
    d = ends - starts
    length2 = np.maximum((d**2).sum(axis=1), 1e-300)
    for i in range(0, len(points), chunk):
        p = points[i : i + chunk, None, :]
        t = np.clip(((p - starts) * d).sum(axis=2) / length2, 0.0, 1.0)
        nearest = starts + t[:, :, None] * d
        best[i : i + chunk] = np.sqrt(((p - nearest) ** 2).sum(axis=2)).min(axis=1)
    return best


def inside_artwork(art: Artwork, points: np.ndarray, tolerance: float) -> np.ndarray:
    """True where a FACE point is filled by the artwork's own rings and fill rules, or lies
    within ``tolerance`` of an outline. Paths combine as a union."""
    inside = np.zeros(len(points), dtype=bool)
    for path in art.paths:
        starts, ends = _edges(art, path)
        winding, crossings = _winding_and_crossings(points, starts, ends)
        inside |= (winding != 0) if path.fill_rule == "nonzero" else (crossings % 2 == 1)
    if not inside.all():
        starts, ends = _edges(art)
        missing = ~inside
        inside[missing] = _distance_to_edges(points[missing], starts, ends) <= tolerance
    return inside


def assert_marks_inside(plan_pass, art, jig, *, tolerance=1e-6, samples=400):
    """Every marked segment lies inside the artwork, checked two independent ways."""
    segments = segments_of(plan_pass)
    if len(segments) == 0:
        return
    # 1. shapely: the artwork's region carried to FIELD by this file's own matrix.
    region = shapely.affinity.affine_transform(
        Region.from_artwork(art).to_shapely(), field_affine(jig)
    ).buffer(tolerance)
    shapely.prepare(region)
    covered = shapely.covers(region, shapely.linestrings(segments))
    assert covered.all(), (
        f"{int((~covered).sum())} of {len(segments)} segments of pass {plan_pass.name!r} "
        f"leave the artwork in FIELD, the first {segments[~covered][0].tolist()}"
    )
    # 2. This file's own point-in-polygon test on the raw rings, in FACE.
    step = max(1, len(segments) // samples)
    chosen = segments[::step]
    ts = np.array([0.0, 0.03, 0.5, 0.97, 1.0])
    points = (
        chosen[:, None, 0, :] * (1.0 - ts)[None, :, None]
        + chosen[:, None, 1, :] * (ts[None, :, None])
    )
    face = field_to_face(jig, points.reshape(-1, 2))
    inside = inside_artwork(art, face, tolerance)
    assert inside.all(), f"marked FACE points outside the artwork: {face[~inside][:3].tolist()}"


def assert_hatch_complete(plan_pass, art, jig, spacing, angle):
    """Line by line, the plan marks what shapely says the line has inside the artwork.

    Pieces shorter than 0.01 mm are dropped by ``geometry.hatch``, so each piece of a line
    may come up short by that much. A line that runs exactly along an edge is drawn only
    where the region lies on its higher-offset side, so each line is measured twice: on
    the line, and moved 1e-7 mm toward higher offsets. The plan must lie between the two.
    """
    region = Region.from_artwork(art).to_shapely()
    segments = segments_of(plan_pass)
    face = field_to_face(jig, segments.reshape(-1, 2)).reshape(-1, 2, 2)
    c, s = cos_sin(angle)
    across = np.array([s, c])
    travel = np.array([c, -s])
    offsets = face @ across
    k = np.rint(offsets.mean(axis=1) / spacing - 0.5).astype(np.int64)
    assert np.allclose(offsets, ((k + 0.5) * spacing)[:, None], atol=1e-6), "a piece is off-line"
    lengths = np.sqrt(((face[:, 1] - face[:, 0]) ** 2).sum(axis=1))
    marked: dict[int, float] = {}
    for line, length in zip(k.tolist(), lengths.tolist(), strict=True):
        marked[line] = marked.get(line, 0.0) + length

    min_x, min_y, max_x, max_y = region.bounds
    corners = np.array([(min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y)])
    corner_offsets = corners @ across
    lines = np.arange(
        math.floor(corner_offsets.min() / spacing) - 2,
        math.ceil(corner_offsets.max() / spacing) + 2,
    )
    measured = []
    for shift in (0.0, 1e-7):
        centres = ((lines + 0.5) * spacing + shift)[:, None] * across[None, :]
        far = 500.0
        references = shapely.linestrings(
            np.stack((centres - far * travel, centres + far * travel), axis=1)
        )
        inside = shapely.intersection(region, references)
        measured.append((shapely.length(inside), shapely.get_num_geometries(inside)))
    (on_line, parts_on), (shifted, parts_shifted) = measured
    most = np.maximum(on_line, shifted)
    least = np.minimum(on_line, shifted)
    parts = np.maximum(parts_on, parts_shifted)
    for line, high, low, count in zip(
        lines.tolist(), most.tolist(), least.tolist(), parts.tolist(), strict=True
    ):
        got = marked.get(line, 0.0)
        assert got <= high + 1e-6, f"line {line} marks {got} mm, only {high} mm is inside"
        assert low - got <= 0.01 * count + 1e-6, (
            f"line {line} marks {got} mm of the {low} mm inside the artwork"
        )


def assert_hatch_order(plan_pass, jig, spacing, angle, bidirectional=True):
    """Pieces by line number ascending; odd lines reversed when bidirectional."""
    segments = segments_of(plan_pass)
    face = field_to_face(jig, segments.reshape(-1, 2)).reshape(-1, 2, 2)
    c, s = cos_sin(angle)
    across = np.array([s, c])
    travel = np.array([c, -s])
    k = np.rint((face @ across).mean(axis=1) / spacing - 0.5).astype(np.int64)
    assert (np.diff(k) >= 0).all(), "hatch lines are not in ascending line order"
    along = face @ travel
    backward = (k % 2 == 1) if bidirectional else np.zeros(len(k), dtype=bool)
    assert (np.where(backward, along[:, 0] > along[:, 1], along[:, 0] < along[:, 1])).all()
    same_line = k[1:] == k[:-1]
    forward_ok = along[1:, 0] >= along[:-1, 1] - 1e-9
    backward_ok = along[1:, 0] <= along[:-1, 1] + 1e-9
    ordered = np.where(backward[1:], backward_ok, forward_ok)
    assert ordered[same_line].all(), "pieces of one line are not in travel order"


# ------------------------------------------------------------------ synthetic sample artwork

_SYNTHETIC_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" '
    b'viewBox="0 0 80 61" data-engraving-profile="1">'
    b'<path fill-rule="evenodd" d="'
    b"M 10 15 L 40 15 L 40 45 L 10 45 Z "
    b"M 16 21 L 34 21 L 34 39 L 16 39 Z "
    b"M 48 16 C 58 16 68 24 68 32 C 68 40 58 46 48 46 Z"
    b'"/>'
    b"</svg>"
)


def sample_artwork(rotation: float = 0.0) -> tuple[Artwork, JigCalibration]:
    width, height, window = 80.0, 61.0, (2.0, 9.0, 78.0, 52.0)
    limits = ProfileLimits(face_width_mm=width, face_height_mm=height, engrave_window_mm=window)
    art = parse_profile_svg(_SYNTHETIC_SVG, limits)
    jig = JigCalibration(
        face_width_mm=width, face_height_mm=height, rotation_deg=rotation, engrave_window_mm=window
    )
    return art, jig


def cross_process_plan() -> CompiledPlan:
    """A plan with a non-right jig rotation, so math.cos and math.sin are used.

    Also run by a child process in ``test_digest_and_bytes_agree_with_a_fresh_process``.
    """
    art, jig = sample_artwork(rotation=30.0)
    return make_plan(JOB, art, profile(HATCH45, OUTLINE), jig, FieldCalibration(), PlanLimits())


# =================================================================== ENERGY: the passes


@pytest.mark.parametrize(
    ("changes", "accepted"),
    [
        ({"power_pct": 10.0}, True),
        ({"power_pct": math.nextafter(10.0, 0.0)}, False),
        ({"power_pct": 9.0}, False),
        ({"power_pct": 11.0}, True),
        ({"power_pct": 100.0, "speed_mm_s": 2000.0}, True),
        ({"power_pct": math.nextafter(100.0, 200.0)}, False),
        ({"power_pct": 101.0}, False),
        ({"frequency_khz": 30.0}, True),
        ({"frequency_khz": math.nextafter(30.0, 0.0)}, False),
        ({"frequency_khz": 29.0}, False),
        ({"frequency_khz": 31.0}, True),
        ({"frequency_khz": 60.0}, True),
        ({"frequency_khz": math.nextafter(60.0, 100.0)}, False),
        ({"frequency_khz": 61.0}, False),
        ({"frequency_khz": 59.0}, True),
    ],
)
def test_power_and_frequency_on_one_above_and_one_below_each_limit(changes, accepted):
    spec = with_params(HATCH05, **changes)
    if accepted:
        plan = plan_of(spec)
        assert plan.passes[0].params == dataclasses.replace(spec.params)
    else:
        with pytest.raises(PlanError, match=r"_power_pct|_frequency_khz"):
            plan_of(spec)


@pytest.mark.parametrize(
    "bad",
    [
        {"power_pct": math.nan},
        {"power_pct": math.inf},
        {"power_pct": -50.0},
        {"power_pct": True},
        {"power_pct": "50"},
        {"frequency_khz": math.nan},
        {"frequency_khz": -45.0},
        {"frequency_khz": 0.0},
        {"speed_mm_s": math.nan},
        {"speed_mm_s": math.inf},
        {"speed_mm_s": 0.0},
        {"speed_mm_s": -0.0},
        {"speed_mm_s": -1000.0},
        {"speed_mm_s": False},
        {"pulse_width_ns": 100},
        {"pulse_width_ns": 0},
    ],
)
def test_settings_that_are_not_usable_numbers_are_refused(bad):
    with pytest.raises(PlanError):
        plan_of(with_params(HATCH05, **bad))


@pytest.mark.parametrize(
    "spacing", [math.nan, math.inf, -0.04, 0.0, 0.004999999, 5.000001, 1e-300, True, "0.04"]
)
def test_hatch_spacing_outside_the_hatch_range_is_refused(spacing):
    with pytest.raises(PlanError):
        plan_of(dataclasses.replace(HATCH05, line_spacing_mm=spacing))


@pytest.mark.parametrize(
    ("power", "speed", "spacing", "refused_by"),
    [
        (100.0, 500.0, 0.04, None),  # G1's hottest cell: exactly 1.0 J/mm2 and 0.04 J/mm
        (100.0, math.nextafter(500.0, 0.0), 0.04, "max_dose_j_mm2"),
        (100.0, 500.0, math.nextafter(0.04, 0.0), "max_dose_j_mm2"),
        (100.0, 480.0, 0.04, "max_dose_j_mm2"),
        (50.0, 250.0, 0.04, None),
        # 2 / 2 = 1.0 J/mm2, but 2 W / 40 mm/s is 0.05 J on each mm of line.
        (10.0, 40.0, 0.05, "max_line_energy_j_mm"),
        (10.0, 39.99, 0.05, "max_dose_j_mm2"),
        (10.0, 50.0, 0.04, None),  # 2 / 2 = 1.0 J/mm2 and 0.04 J/mm: on both limits
        (10.0, 49.99, 0.04, "max_dose_j_mm2"),
        (100.0, 4000.0, 0.005, None),  # the narrowest spacing: 20 / 20 = 1.0
        (100.0, 3999.0, 0.005, "max_dose_j_mm2"),
        # 1.0 J/mm2 by the formula with lines 0.5 mm apart, but 0.5 J on each mm of line.
        (100.0, 40.0, 0.5, "max_line_energy_j_mm"),
        # The widest spacing: 1.0 J/mm2 by the formula, but 5 J on each mm of line (D3),
        # at a speed the controller cannot run.
        (100.0, 4.0, 5.0, "min_speed_mm_s"),
    ],
)
def test_dose_on_and_around_the_limit_with_exact_arithmetic(power, speed, spacing, refused_by):
    """The float formula agrees with exact rational arithmetic on the float inputs.

    Corrected by the fixer of D2, D3 and D7. The rows (10, 40, 0.05) and (100, 4, 5.0) were
    "accepted": the hatch formula gives exactly 1.0 J/mm2 for both. But this file's own D3
    test asks for (100, 4, 5.0) to be refused, so the two tests contradicted each other. The
    fix adds PlanLimits.max_line_energy_j_mm (0.04 J/mm, G1's hottest cell, research 06
    verification item 1) and min_speed_mm_s (10 mm/s). Those rows are now refused by those
    limits, while the formula alone is still checked to be at most 1. Rows were added on
    both limits at once (10, 50, 0.04) and for a wide spacing at a speed the controller runs
    (100, 40, 0.5).
    """
    spec = PassSpec(
        "fill", "hatch", LaserParams(power, speed, 45.0), line_spacing_mm=spacing, angle_deg=0.0
    )
    exact = Fraction(20) * Fraction(power) / 100 / (Fraction(speed) * Fraction(spacing))
    rings = (rectangle(30.0, 20.0, 40.0, 30.0),)
    if refused_by is None:
        plan_of(spec, rings=rings)
        assert exact <= Fraction(1) * (1 + Fraction(1, 10**12))
    else:
        with pytest.raises(PlanError, match=refused_by):
            plan_of(spec, rings=rings)
        if refused_by == "max_dose_j_mm2":
            assert exact > 1
        else:  # the dose formula alone would have let it through
            assert exact <= Fraction(1) * (1 + Fraction(1, 10**12))


def test_tiny_speed_whose_product_with_the_spacing_underflows_is_a_plan_error():
    """speed x spacing = 1e-323 x 0.005 underflows to 0.0: the dose divides by zero.

    DEFECT D5: ZeroDivisionError escapes instead of PlanError.
    """
    with pytest.raises(PlanError):
        plan_of(PassSpec("fill", "hatch", LaserParams(50.0, 1e-323, 45.0), line_spacing_mm=0.005))


def test_a_number_too_large_for_a_float_is_a_plan_error():
    """DEFECT D5: a whole number of 10**400 % power raises OverflowError, not PlanError."""
    with pytest.raises(PlanError):
        plan_of(with_params(HATCH05, power_pct=10**400))


def test_contour_pass_energy_per_millimetre_is_bounded():
    """DEFECT D2: a contour pass has no energy limit at all.

    20 W at 2 mm/s round a 10 mm square: 10 J on every mm of its 40 mm outline, in 20 s.
    Every limit passes: power 100, frequency 30, speed above zero, time under 300 s. For
    scale, G1's hottest cell puts 0.04 J on each mm of line. (The compiler rounds 2 mm/s
    to one speed count, about 1.5 mm/s, so the part would get about 13 J/mm.)
    And with nothing but the time limit in the way, the planner also takes 0.004 mm/s
    round a 0.25 mm square: 5000 J/mm on paper.
    """
    square = rectangle(35.0, 25.0, 45.0, 35.0)
    slow = PassSpec("outline", "contour", LaserParams(100.0, 2.0, 30.0))
    tiny = rectangle(40.0, 30.0, 40.25, 30.25)
    crawl = PassSpec("outline", "contour", LaserParams(100.0, 0.004, 30.0))
    refused = 0
    for spec, ring in ((slow, square), (crawl, tiny)):
        try:
            plan_of(spec, rings=(ring,))
        except PlanError:
            refused += 1
    assert refused == 2, "a contour pass at 100 % and a crawl was accepted"


def test_hatch_dose_is_not_hidden_by_a_spacing_wider_than_the_beam():
    """DEFECT D3: the dose formula assumes the lines overlap; at 5 mm spacing they do not.

    100 % at 4 mm/s with 5 mm between lines is "1.0 J/mm2" by the formula, so it passes,
    but each line gets 20 W / 4 mm/s = 5 J per mm, 125 times G1's hottest cell, on a line
    about 0.05 mm wide: about 100 J/mm2 where the beam actually is.
    """
    spec = PassSpec(
        "fill", "hatch", LaserParams(100.0, 4.0, 45.0), line_spacing_mm=5.0, angle_deg=0.0
    )
    formula = 20.0 * 100.0 / 100.0 / (4.0 * 5.0)
    assert formula <= 1.0  # the contract's formula is satisfied ...
    line_dose = 20.0 * 100.0 / 100.0 / (4.0 * SPOT_MM)
    assert line_dose == pytest.approx(100.0)  # ... and the line itself gets 100 J/mm2
    with pytest.raises(PlanError):
        plan_of(spec, rings=(rectangle(30.0, 20.0, 40.0, 30.0),))


def test_stacked_hatch_passes_cannot_add_up_far_above_the_dose_limit():
    """DEFECT D4: each pass is dose-checked alone; 20 passes at 1.0 J/mm2 are accepted.

    The same 2 mm square then gets 20 J/mm2, twenty times max_dose_j_mm2.
    """
    hot = PassSpec(
        "hot", "hatch", LaserParams(100.0, 500.0, 30.0), line_spacing_mm=0.04, angle_deg=0.0
    )
    passes = [dataclasses.replace(hot, name=f"hot {n}") for n in range(20)]
    with pytest.raises(PlanError):
        plan_of(*passes)


def test_each_hatch_pass_alone_still_honours_the_dose_limit_in_a_stack():
    """Corrected by the fixer of D2 and D3: the first pass was 100 % at 40 mm/s with lines
    0.5 mm apart, 1.0 J/mm2 by the formula but 0.5 J on each mm of line. The new limit
    max_line_energy_j_mm (0.04 J/mm) refuses that first pass, so the message named 'fill'
    and never reached 'second'. The same check on lines 0.04 mm apart, where the dose is
    what binds: 100 % at 500 mm/s is exactly 1.0 J/mm2, and at 499 mm/s it is over."""
    hot = PassSpec(
        "fill", "hatch", LaserParams(100.0, 500.0, 45.0), line_spacing_mm=0.04, angle_deg=0.0
    )
    too_hot = dataclasses.replace(hot, name="second", params=LaserParams(100.0, 499.0, 45.0))
    with pytest.raises(PlanError, match=r"'second'.*max_dose_j_mm2"):
        plan_of(hot, too_hot)


# =========================================================== GEOMETRY: window and field


def test_artwork_exactly_on_the_engrave_window_edges_is_accepted_and_stays_inside():
    window = rectangle(2.0, 9.0, 78.0, 52.0)
    plan = plan_of(HATCH05, OUTLINE500, rings=(window,))
    face = field_to_face(JigCalibration(), segments_of(plan.passes[0]).reshape(-1, 2))
    assert face[:, 0].min() >= 2.0 - 1e-9
    assert face[:, 0].max() <= 78.0 + 1e-9
    assert face[:, 1].min() >= 9.0 - 1e-9
    assert face[:, 1].max() <= 52.0 + 1e-9


@pytest.mark.parametrize(
    "ring",
    [
        rectangle(2.0 - 0.001, 9.0, 78.0, 52.0),
        rectangle(2.0, 9.0 - 0.001, 78.0, 52.0),
        rectangle(2.0, 9.0, 78.0 + 0.001, 52.0),
        rectangle(2.0, 9.0, 78.0, 52.0 + 0.001),
        # A small triangle whose single corner pokes 0.001 mm out.
        ((40.0, 30.0), (78.001, 31.0), (40.0, 32.0)),
    ],
)
def test_artwork_0_001_mm_outside_the_engrave_window_is_refused(ring):
    with pytest.raises(ArtworkError, match="engrave window"):
        plan_of(HATCH05, rings=(ring,))


def test_a_jig_rotation_that_carries_in_window_artwork_out_of_the_field_window_is_refused():
    window = rectangle(2.0, 9.0, 78.0, 52.0)
    field = FieldCalibration(window_mm=(-40.0, -40.0, 40.0, 40.0))
    plan_of(HATCH05, rings=(window,), field=field)  # upright: x reaches 38, inside 40
    with pytest.raises(PlanError, match="field window"):
        plan_of(HATCH05, rings=(window,), jig=JigCalibration(rotation_deg=45.0), field=field)


def test_a_quarter_turned_jig_exactly_on_the_field_edge_is_accepted_and_a_hair_less_refused():
    window = rectangle(2.0, 9.0, 78.0, 52.0)
    jig = JigCalibration(rotation_deg=90.0)
    exact = FieldCalibration(window_mm=(-21.5, -38.0, 21.5, 38.0))
    plan = plan_of(HATCH05, rings=(window,), jig=jig, field=exact)
    points = segments_of(plan.passes[0]).reshape(-1, 2)
    assert points[:, 0].min() >= -21.5
    assert points[:, 1].max() <= 38.0
    tight = FieldCalibration(window_mm=(-21.5, -38.0, 21.5, math.nextafter(38.0, 0.0)))
    with pytest.raises(PlanError, match="field window"):
        plan_of(HATCH05, rings=(window,), jig=jig, field=tight)


def test_a_jig_centre_on_the_field_edge_allows_only_the_half_that_stays_inside():
    jig = JigCalibration(centre_mm=(45.0, 0.0))
    left = rectangle(2.0, 9.0, 40.0, 52.0)  # FIELD x from 7 to exactly 45
    plan = plan_of(HATCH05, OUTLINE500, rings=(left,), jig=jig)
    assert max(x for x, _ in plan.preview) == 45.0
    with pytest.raises(PlanError, match="field window"):
        plan_of(HATCH05, rings=(rectangle(2.0, 9.0, 40.001, 52.0),), jig=jig)


def test_preview_corners_outside_the_field_window_are_refused_even_with_no_marks_there():
    """A circle of radius 9.9 under a 45 degree jig marks inside a +-10 mm field window,
    but the corners of its FACE bounding box, which the red dot traces, land 14 mm out."""
    circle = tuple(
        (40.0 + 9.9 * math.cos(2 * math.pi * n / 64), 30.5 + 9.9 * math.sin(2 * math.pi * n / 64))
        for n in range(64)
    )
    field = FieldCalibration(window_mm=(-10.0, -10.0, 10.0, 10.0))
    plan_of(HATCH05, rings=(circle,), field=field)  # upright, the box is inside too
    with pytest.raises(PlanError, match="preview"):
        plan_of(HATCH05, rings=(circle,), jig=JigCalibration(rotation_deg=45.0), field=field)


@pytest.mark.parametrize("rotation", [0.0, 90.0, 180.0, 270.0])
def test_every_mark_of_the_sample_artwork_lies_inside_it_in_every_quarter_turn(rotation):
    art, jig = sample_artwork(rotation)
    plan = make_plan(JOB, art, profile(HATCH45, OUTLINE), jig, FieldCalibration(), PlanLimits())
    hatch_pass, contour_pass = plan.passes
    assert len(hatch_pass.paths) > 100
    assert_marks_inside(hatch_pass, art, jig)
    assert_marks_inside(contour_pass, art, jig)
    assert_hatch_order(hatch_pass, jig, 0.04, 45.0)
    if rotation == 0.0:
        assert_hatch_complete(hatch_pass, art, jig, 0.04, 45.0)


def _random_artwork(rng: random.Random) -> Artwork:
    paths = []
    for _ in range(rng.randint(1, 3)):
        rings = []
        for _ in range(rng.randint(1, 3)):
            cx, cy, radius = rng.uniform(10.0, 70.0), rng.uniform(15.0, 46.0), rng.uniform(0.5, 6.0)
            count = rng.randint(3, 12)
            angles = [rng.uniform(0.0, 2.0 * math.pi) for _ in range(count)]
            if rng.random() < 0.5:
                angles.sort()  # a star-shaped ring; otherwise it may cross itself
            rings.append(
                tuple(
                    (
                        cx + radius * rng.uniform(0.2, 1.0) * math.cos(a),
                        cy + radius * rng.uniform(0.2, 1.0) * math.sin(a),
                    )
                    for a in angles
                )
            )
        paths.append(FilledPath(tuple(rings), rng.choice(("nonzero", "evenodd"))))
    return Artwork(80.0, 61.0, tuple(paths), "0" * 64)


@pytest.mark.parametrize("rotation", [0.0, 90.0, 180.0, 270.0, 30.0, -17.5])
def test_every_mark_of_random_shapes_lies_inside_them_and_the_hatch_is_complete(rotation):
    rng = random.Random(20261115 + int(rotation * 10))
    jig = JigCalibration(rotation_deg=rotation)
    planned = 0
    for _ in range(30):
        art = _random_artwork(rng)
        spacing = rng.uniform(0.05, 0.6)
        angle = rng.choice((0.0, 45.0, 90.0, 135.0, rng.uniform(-180.0, 180.0)))
        bidirectional = rng.random() < 0.5
        spec = PassSpec(
            "fill",
            "hatch",
            LaserParams(50.0, 3000.0, 45.0),
            line_spacing_mm=spacing,
            angle_deg=angle,
            bidirectional=bidirectional,
        )
        try:
            plan = make_plan(
                JOB, art, profile(spec, OUTLINE), jig, FieldCalibration(), PlanLimits()
            )
        except ArtworkError:
            continue
        planned += 1
        assert_marks_inside(plan.passes[0], art, jig)
        assert_marks_inside(plan.passes[1], art, jig)
        assert_hatch_order(plan.passes[0], jig, spacing, angle, bidirectional)
        assert_hatch_complete(plan.passes[0], art, jig, spacing, angle)
    assert planned >= 25


COMB_HATCH = PassSpec(
    "fill", "hatch", LaserParams(50.0, 3000.0, 45.0), line_spacing_mm=0.04, angle_deg=0.0
)


@pytest.mark.parametrize("centred", [False, True])
def test_a_comb_of_slits_on_the_hatch_lines_is_never_marked(centred):
    """A 50 x 20 mm block with 400 slits 0.0001 mm tall, one per hatch line: starting
    exactly at the line, or with the line through its middle (then a mark inside a slit is
    0.00005 mm from the block, far over this test's 1e-7 mm tolerance)."""
    block = rectangle(10.0, 20.0, 60.0, 40.0)
    shift = 0.00005 if centred else 0.0
    slits = [
        rectangle(11.0, (500 + i + 0.5) * 0.04 - shift, 59.0, (500 + i + 0.5) * 0.04 - shift + 1e-4)
        for i in range(400)
    ]
    art = Artwork(80.0, 61.0, (FilledPath((block, *slits), "evenodd"),), "0" * 64)
    jig = JigCalibration()
    plan = make_plan(JOB, art, profile(COMB_HATCH), jig, FieldCalibration(), PlanLimits())
    assert_marks_inside(plan.passes[0], art, jig, tolerance=1e-7, samples=10**6)
    if centred:  # a line exactly on an edge is the hatch's own rounding call
        assert_hatch_complete(plan.passes[0], art, jig, 0.04, 0.0)


@pytest.mark.parametrize("centred", [False, True])
def test_a_comb_of_thin_bars_on_the_hatch_lines_marks_only_the_bars(centred):
    shift = 0.00005 if centred else 0.0
    bars = [
        rectangle(10.0, (500 + i + 0.5) * 0.04 - shift, 60.0, (500 + i + 0.5) * 0.04 - shift + 1e-4)
        for i in range(400)
    ]
    art = Artwork(80.0, 61.0, tuple(FilledPath((bar,)) for bar in bars), "0" * 64)
    jig = JigCalibration()
    plan = make_plan(JOB, art, profile(COMB_HATCH, OUTLINE), jig, FieldCalibration(), PlanLimits())
    assert_marks_inside(plan.passes[0], art, jig, tolerance=1e-7, samples=10**6)
    assert_marks_inside(plan.passes[1], art, jig, tolerance=1e-7)
    if centred:
        assert len(plan.passes[0].paths) == 400  # every bar is crossed by its line


def test_thousands_of_slivers_below_the_sliver_limit_are_neither_marked_nor_a_crash():
    rng = random.Random(7)
    slivers = []
    for _ in range(3000):
        x, y = rng.uniform(3.0, 79.5), rng.uniform(1.0, 60.0)  # some outside the window
        slivers.append(((x, y), (x + 0.0009, y), (x, y + 0.0009)))  # 4e-7 mm2 each
    square = rectangle(30.0, 20.0, 40.0, 30.0)
    art = artwork(square, *slivers)
    jig = JigCalibration()
    plan = make_plan(JOB, art, profile(HATCH45, OUTLINE), jig, FieldCalibration(), PlanLimits())
    only_square = artwork(square)
    for plan_pass in plan.passes:
        assert_marks_inside(plan_pass, only_square, jig)
    assert len(plan.passes[1].paths) == 1


def test_thousands_of_small_kept_islands_are_outlined_inside_and_hatched_by_none():
    islands = [
        rectangle(10.0 + 0.5 * i, 15.0 + 0.5 * j, 10.0015 + 0.5 * i, 15.0015 + 0.5 * j)
        for i in range(50)
        for j in range(40)
    ]  # 2000 squares of 2.25e-6 mm2, above the sliver limit
    art = Artwork(80.0, 61.0, (FilledPath(tuple(islands)),), "0" * 64)
    jig = JigCalibration()
    plan = make_plan(JOB, art, profile(HATCH45, OUTLINE), jig, FieldCalibration(), PlanLimits())
    assert plan.passes[0].paths == ()
    assert len(plan.passes[1].paths) == 2000
    assert_marks_inside(plan.passes[1], art, jig)


def test_hatch_spacing_larger_than_the_artwork_marks_nothing_and_is_refused_alone():
    with pytest.raises(ArtworkError):
        plan_of(dataclasses.replace(HATCH05, line_spacing_mm=5.0))


def test_hatch_spacing_larger_than_the_artwork_leaves_only_the_outline():
    plan = plan_of(dataclasses.replace(HATCH05, line_spacing_mm=5.0), OUTLINE500)
    assert plan.passes[0].paths == ()
    assert len(plan.passes[1].paths) == 1
    assert set(plan.passes[1].paths[0].points) == HAND_CORNERS


def test_a_long_contour_is_cut_into_continuous_pieces_that_close():
    circle = tuple(
        (
            40.0 + 10.0 * math.cos(2 * math.pi * n / 1000),
            30.0 + 10.0 * math.sin(2 * math.pi * n / 1000),
        )
        for n in range(1000)
    )
    plan = plan_of(OUTLINE500, rings=(circle,))
    pieces = [path.points for path in plan.passes[0].paths]
    assert all(2 <= len(piece) <= 200 for piece in pieces)
    for before, after in itertools.pairwise(pieces):
        assert after[0] == before[-1]
    assert pieces[-1][-1] == pieces[0][0]
    assert sum(len(piece) - 1 for piece in pieces) == 1000


# ===================================================================== TIME AND LENGTHS


def test_lengths_and_time_of_a_two_pass_plan_by_hand():
    """Hatch at 1000 mm/s, then the outline at 500 mm/s.

    Hatch: 4 lines of 2 mm. Outline: the 2 mm square closed, 8 mm. Jumps: centre to
    (-5, 5.25) 7.25 mm, three 0.5 mm steps, from the last hatch end (-5, 3.75) to the
    outline's first corner, and from that corner (the outline closes there) back home.
    """
    plan = plan_of(HATCH05, OUTLINE500)
    outline = plan.passes[1].paths
    assert len(outline) == 1
    first = outline[0].points[0]
    assert outline[0].points[-1] == first
    assert set(outline[0].points) == HAND_CORNERS
    jumps = 7.25 + 3 * 0.5 + math.dist((-5.0, 3.75), first) + math.hypot(*first)
    assert plan.mark_length_mm == 16.0
    assert plan.jump_length_mm == pytest.approx(jumps, abs=1e-12)
    assert plan.est_seconds == pytest.approx(8 / 1000 + 8 / 500 + jumps / 2000, abs=1e-12)
    assert plan.bounds_mm == (-5.0, 3.5, -3.0, 5.5)


def test_time_limit_exactly_at_the_estimate_passes_and_one_ulp_below_refuses():
    est = plan_of(HATCH05, OUTLINE500).est_seconds
    plan_of(HATCH05, OUTLINE500, limits=PlanLimits(max_seconds=est))
    with pytest.raises(PlanError, match="max_seconds"):
        plan_of(HATCH05, OUTLINE500, limits=PlanLimits(max_seconds=math.nextafter(est, 0.0)))


def test_mark_length_and_path_limits_on_the_edge():
    plan_of(HATCH05, OUTLINE500, limits=PlanLimits(max_mark_length_mm=16.0, max_paths=5))
    with pytest.raises(PlanError, match="max_mark_length_mm"):
        plan_of(HATCH05, OUTLINE500, limits=PlanLimits(max_mark_length_mm=15.999999))
    with pytest.raises(PlanError, match="max_paths"):
        plan_of(HATCH05, OUTLINE500, limits=PlanLimits(max_paths=4))


def test_slow_jump_speed_alone_can_push_a_plan_over_the_time_limit():
    # 15 mm of jumps at 0.05 mm/s is 300 s; with 0.008 s of marking that is over 300.
    with pytest.raises(PlanError, match="max_seconds"):
        plan_of(HATCH05, limits=PlanLimits(jump_speed_mm_s=0.05))


@pytest.mark.parametrize(
    "limits",
    [
        PlanLimits(max_seconds=math.nan),
        PlanLimits(max_dose_j_mm2=math.inf),
        PlanLimits(max_dose_j_mm2=0.0),
        PlanLimits(rated_power_w=-20.0),
        PlanLimits(min_power_pct=0.0),
        PlanLimits(max_power_pct=100.5),
        PlanLimits(min_frequency_khz=61.0),
        PlanLimits(max_paths=True),
        PlanLimits(max_paths=1.5),
        PlanLimits(jump_speed_mm_s=math.nan),
    ],
)
def test_limits_that_are_not_usable_are_refused_before_anything_is_compared(limits):
    with pytest.raises(PlanError, match="limit"):
        plan_of(HATCH05, limits=limits)


# ================================================================ ORDER AND DETERMINISM


def test_two_runs_give_byte_identical_json():
    art, jig = sample_artwork(90.0)
    first = make_plan(JOB, art, profile(HATCH45, OUTLINE), jig, FieldCalibration())
    second = make_plan(JOB, art, profile(HATCH45, OUTLINE), jig, FieldCalibration())
    assert plan_to_json(first) == plan_to_json(second)
    assert plan_from_json(plan_to_json(first)) == first


def test_digest_and_bytes_agree_with_a_fresh_process_and_another_hash_seed():
    plan = cross_process_plan()
    here = (plan.digest, hashlib.sha256(plan_to_json(plan)).hexdigest())
    script = (
        "import hashlib, importlib.util, sys\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "spec = importlib.util.spec_from_file_location('planner_attack_child', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "plan = module.cross_process_plan()\n"
        "print(plan.digest, hashlib.sha256(module.plan_to_json(plan)).hexdigest())\n"
    )
    for seed in ("0", "4242"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        done = subprocess.run(
            [sys.executable, "-c", script, str(Path(__file__).resolve()), str(SRC)],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(STATION),
            timeout=300,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        assert tuple(done.stdout.split()) == here


def _small_plan() -> CompiledPlan:
    return plan_of(HATCH05, OUTLINE500)


def _redigest(passes, preview) -> str:
    return plan_digest(passes, preview)


def test_digest_changes_with_every_coordinate_of_every_path_and_the_preview():
    plan = _small_plan()
    base = plan.digest
    for p, plan_pass in enumerate(plan.passes):
        for q, path in enumerate(plan_pass.paths):
            for i in range(len(path.points)):
                for axis in (0, 1):
                    points = [list(point) for point in path.points]
                    points[i][axis] += 0.0001
                    moved = MarkPath(tuple(tuple(point) for point in points))
                    paths = (*plan_pass.paths[:q], moved, *plan_pass.paths[q + 1 :])
                    passes = list(plan.passes)
                    passes[p] = dataclasses.replace(plan_pass, paths=paths)
                    assert _redigest(passes, plan.preview) != base, (p, q, i, axis)
    for i in range(len(plan.preview)):
        for axis in (0, 1):
            preview = [list(point) for point in plan.preview]
            preview[i][axis] -= 0.0001
            assert _redigest(plan.passes, tuple(map(tuple, preview))) != base


@pytest.mark.parametrize("field", ["power_pct", "speed_mm_s", "frequency_khz"])
def test_digest_changes_with_every_laser_setting(field):
    plan = _small_plan()
    for p, plan_pass in enumerate(plan.passes):
        params = dataclasses.replace(
            plan_pass.params, **{field: getattr(plan_pass.params, field) + 0.0001}
        )
        passes = list(plan.passes)
        passes[p] = dataclasses.replace(plan_pass, params=params)
        assert _redigest(passes, plan.preview) != plan.digest


def test_digest_changes_with_pass_order_path_order_names_and_preview_order():
    plan = _small_plan()
    hatch_pass, outline = plan.passes
    assert _redigest((outline, hatch_pass), plan.preview) != plan.digest
    shuffled = dataclasses.replace(hatch_pass, paths=hatch_pass.paths[::-1])
    assert _redigest((shuffled, outline), plan.preview) != plan.digest
    reversed_line = MarkPath(hatch_pass.paths[0].points[::-1])
    flipped = dataclasses.replace(hatch_pass, paths=(reversed_line, *hatch_pass.paths[1:]))
    assert _redigest((flipped, outline), plan.preview) != plan.digest
    renamed = dataclasses.replace(hatch_pass, name="fill ")
    assert _redigest((renamed, outline), plan.preview) != plan.digest
    rotated = (*plan.preview[1:], plan.preview[0])
    assert _redigest(plan.passes, rotated) != plan.digest
    empty = PlanPass("fill", hatch_pass.params, ())
    assert _redigest((*plan.passes, empty), plan.preview) != plan.digest
    # A path split in two marks the same line with an extra stop: a different plan.
    a, b = outline.paths[0].points[:3], outline.paths[0].points[2:]
    split = dataclasses.replace(outline, paths=(MarkPath(a), MarkPath(b)))
    assert _redigest((hatch_pass, split), plan.preview) != plan.digest


def test_digest_ignores_how_a_number_is_written_but_not_its_value():
    plan = _small_plan()
    hatch_pass, outline = plan.passes
    as_ints = dataclasses.replace(hatch_pass, params=LaserParams(50, 1000, 45))
    assert _redigest((as_ints, outline), plan.preview) == plan.digest
    zero = PlanPass("z", hatch_pass.params, (MarkPath(((0.0, 1.0), (2.0, 1.0))),))
    minus_zero = PlanPass("z", hatch_pass.params, (MarkPath(((-0.0, 1.0), (2.0, 1.0))),))
    assert _redigest((zero,), plan.preview) == _redigest((minus_zero,), plan.preview)


def test_digest_text_matches_its_documented_canonical_form():
    plan = _small_plan()

    def number(x):
        return repr(round(float(x), 4) + 0.0)

    lines = ["laserstation plan digest 1"]
    for plan_pass in plan.passes:
        p = plan_pass.params
        lines.append(
            "\t".join(
                [
                    "pass",
                    json.dumps(plan_pass.name),
                    number(p.power_pct),
                    number(p.speed_mm_s),
                    number(p.frequency_khz),
                    "none",
                ]
            )
        )
        lines.extend(
            "\t".join(["path", *(number(v) for point in path.points for v in point)])
            for path in plan_pass.paths
        )
    lines.append("\t".join(["preview", *(number(v) for point in plan.preview for v in point)]))
    text = "".join(line + "\n" for line in lines)
    assert hashlib.sha256(text.encode("ascii")).hexdigest() == plan.digest


def test_digest_tells_apart_speeds_that_differ_by_a_factor_of_two():
    """DEFECT D7: every number is rounded to 4 decimals, absolutely, not relatively.

    Speeds of 0.00002 and 0.00004 mm/s both become "0.0", so two plans whose speeds, times
    and energies differ by a factor of two share one digest. make_plan accepts both: a
    0.0011 mm square island has a 0.0044 mm outline, 220 s and 110 s. (Today the compiler
    clamps both to its slowest speed count, about 1.5 mm/s, so their bytes agree; the
    planner accepts speeds the controller cannot run and times them as if it could.)

    Corrected by the fixer of D7. jobs.md fixes the digest's form (every number written as
    repr(round(x, 4))), so the fix bounds the speeds instead: PlanLimits.min_speed_mm_s
    (10 mm/s) and max_speed_mm_s (20,000 mm/s), inside the controller's 1..65535 speed
    counts. The two crawling plans above are now refused, so they can no longer share a
    digest; and at the slowest speeds allowed, four decimals are six significant figures or
    more, so a factor of two, or 0.0001 mm/s, changes the digest.
    """
    island = rectangle(40.0, 30.0, 40.0011, 30.0011)
    for crawl in (0.00002, 0.00004):
        with pytest.raises(PlanError, match="min_speed_mm_s"):
            plan_of(
                dataclasses.replace(OUTLINE500, params=LaserParams(100.0, crawl, 30.0)),
                rings=(island,),
            )

    # 10 % at 10 mm/s is 0.2 J/mm, above the default line energy limit of 0.04.
    limits = PlanLimits(max_line_energy_j_mm=0.2)
    plans = {
        speed: plan_of(
            dataclasses.replace(OUTLINE500, params=LaserParams(10.0, speed, 30.0)),
            limits=limits,
        )
        for speed in (10.0, 10.0001, 20.0)
    }
    slow, faster = plans[10.0], plans[20.0]
    marking = [
        plan.est_seconds - plan.jump_length_mm / limits.jump_speed_mm_s for plan in plans.values()
    ]
    assert marking[0] == pytest.approx(2 * marking[2], rel=1e-9)
    assert slow.est_seconds > faster.est_seconds
    assert len({plan.digest for plan in plans.values()}) == 3


# ================================================================================ JSON


def _json_document(plan: CompiledPlan) -> dict:
    return json.loads(plan_to_json(plan))


def _encode(document: dict) -> bytes:
    return json.dumps(document, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def test_json_round_trip_is_exact():
    plan = _small_plan()
    data = plan_to_json(plan)
    assert plan_from_json(data) == plan
    assert plan_to_json(plan_from_json(data)) == data
    assert data.startswith(b'{"format":"laserstation-plan-1",')


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(extra=1),
        lambda d: d["passes"][0].update(extra=1),
        lambda d: d["passes"][0]["params"].update(extra=1),
        lambda d: d.pop("digest"),
        lambda d: d.pop("est_seconds"),
        lambda d: d["passes"][0].pop("paths"),
        lambda d: d["passes"][0]["params"].pop("pulse_width_ns"),
        lambda d: d.update(attempt=1.0),
        lambda d: d.update(attempt=True),
        lambda d: d.update(attempt=0),
        lambda d: d.update(job_id=7),
        lambda d: d.update(format="laserstation-plan-2"),
        lambda d: d["passes"][0]["params"].update(power_pct=50),
        lambda d: d["passes"][0]["params"].update(power_pct="50.0"),
        lambda d: d["passes"][0]["params"].update(power_pct=True),
        lambda d: d["passes"][0]["params"].update(power_pct=None),
        lambda d: d["passes"][0]["params"].update(pulse_width_ns=0),
        lambda d: d["passes"][0]["paths"][0][0].__setitem__(0, "-5.0"),
        lambda d: d["passes"][0]["paths"][0][0].__setitem__(0, -5),
        lambda d: d["passes"][0]["paths"][0].append([1.0, 1.0, 1.0]),
        lambda d: d["passes"][0]["paths"][0].pop(),
        lambda d: d["passes"][0]["paths"].append([[0.0, 0.0]] * 201),
        lambda d: d.update(passes=[]),
        lambda d: d.update(preview=d["preview"][:2]),
        lambda d: d.update(bounds_mm=d["bounds_mm"][:3]),
        lambda d: d.update(passes=d["passes"][::-1]),
        lambda d: d.update(digest=d["digest"].upper()),
        lambda d: d.update(est_seconds=0.0),
        lambda d: d.update(mark_length_mm=d["mark_length_mm"] + 1e-12),
        lambda d: d.update(jump_length_mm=d["jump_length_mm"] * 1.0000001),
    ],
)
def test_plan_from_json_refuses_unknown_missing_and_mistyped_content(mutate):
    document = _json_document(_small_plan())
    mutate(document)
    with pytest.raises(PlanError):
        plan_from_json(_encode(document))


@pytest.mark.parametrize(
    "text",
    [
        b'{"format":NaN}',
        b'{"format":Infinity}',
        b'{"format":-Infinity}',
        b'{"format":"laserstation-plan-1","format":"laserstation-plan-1"}',
        b"",
        b"null",
        b"[]",
        b"\xef\xbb\xbf{}",
        b'{"format":"laserstation-plan-1"}\x00',
        '{"format":"é"}'.encode(),
    ],
)
def test_plan_from_json_refuses_hostile_text(text):
    with pytest.raises(PlanError):
        plan_from_json(text)


def test_plan_from_json_refuses_nan_infinity_and_overflow_in_place_of_numbers():
    data = plan_to_json(_small_plan())
    for replacement in (b"NaN", b"Infinity", b"-Infinity", b"1e999", b"-1e999"):
        tampered = data.replace(b'"power_pct":50.0', b'"power_pct":' + replacement, 1)
        assert tampered != data
        with pytest.raises(PlanError):
            plan_from_json(tampered)


def test_plan_from_json_refuses_a_repeated_key_inside_a_pass():
    data = plan_to_json(_small_plan())
    tampered = data.replace(b'"power_pct":50.0', b'"power_pct":50.0,"power_pct":100.0', 1)
    with pytest.raises(PlanError, match="repeats"):
        plan_from_json(tampered)


def test_plan_from_json_refuses_bytes_that_are_not_exactly_the_written_form():
    data = plan_to_json(_small_plan())
    for tampered in (
        data + b"\n",
        b" " + data,
        data.replace(b",", b", ", 1),
        data.replace(b'"power_pct":50.0', b'"power_pct":50.00', 1),
        data.replace(b'"power_pct":50.0', b'"power_pct":5.0e1', 1),
        data.replace(b'"format":"laserstation-plan-1",', b"", 1)[:-1]
        + b',"format":"laserstation-plan-1"}',
    ):
        assert tampered != data
        with pytest.raises(PlanError):
            plan_from_json(tampered)


def _spans(data: bytes, start_key: bytes, end_key: bytes) -> range:
    start = data.index(start_key)
    end = data.index(end_key, start)
    return range(start, end)


def test_one_digit_changed_anywhere_in_the_geometry_or_figures_is_refused():
    """Every digit of the passes, preview, bounds, lengths and digest, changed in turn."""
    data = plan_to_json(_small_plan())
    positions = [
        *_spans(data, b'"passes"', b'"est_seconds"'),
        *_spans(data, b'"digest"', b"}"),
    ]
    tried = 0
    for i in positions:
        character = data[i : i + 1]
        if character.isdigit() or character in b"abcdef":
            alphabet = b"0123456789" if character.isdigit() else b"0123456789abcdef"
            replacement = alphabet[(alphabet.index(character) + 1) % len(alphabet) :][:1]
            tampered = data[:i] + replacement + data[i + 1 :]
            with pytest.raises(PlanError):
                plan_from_json(tampered)
            tried += 1
    assert tried > 100


def test_the_digest_of_another_plan_is_refused():
    plan = _small_plan()
    other = plan_of(with_params(HATCH05, power_pct=51.0), OUTLINE500)
    document = _json_document(plan)
    document["digest"] = other.digest
    with pytest.raises(PlanError, match="digest"):
        plan_from_json(_encode(document))


def test_plan_from_json_refuses_an_estimate_that_leaves_out_its_own_jumps():
    """DEFECT D8: est_seconds may be lowered to the marking time alone.

    The small plan marks for 0.024 s and jumps 9.5 mm or more. A file that says 0.024 s
    is accepted, so a plan whose jumps take it over max_seconds can claim to be inside.

    Corrected by the fixer of D8. jobs.md gives plan_from_json only the bytes, and neither
    the file nor CompiledPlan carries the jump speed, so plan_from_json can only require
    the estimate to be at least the marking time. Making it refuse exactly 0.024 would be
    cosmetic: 0.024 + 1e-12 would pass. The station reads a plan from the worker child and
    then checks it with planner.check_plan(plan, limits, field) (station-addendum,
    section 4), which works the time out again with the station's own jump speed and
    refuses any other figure. So this test now reads and checks, as the station does, and
    tries the estimate just above the marking time too.
    """
    plan = _small_plan()
    marking = 8 / 1000 + 8 / 500
    assert plan.est_seconds > marking + 0.004

    def read_and_check(data: bytes) -> CompiledPlan:
        read_back = plan_from_json(data)
        planner.check_plan(read_back, PlanLimits(), FieldCalibration())
        return read_back

    assert read_and_check(plan_to_json(plan)) == plan
    for lowered in (marking, marking + 1e-12, plan.est_seconds - 1e-12):
        document = _json_document(plan)
        document["est_seconds"] = lowered
        with pytest.raises(PlanError, match="jump speed"):
            read_and_check(_encode(document))


@pytest.mark.parametrize(
    "nesting",
    [b"[" * 1_000_000 + b"]" * 1_000_000, b'{"a":' * 500_000 + b"1" + b"}" * 500_000],
    ids=["arrays", "objects"],
)
def test_a_megabyte_of_nesting_is_a_plan_error_and_does_not_crash_the_process(nesting, tmp_path):
    """Run in a child so a crash of the interpreter would show as a failure here."""
    source = tmp_path / "nested.json"
    source.write_bytes(nesting)
    script = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from laserstation.errors import PlanError\n"
        "from laserstation.jobs.planner import plan_from_json\n"
        "data = open(sys.argv[2], 'rb').read()\n"
        "try:\n"
        "    plan_from_json(data)\n"
        "except PlanError:\n"
        "    print('PlanError')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(SRC), str(source)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "PlanError"


def test_plan_from_json_refuses_anything_larger_than_its_limit_unread():
    with pytest.raises(PlanError, match="larger"):
        plan_from_json(b" " * (planner.MAX_PLAN_JSON_BYTES + 1))


def test_plan_from_json_refuses_text_given_as_str():
    with pytest.raises(PlanError):
        plan_from_json(plan_to_json(_small_plan()).decode("ascii"))


# ======================================== the trusted parent's check (station addendum §4)


def _forged(kind: str) -> tuple[CompiledPlan, FieldCalibration]:
    """A self-consistent plan file that breaks one limit, as an untrusted child could
    write it. Returns the plan and the station's field calibration."""
    plan = _small_plan()
    if kind == "field":
        wide = FieldCalibration(window_mm=(-500.0, -500.0, 500.0, 500.0))
        jig = JigCalibration(centre_mm=(200.0, 0.0))
        faces = [("fill", HATCH05.params, [((35.0, 25.25), (37.0, 25.25))])]
        forged = assemble_plan(
            JOB,
            "gold",
            faces,
            face_bounds=(35.0, 25.0, 37.0, 27.0),
            jig=jig,
            field=wide,
            limits=PlanLimits(),
        )
        return forged, FieldCalibration()
    changes = {
        "frequency": {"frequency_khz": 20.0},
        "power floor": {"power_pct": 5.0},
        "dose": {"speed_mm_s": 10.0},  # 20 W x 50 % / (10 mm/s x 0.5 mm) = 2 J/mm2
    }[kind]
    passes = (
        dataclasses.replace(
            plan.passes[0], params=dataclasses.replace(plan.passes[0].params, **changes)
        ),
        *plan.passes[1:],
    )
    forged = dataclasses.replace(
        plan, passes=passes, digest=plan_digest(passes, plan.preview), est_seconds=100.0
    )
    return forged, FieldCalibration()


@pytest.mark.parametrize("kind", ["frequency", "power floor", "dose", "field"])
def test_the_trusted_parent_can_check_a_plan_from_the_child_against_the_limits(kind):
    """DEFECT D1: station-addendum §4 needs ``jobs.planner.check_plan(plan, limits, field)``
    ("add it if the planner does not have it"). The planner has none, and
    ``plan_from_json``, the only check the parent has, accepts plans at 20 kHz, at 5 %
    power, at twice the dose limit and 200 mm off the field window. The byte verifier
    checks none of the power floor or the dose (addendum, "Still open").
    """
    forged, field = _forged(kind)
    read_back = plan_from_json(plan_to_json(forged))  # accepted: nothing here checks limits
    assert read_back == forged
    check_plan = getattr(planner, "check_plan", None)
    assert callable(check_plan), "laserstation.jobs.planner has no check_plan(plan, limits, field)"
    with pytest.raises(PlanError):
        check_plan(read_back, PlanLimits(), field)


# ================================================================================ GRID


def _cell_passes(plan):
    return [plan_pass for plan_pass in plan.passes if plan_pass.name.startswith("cell r")]


def _cell_rc(name: str) -> tuple[int, int]:
    row, column = name.removeprefix("cell r").split(" c")
    return int(row), int(column)


def _cell_settings(spec: GridSpec, row: int, column: int) -> dict[str, float]:
    settings = {
        "power_pct": spec.base.params.power_pct,
        "speed_mm_s": spec.base.params.speed_mm_s,
        "frequency_khz": spec.base.params.frequency_khz,
        "line_spacing_mm": spec.base.line_spacing_mm,
    }
    settings[spec.rows.name] = spec.rows.values[row - 1]
    settings[spec.columns.name] = spec.columns.values[column - 1]
    return settings


def _gentleness(settings: dict[str, float], row: int, column: int):
    dose = (
        20.0
        * settings["power_pct"]
        / 100.0
        / (settings["speed_mm_s"] * settings["line_spacing_mm"])
    )
    return (dose, settings["power_pct"] / settings["frequency_khz"], row, column)


def _assert_gentlest_first_and_grouped(spec: GridSpec, plan: CompiledPlan):
    cells = _cell_passes(plan)
    assert len(cells) == len(spec.rows.values) * len(spec.columns.values)
    keys, frequencies = [], []
    for cell in cells:
        row, column = _cell_rc(cell.name)
        settings = _cell_settings(spec, row, column)
        assert cell.params.power_pct == settings["power_pct"]
        assert cell.params.speed_mm_s == settings["speed_mm_s"]
        assert cell.params.frequency_khz == settings["frequency_khz"]
        keys.append(_gentleness(settings, row, column))
        frequencies.append(settings["frequency_khz"])
    assert keys[0] == min(keys), "the first cell marked is not the gentlest"
    changes = sum(1 for a, b in itertools.pairwise(frequencies) if a != b)
    assert changes == len(set(frequencies)) - 1, "cells of one frequency are not together"
    start = 0
    for end in range(1, len(cells) + 1):
        if end == len(cells) or frequencies[end] != frequencies[start]:
            assert keys[start:end] == sorted(keys[start:end])
            start = end
    assert plan.passes[-1].name == spec.label.name


def test_g1_cells_are_marked_gentlest_first_by_dose():
    spec = dataclasses.replace(G1_SPEC, base=dataclasses.replace(GRID_BASE, line_spacing_mm=0.2))
    _assert_gentlest_first_and_grouped(spec, grid(spec))


def test_a_frequency_axis_groups_cells_and_still_marks_the_gentlest_first():
    spec = dataclasses.replace(
        G1_SPEC,
        rows=GridAxis("frequency_khz", (60.0, 30.0, 45.0)),
        columns=GridAxis("speed_mm_s", (800.0, 500.0, 1200.0, 2000.0)),
        base=dataclasses.replace(GRID_BASE, line_spacing_mm=0.2),
    )
    _assert_gentlest_first_and_grouped(spec, grid(spec))


def test_equal_doses_go_by_the_lower_pulse_energy():
    spec = dataclasses.replace(
        G1_SPEC,
        rows=GridAxis("frequency_khz", (30.0,)),
        columns=GridAxis("power_pct", (40.0, 20.0)),
        base=dataclasses.replace(GRID_BASE, line_spacing_mm=0.2),
    )
    # 40 % at 1200 mm/s and 20 % at 600 mm/s would tie on dose; here only power differs,
    # so the order is plain dose order: 20 % first.
    plan = grid(spec)
    assert [cell.name for cell in _cell_passes(plan)] == ["cell r1 c2", "cell r1 c1"]
    tie = dataclasses.replace(
        spec,
        rows=GridAxis("speed_mm_s", (1200.0, 600.0)),
        columns=GridAxis("power_pct", (40.0, 20.0)),
    )
    names = [cell.name for cell in _cell_passes(grid(tie))]
    assert names.index("cell r2 c2") < names.index("cell r1 c1")  # equal dose, 20 % first


def _label_boxes(spec: GridSpec, texts_columns, texts_rows):
    """Where the labels are laid out, worked out from the module docstring.

    Updated by the fixer of D6: a row value centred on a cell smaller than the labels
    reaches ``overhang`` past its row, so the column values and the grid id now move out by
    that much (testgrid's docstring). With 5 mm cells the overhang is 0 and nothing moves.
    """
    pitch = spec.cell_mm + spec.gap_mm
    left, top = spec.origin_face_mm
    right = left + (len(spec.columns.values) - 1) * pitch + spec.cell_mm
    bottom = top + (len(spec.rows.values) - 1) * pitch + spec.cell_mm
    h = LABEL_HEIGHT_MM
    overhang = max(0.0, (h - spec.cell_mm) / 2.0)
    boxes = []
    for j, text in enumerate(texts_columns):
        w = text_width(text, h)
        x0 = left + j * pitch + (spec.cell_mm - w) / 2.0
        baseline = top - LABEL_GAP_MM - overhang
        boxes.append((x0, baseline - h, x0 + w, baseline))
    for i, text in enumerate(texts_rows):
        base = top + i * pitch + (spec.cell_mm + h) / 2.0
        boxes.append(
            (right + LABEL_GAP_MM, base - h, right + LABEL_GAP_MM + text_width(text, h), base)
        )
    w = text_width(spec.grid_id, h)
    id_top = bottom + LABEL_GAP_MM + overhang
    boxes.append((left, id_top, left + w, id_top + h))
    return boxes


def _box_gap(a, b) -> float:
    return max(b[0] - a[2], a[0] - b[2], b[1] - a[3], a[1] - b[3])


def _cell_squares(spec: GridSpec):
    pitch = spec.cell_mm + spec.gap_mm
    left, top = spec.origin_face_mm
    return {
        (i + 1, j + 1): (
            left + j * pitch,
            top + i * pitch,
            left + j * pitch + spec.cell_mm,
            top + i * pitch + spec.cell_mm,
        )
        for i in range(len(spec.rows.values))
        for j in range(len(spec.columns.values))
    }


def _assert_grid_layout(spec, plan, jig, texts_columns, texts_rows):
    squares = _cell_squares(spec)
    window = jig.engrave_window_mm
    for cell in _cell_passes(plan):
        x0, y0, x1, y1 = squares[_cell_rc(cell.name)]
        face = field_to_face(jig, segments_of(cell).reshape(-1, 2))
        assert len(face) > 0
        assert (face[:, 0] >= x0 - 1e-9).all()
        assert (face[:, 0] <= x1 + 1e-9).all()
        assert (face[:, 1] >= y0 - 1e-9).all()
        assert (face[:, 1] <= y1 + 1e-9).all()
    boxes = _label_boxes(spec, texts_columns, texts_rows)
    for a in range(len(boxes)):
        for b in range(a + 1, len(boxes)):
            gap = _box_gap(boxes[a], boxes[b])
            assert gap >= LABEL_GAP_MM - 1e-9, f"labels {a} and {b} are {gap} mm apart"
    label = plan.passes[-1]
    face = field_to_face(jig, np.array([p for path in label.paths for p in path.points]))
    for x, y in face.tolist():
        assert window[0] - 1e-9 <= x <= window[2] + 1e-9
        assert window[1] - 1e-9 <= y <= window[3] + 1e-9
        assert any(
            b[0] - 1e-9 <= x <= b[2] + 1e-9 and b[1] - 1e-9 <= y <= b[3] + 1e-9 for b in boxes
        ), f"label point ({x}, {y}) is in no label's box"
        for square in squares.values():
            assert _box_gap((x, y, x, y), square) >= LABEL_GAP_MM - 1e-9


def _fit_grid(rows: int, columns: int) -> GridSpec:
    speeds = (5000.0, 4000.0, 3000.0, 2500.0, 2000.0, 1500.0, 1200.0, 1000.0, 800.0, 500.0)
    powers = (*(float(10 + 9 * n) for n in range(11)), 95.0, 85.0, 75.0)
    return dataclasses.replace(
        G1_SPEC,
        grid_id="G9-WIDEST-ATTACK",
        rows=GridAxis("speed_mm_s", speeds[:rows]),
        columns=GridAxis("power_pct", powers[:columns]),
        base=dataclasses.replace(GRID_BASE, line_spacing_mm=0.25),
    )


def _fits(spec: GridSpec) -> bool:
    try:
        grid(spec)
    except PlanError:
        return False
    return True


@pytest.mark.parametrize("rotation", [0.0, 90.0])
def test_the_largest_grid_that_fits_keeps_labels_clear_of_cells_and_inside_the_window(rotation):
    rows = 1
    while rows < 10 and _fits(_fit_grid(rows + 1, 1)):
        rows += 1
    columns = 1
    while columns < 14 and _fits(_fit_grid(rows, columns + 1)):
        columns += 1
    assert (rows, columns) == (6, 11)
    spec = _fit_grid(rows, columns)
    jig = JigCalibration(rotation_deg=rotation)
    plan = grid(spec, jig=jig)
    texts_columns = [str(int(v)) for v in spec.columns.values]
    texts_rows = [str(int(v)) for v in spec.rows.values]
    _assert_grid_layout(spec, plan, jig, texts_columns, texts_rows)
    _assert_gentlest_first_and_grouped(spec, plan)


def test_grid_labels_of_small_cells_keep_their_stated_gap_from_each_other():
    """DEFECT D6: with cells smaller than the label height, the last row's value comes
    0.25 mm above the grid id, not the LABEL_GAP_MM the module promises between labels."""
    spec = GridSpec(
        grid_id="G1-SMALL-CELLS",
        rows=GridAxis("speed_mm_s", (500.0, 800.0)),
        columns=GridAxis("line_spacing_mm", (1.0,)),
        base=dataclasses.replace(GRID_BASE, angle_deg=0.0),
        label=GRID_LABEL,
        cell_mm=1.0,
        gap_mm=1.0,
    )
    plan = grid(spec)
    _assert_grid_layout(spec, plan, JigCalibration(), ["1"], ["500", "800"])


def test_an_axis_with_one_value_and_an_axis_with_repeated_values():
    single = dataclasses.replace(
        G1_SPEC, rows=GridAxis("speed_mm_s", (1200.0,)), columns=GridAxis("power_pct", (40.0,))
    )
    assert len(_cell_passes(grid(single))) == 1
    repeated = dataclasses.replace(
        G1_SPEC,
        rows=GridAxis("speed_mm_s", (1200.0, 1200.0)),
        columns=GridAxis("power_pct", (40.0, 40.0)),
    )
    plan = grid(repeated)
    cells = _cell_passes(plan)
    assert len(cells) == 4
    assert len({cell.params for cell in cells}) == 1


def test_a_grid_with_one_cell_over_the_dose_limit_is_refused_whole_and_names_the_cell():
    spec = dataclasses.replace(
        G1_SPEC,
        rows=GridAxis("speed_mm_s", (500.0, 480.0)),
        columns=GridAxis("power_pct", (20.0, 100.0)),
    )
    with pytest.raises(PlanError, match=r"row 2, column 2.*max_dose_j_mm2"):
        grid(spec)


@pytest.mark.parametrize(
    "label",
    [
        with_params(GRID_LABEL, power_pct=101.0),
        with_params(GRID_LABEL, power_pct=9.99),
        with_params(GRID_LABEL, frequency_khz=29.9),
        with_params(GRID_LABEL, frequency_khz=60.1),
        with_params(GRID_LABEL, speed_mm_s=0.0),
        with_params(GRID_LABEL, speed_mm_s=math.nan),
        with_params(GRID_LABEL, pulse_width_ns=50),
        dataclasses.replace(
            with_params(GRID_LABEL, power_pct=100.0, speed_mm_s=100.0),
            kind="hatch",
            line_spacing_mm=0.04,
        ),
    ],
)
def test_a_label_pass_over_the_limits_refuses_the_grid(label):
    with pytest.raises(PlanError):
        grid(dataclasses.replace(G1_SPEC, label=label))


def test_label_pass_energy_per_millimetre_is_bounded():
    """DEFECT D2 again, through the grid: the label strokes are a contour pass.

    100 % at 2 mm/s over a 2 x 2 grid's labels is accepted: 10 J on every millimetre of
    about 78 mm of single-stroke text, 250 times G1's hottest cell, in about 40 s.
    """
    label = with_params(GRID_LABEL, power_pct=100.0, speed_mm_s=2.0, frequency_khz=30.0)
    spec = dataclasses.replace(
        G1_SPEC,
        rows=GridAxis("speed_mm_s", (500.0, 5000.0)),
        columns=GridAxis("power_pct", (20.0, 100.0)),
        label=label,
    )
    with pytest.raises(PlanError):
        grid(spec)


@pytest.mark.parametrize(
    "spec",
    [
        dataclasses.replace(
            G1_SPEC,
            columns=GridAxis("speed_mm_s", (1200.0,)),
            rows=GridAxis("line_spacing_mm", (0.04,)),
            cell_mm=1.0,
            gap_mm=0.5,
        ),  # 1.5 mm labels in a 1.5 mm pitch
        dataclasses.replace(  # a grid id 50 mm wide from x 30
            G1_SPEC, grid_id="G1-" + "W" * 29, origin_face_mm=(30.0, 12.0)
        ),
        dataclasses.replace(  # '1200' is 4.6 mm wide, columns 3.5 mm apart
            G1_SPEC,
            columns=GridAxis("speed_mm_s", (1200.0, 1500.0)),
            rows=GridAxis("power_pct", (20.0,)),
            cell_mm=2.5,
            gap_mm=1.0,
        ),
        dataclasses.replace(G1_SPEC, origin_face_mm=(1.0, 12.0)),
        dataclasses.replace(G1_SPEC, origin_face_mm=(6.0, 9.5)),  # column labels above y 9
        dataclasses.replace(G1_SPEC, cell_mm=1e308),
        dataclasses.replace(G1_SPEC, cell_mm=math.nan),
        dataclasses.replace(G1_SPEC, gap_mm=0.0),
        dataclasses.replace(G1_SPEC, grid_id="g1-lower"),
        dataclasses.replace(G1_SPEC, grid_id=""),
        dataclasses.replace(G1_SPEC, rows=GridAxis("power_pct", (20.0,))),
        dataclasses.replace(G1_SPEC, rows=GridAxis("speed_mm_s", ())),
        dataclasses.replace(G1_SPEC, rows=GridAxis("speed_mm_s", (math.inf,))),
        dataclasses.replace(G1_SPEC, rows=GridAxis("angle_deg", (0.0,))),
        dataclasses.replace(G1_SPEC, base=dataclasses.replace(GRID_BASE, kind="contour")),
    ],
)
def test_grids_that_cannot_be_laid_out_or_are_malformed_are_refused(spec):
    with pytest.raises(PlanError):
        grid(spec)


def test_only_a_local_test_job_may_carry_a_grid():
    for job in (
        JOB,
        dataclasses.replace(GRID_JOB, kind="order"),
        dataclasses.replace(GRID_JOB, source="backend"),
    ):
        with pytest.raises(PlanError, match="local test job"):
            grid(job=job)


def test_a_grid_value_too_large_for_a_float_is_a_plan_error():
    """DEFECT D5: a whole number of 10**400 in an axis raises OverflowError."""
    with pytest.raises(PlanError):
        grid(dataclasses.replace(G1_SPEC, rows=GridAxis("speed_mm_s", (10**400,))))


def test_grid_spec_json_with_a_huge_whole_number_is_a_plan_error():
    """DEFECT D5: grid_spec_from_json reads a 401-digit whole number and math.isfinite
    raises OverflowError; the function promises PlanError for everything it refuses."""
    text = grid_spec_to_json(G1_SPEC).replace('"cell_mm":5.0', '"cell_mm":1' + "0" * 400)
    with pytest.raises(PlanError):
        grid_spec_from_json(text)


def test_grid_spec_json_round_trip_and_hostile_inputs():
    text = grid_spec_to_json(G1_SPEC)
    assert grid_spec_from_json(text) == G1_SPEC
    for tampered in (
        text.replace('"cell_mm":5.0', '"cell_mm":NaN'),
        text.replace('"cell_mm":5.0', '"cell_mm":"5.0"'),
        text.replace('"cell_mm":5.0', '"cell_mm":true'),
        text.replace('"cell_mm":5.0', '"cell_mm":5.0,"cell_mm":0.5'),
        text.replace('"cell_mm":5.0', '"cell_mm":5.0,"extra":1'),
        text.replace('"cell_mm":5.0,', ""),
        text.replace('"pulse_width_ns":null', '"pulse_width_ns":0', 1),
        text.replace('"bidirectional":true', '"bidirectional":1', 1),
        "[" * 100_000,
        text + " " * 100_000,
    ):
        assert tampered != text
        with pytest.raises(PlanError):
            grid_spec_from_json(tampered)
