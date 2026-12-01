"""Adversarial checks of region.py, hatch.py, flatten.py and transform.py.

Written by a reviewer who did not write those modules. Where possible the answer is
computed a second, independent way: shapely's own polygon operations for simple polygons,
a brute-force winding count on a grid for tangled rings, shapely line intersections for
the hatch pieces, dense sampling for the flattened curves and plain matrix arithmetic for
the transform. Each failure hypothesis found is also kept as a plain test, minimised.
"""

from __future__ import annotations

import itertools
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import shapely
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from laserstation.geometry.flatten import MAX_POINTS, flatten_cubic, flatten_quadratic
from laserstation.geometry.hatch import hatch
from laserstation.geometry.region import SLIVER_AREA_MM2, Region
from laserstation.geometry.transform import FaceToField, cos_sin_deg
from laserstation.model import Artwork, FilledPath, JigCalibration

SRC_DIR = Path(__file__).resolve().parent.parent.parent / "src"

# --------------------------------------------------------------------------- helpers


def artwork(*paths: FilledPath) -> Artwork:
    return Artwork(face_width_mm=80.0, face_height_mm=61.0, paths=tuple(paths), sha256="0" * 64)


def path(rings, fill_rule="nonzero") -> FilledPath:
    return FilledPath(
        tuple(tuple((float(x), float(y)) for x, y in ring) for ring in rings), fill_rule
    )


def signed_area(ring) -> float:
    total = 0.0
    for (x1, y1), (x2, y2) in zip(ring, [*ring[1:], ring[0]], strict=True):
        total += x1 * y2 - x2 * y1
    return total / 2.0


def winding(point, rings) -> int:
    """Winding number by summing the turning angle of every edge seen from the point."""
    px, py = point
    turn = 0.0
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, [*ring[1:], ring[0]], strict=True):
            a1 = math.atan2(y1 - py, x1 - px)
            a2 = math.atan2(y2 - py, x2 - px)
            step = a2 - a1
            while step > math.pi:
                step -= 2 * math.pi
            while step < -math.pi:
                step += 2 * math.pi
            turn += step
    return round(turn / (2 * math.pi))


def distance_to_rings(point, rings) -> float:
    best = math.inf
    px, py = point
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, [*ring[1:], ring[0]], strict=True):
            dx, dy = x2 - x1, y2 - y1
            length2 = dx * dx + dy * dy
            t = (
                0.0
                if length2 == 0
                else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / length2))
            )
            best = min(best, math.hypot(px - (x1 + t * dx), py - (y1 + t * dy)))
    return best


def star(cx, cy, radii, fractions):
    """A simple polygon: corners at increasing angles round (cx, cy)."""
    angles = sorted(2 * math.pi * f for f in fractions)
    return [
        (cx + r * math.cos(a), cy + r * math.sin(a)) for r, a in zip(radii, angles, strict=False)
    ]


def angle_fractions(draw, n):
    """n increasing fractions of a turn, no two neighbours more than 0.47 turn apart."""
    jitter = draw(st.lists(st.floats(0.0, 0.4), min_size=n, max_size=n))
    return [(i + j) / n for i, j in enumerate(jitter)]


@st.composite
def star_polygons(draw, max_corners=24, min_ratio=0.2):
    """A simple polygon given with many decimals, and an optional hole inside it."""
    n = draw(st.integers(3, max_corners))
    fractions = angle_fractions(draw, n)
    gaps = [b - a for a, b in itertools.pairwise([*fractions, fractions[0] + 1.0])]
    radii = draw(st.lists(st.floats(min_ratio, 1.0), min_size=n, max_size=n))
    cx = draw(st.floats(20.0, 60.0))
    cy = draw(st.floats(15.0, 45.0))
    size = draw(st.floats(1.0, 10.0))
    exterior = star(cx, cy, [r * size for r in radii], fractions)
    hole = None
    if draw(st.booleans()):
        m = draw(st.integers(3, 10))
        hole_fractions = angle_fractions(draw, m)
        # Inside this circle the exterior's lowest corners still enclose.
        inner = size * min(radii) * math.cos(math.pi * max(gaps)) * 0.9
        hole_radii = draw(st.lists(st.floats(0.2, 1.0), min_size=m, max_size=m))
        hole = star(cx, cy, [r * inner for r in hole_radii], hole_fractions)
    return exterior, hole


def shapely_of(exterior, hole):
    polygon = shapely.Polygon(exterior, [] if hole is None else [hole])
    assert polygon.is_valid
    return polygon


def symmetric_difference_area(a, b) -> float:
    return shapely.symmetric_difference(a, b).area


def offset_of(point, cos_a, sin_a):
    return point[0] * sin_a + point[1] * cos_a


def along_of(point, cos_a, sin_a):
    return point[0] * cos_a - point[1] * sin_a


def face_point(along, offset, cos_a, sin_a):
    return (along * cos_a + offset * sin_a, -along * sin_a + offset * cos_a)


def line_number(segment, spacing, cos_a, sin_a):
    return round(offset_of(segment[0], cos_a, sin_a) / spacing - 0.5)


def oracle_pieces(shape, k, spacing, cos_a, sin_a, along_range):
    """Where line k lies inside the shape, from shapely, as sorted (start, end) along it."""
    offset = (k + 0.5) * spacing
    lo, hi = along_range
    line = shapely.LineString(
        [face_point(lo, offset, cos_a, sin_a), face_point(hi, offset, cos_a, sin_a)]
    )
    inside = shapely.intersection(shape, line)
    lines = [g for g in shapely.get_parts(inside) if g.geom_type == "LineString" and not g.is_empty]
    if not lines:
        return []
    merged = shapely.line_merge(shapely.MultiLineString(lines))
    pieces = []
    for part in shapely.get_parts(merged):
        values = [along_of(c, cos_a, sin_a) for c in part.coords]
        pieces.append((min(values), max(values)))
    return sorted(pieces)


def same_pieces(got, expected, tolerance) -> bool:
    return len(got) == len(expected) and all(
        abs(a - c) <= tolerance and abs(b - d) <= tolerance
        for (a, b), (c, d) in zip(got, expected, strict=True)
    )


def disputed_stretches(got, expected, tolerance):
    """Where two sets of pieces of one line disagree: (middle, inside according to got)
    for every stretch longer than ``tolerance`` that one set covers and the other does
    not."""
    ends = sorted({value for piece in got + expected for value in piece})
    disputed = []
    for low, high in itertools.pairwise(ends):
        if high - low <= tolerance:
            continue
        middle = (low + high) / 2
        in_got = any(a <= middle <= b for a, b in got)
        in_expected = any(a <= middle <= b for a, b in expected)
        if in_got != in_expected:
            disputed.append((middle, in_got))
    return disputed


def hatch_against_shapely(region, spacing, angle, min_length):
    """Compare every hatch line with shapely's own cut of the same line."""
    cos_a, sin_a = cos_sin_deg(angle)
    shape = region.to_shapely()
    segments = hatch(region, spacing, angle, bidirectional=True, min_length_mm=min_length)
    corners = [c for ring in region.contours() for c in ring]
    offsets = [offset_of(c, cos_a, sin_a) for c in corners]
    alongs = [along_of(c, cos_a, sin_a) for c in corners]
    along_range = (min(alongs) - 1.0, max(alongs) + 1.0)
    scale = 1.0 + max(abs(v) for v in alongs + offsets)

    by_line: dict[int, list] = {}
    numbers = []
    for start, end in segments:
        k = line_number((start, end), spacing, cos_a, sin_a)
        numbers.append(k)
        # Phase: both ends lie on line k.
        for p in (start, end):
            assert offset_of(p, cos_a, sin_a) == pytest.approx(
                (k + 0.5) * spacing, abs=1e-9 * scale
            )
        by_line.setdefault(k, []).append((start, end))
    assert numbers == sorted(numbers)

    first = math.floor(min(offsets) / spacing) - 2
    last = math.ceil(max(offsets) / spacing) + 2
    for k in range(first, last + 1):
        line_offset = (k + 0.5) * spacing
        # Lines that pass within a hair of a corner are degenerate; leave them out.
        if min(abs(o - line_offset) for o in offsets) < 1e-7 * scale:
            continue
        expected = oracle_pieces(shape, k, spacing, cos_a, sin_a, along_range)
        if any(abs((b - a) - min_length) < 1e-7 * scale for a, b in expected):
            continue
        expected = [(a, b) for a, b in expected if b - a >= min_length]
        pieces = by_line.get(k, [])
        forward = k % 2 == 0
        got = []
        for start, end in pieces:
            a, b = along_of(start, cos_a, sin_a), along_of(end, cos_a, sin_a)
            assert (b > a) == forward, (k, start, end)
            got.append((min(a, b), max(a, b)))
        if not forward:
            got.reverse()
        assert got == sorted(got)
        if same_pieces(got, expected, 1e-7 * scale):
            continue
        # Added by the fixer. shapely's overlay, the oracle above, is itself not robust
        # on the degenerate regions these random rings make, and was seen to be wrong in
        # three ways: for the ring (2.2e-16, 0) (1, 9) (0, 0) (0.03125, 0) (0, 1) it cut
        # line y = 8.225 into (-1, 0.91) and (0.91, 2), far outside the region; for the
        # triangle (0, 1) (0, 2.2e-308) (3, 2.2e-308) at 1 degree it ended line 0 at
        # along 0 instead of 1.432 where the line leaves through the bottom edge; and
        # for two triangles whose shared edge differs by one ulp it split a line at a
        # 5.5e-17 mm gap, which hatch documents as one stroke. Where the two answers
        # differ, each stretch in dispute is decided by point in polygon, which
        # involves no overlay, and hatch must be right about every one of them.
        disputed = disputed_stretches(got, expected, 1e-7 * scale)
        for middle, inside in disputed:
            point = face_point(middle, line_offset, cos_a, sin_a)
            assert shapely.intersects_xy(shape, *point) == inside, (k, got, expected, middle)
    return segments


def total_length(segments) -> float:
    return sum(math.dist(a, b) for a, b in segments)


# --------------------------------------------------- region: simple polygons vs shapely


@settings(max_examples=200, deadline=None)
@given(polygon=star_polygons(), clockwise=st.booleans())
def test_region_of_a_simple_polygon_with_or_without_a_hole_matches_shapely(polygon, clockwise):
    exterior, hole = polygon
    oracle = shapely_of(exterior, hole)
    if clockwise:
        exterior = exterior[::-1]
    rings = [exterior] if hole is None else [exterior, hole]

    region = Region.from_polygons([rings])

    shape = region.to_shapely()
    assert shape.is_valid
    assert region.area_mm2 == pytest.approx(oracle.area, rel=1e-9)
    assert symmetric_difference_area(shape, oracle) < 1e-9 * oracle.area


@settings(max_examples=200, deadline=None)
@given(polygon=star_polygons(), fill_rule=st.sampled_from(["nonzero", "evenodd"]))
def test_one_path_with_an_opposite_wound_hole_matches_shapely_under_both_rules(polygon, fill_rule):
    exterior, hole = polygon
    oracle = shapely_of(exterior, hole)
    rings = [exterior]
    if hole is not None:
        # Wind the hole the other way, as SVG design tools write it.
        if (signed_area(hole) > 0) == (signed_area(exterior) > 0):
            hole = hole[::-1]
        rings.append(hole)

    region = Region.from_artwork(artwork(path(rings, fill_rule)))

    assert symmetric_difference_area(region.to_shapely(), oracle) < 1e-9 * oracle.area


@settings(max_examples=100, deadline=None)
@given(polygon=star_polygons())
def test_hole_wound_the_same_way_fills_under_nonzero_and_cuts_under_evenodd(polygon):
    exterior, hole = polygon
    assume(hole is not None)
    if (signed_area(hole) > 0) != (signed_area(exterior) > 0):
        hole = hole[::-1]

    nonzero = Region.from_artwork(artwork(path([exterior, hole], "nonzero")))
    evenodd = Region.from_artwork(artwork(path([exterior, hole], "evenodd")))

    full = shapely.Polygon(exterior)
    assert symmetric_difference_area(nonzero.to_shapely(), full) < 1e-9 * full.area
    holed = shapely_of(exterior, hole)
    assert symmetric_difference_area(evenodd.to_shapely(), holed) < 1e-9 * full.area


# --------------------------------------- region: tangled float rings vs brute-force winding

float_corner = st.tuples(
    st.floats(0.0, 10.0, allow_subnormal=False), st.floats(0.0, 10.0, allow_subnormal=False)
)
float_ring = st.lists(float_corner, min_size=3, max_size=9)
GRID = [(0.123 + i * 0.41, 0.217 + j * 0.39) for i in range(25) for j in range(26)]


@settings(max_examples=150, deadline=None)
@given(
    rings=st.lists(float_ring, min_size=1, max_size=3),
    fill_rule=st.sampled_from(["nonzero", "evenodd"]),
)
def test_tangled_float_rings_fill_where_the_brute_force_winding_count_says(rings, fill_rule):
    region = Region.from_artwork(artwork(path(rings, fill_rule)))

    shape = region.to_shapely()
    assert shape.is_valid
    assert shape.geom_type in ("Polygon", "MultiPolygon") or shape.is_empty
    for sample in GRID:
        if distance_to_rings(sample, rings) < 1e-3:
            continue
        w = winding(sample, rings)
        expected = w != 0 if fill_rule == "nonzero" else w % 2 == 1
        assert region.contains(sample) == expected, (sample, w)


@settings(max_examples=60, deadline=None)
@given(
    rings=st.lists(float_ring, min_size=1, max_size=3),
    fill_rule=st.sampled_from(["nonzero", "evenodd"]),
)
def test_reversing_every_ring_changes_nothing(rings, fill_rule):
    forward = Region.from_artwork(artwork(path(rings, fill_rule)))
    backward = Region.from_artwork(artwork(path([r[::-1] for r in rings], fill_rule)))

    assert forward.contours() == backward.contours()


@settings(max_examples=60, deadline=None)
@given(
    rings=st.lists(float_ring, min_size=1, max_size=3),
    fill_rule=st.sampled_from(["nonzero", "evenodd"]),
    repeats=st.lists(st.integers(0, 3), min_size=27, max_size=27),
)
def test_duplicate_consecutive_points_change_nothing(rings, fill_rule, repeats):
    doubled = []
    counter = iter(repeats)
    for ring in rings:
        new = []
        for p in ring:
            new.extend([p] * (1 + next(counter)))
        doubled.append(new)

    plain = Region.from_artwork(artwork(path(rings, fill_rule)))
    with_repeats = Region.from_artwork(artwork(path(doubled, fill_rule)))

    assert plain.contours() == with_repeats.contours()


# ------------------------------------------------------------ region: scales and slivers


@settings(max_examples=80, deadline=None)
@given(polygon=star_polygons(), scale=st.sampled_from([1e-2, 0.1, 10.0, 1e3, 1e5]))
def test_huge_and_tiny_scales_keep_the_exact_area(polygon, scale):
    exterior, hole = polygon
    oracle = shapely_of(exterior, hole)
    # A hole under the sliver limit is closed on purpose; keep clear of that.
    assume(oracle.area * scale * scale > 100 * SLIVER_AREA_MM2)
    assume(hole is None or shapely.Polygon(hole).area * scale * scale > 100 * SLIVER_AREA_MM2)

    def scaled(ring):
        return [(x * scale, y * scale) for x, y in ring]

    rings = [scaled(exterior)] + ([] if hole is None else [scaled(hole)])
    region = Region.from_polygons([rings])

    assert region.area_mm2 == pytest.approx(oracle.area * scale * scale, rel=1e-9)


def test_many_tiny_squares_each_survive_and_add_up():
    side = 0.01  # 1e-4 mm2 each, a hundred times the sliver limit
    squares = [
        [[(x, y), (x + side, y), (x + side, y + side), (x, y + side)]]
        for x in np.arange(10.0, 30.0, 0.5)
        for y in np.arange(10.0, 20.0, 0.5)
    ]

    region = Region.from_polygons(squares)

    shape = region.to_shapely()
    assert shape.geom_type == "MultiPolygon"
    assert len(shape.geoms) == len(squares)
    assert region.area_mm2 == pytest.approx(len(squares) * side * side, rel=1e-9)


def test_many_tiny_squares_in_one_path_of_artwork():
    side = 0.003  # 9e-6 mm2 each
    rings = [
        [(x, y), (x + side, y), (x + side, y + side), (x, y + side)]
        for x in np.arange(10.0, 20.0, 0.25)
        for y in np.arange(10.0, 20.0, 0.25)
    ]

    region = Region.from_artwork(artwork(path(rings, "evenodd")))

    assert len(region.contours()) == len(rings)
    assert region.area_mm2 == pytest.approx(len(rings) * side * side, rel=1e-6)


@pytest.mark.parametrize("deviation", [0.0, 1e-15, 1e-12, 1e-9])
def test_near_collinear_ring_gives_an_empty_region_without_crashing(deviation):
    # Area 0.5 * 50 * deviation, under the sliver limit in every case.
    ring = [(10.0, 20.0), (35.0, 20.0 + deviation), (60.0, 20.0)]
    for fill_rule in ("nonzero", "evenodd"):
        region = Region.from_artwork(artwork(path([ring], fill_rule)))
        assert region.is_empty
        assert hatch(region, 0.05) == ()


def test_near_collinear_ring_just_over_the_sliver_limit_is_kept():
    # Base 50, height 1e-7: area 2.5e-6 mm2.
    ring = [(10.0, 20.0), (35.0, 20.0 + 1e-7), (60.0, 20.0)]
    region = Region.from_artwork(artwork(path([ring])))
    assert region.area_mm2 == pytest.approx(2.5e-6, rel=1e-6)


def test_collinear_points_with_many_decimals_along_a_ring_change_nothing():
    plain = [(10.0, 10.0), (20.0, 10.0), (20.0, 20.0), (10.0, 20.0)]
    with_extra = [
        (10.0, 10.0),
        (13.333333333333334, 10.0),
        (20.0, 10.0),
        (20.0, 14.285714285714286),
        (20.0, 20.0),
        (10.0, 20.0),
    ]
    a = Region.from_artwork(artwork(path([plain])))
    b = Region.from_artwork(artwork(path([with_extra])))
    assert a.area_mm2 == pytest.approx(b.area_mm2, rel=1e-12)
    assert symmetric_difference_area(a.to_shapely(), b.to_shapely()) < 1e-12


@settings(max_examples=60, deadline=None)
@given(polygon=star_polygons())
def test_contours_round_trip_through_from_polygons(polygon):
    exterior, hole = polygon
    region = Region.from_polygons([[exterior] + ([] if hole is None else [hole])])

    again = Region.from_artwork(artwork(path(region.contours(), "evenodd")))

    assert symmetric_difference_area(region.to_shapely(), again.to_shapely()) < 1e-9 * max(
        region.area_mm2, 1.0
    )


# ------------------------------------------- region: GEOS overlay losing whole pieces

# Two triangles in the engrave window that share the edge P-Q, except that the second
# triangle's copy of P is one unit in the last place away (math.nextafter of x). They lie
# on opposite sides of the edge, so the region is both of them: 182.39 + 37.04 mm2.
# Minimised from 22 failures in 3000 random cases of this shape. GEOS 3.13.1 unions them
# to the first triangle alone: 37 mm2 of artwork silently disappears. A union with a
# fixed precision grid (shapely.union_all(..., grid_size=1e-9)) gets all 3000 right.
P = (7.1132470612440475, 19.741372667605994)
P_NEXT = (7.113247061244048, 19.741372667605994)
Q = (46.52752349945741, 50.101781961534996)
TRIANGLE_A = [P, Q, (34.47657522036294, 50.074075188206145)]
TRIANGLE_B = [P_NEXT, Q, (16.389336088048676, 25.00714488528164)]
BOTH_AREAS = 182.3898398550416 + 37.03962882629013


def test_two_polygons_sharing_an_edge_to_one_ulp_are_both_kept():
    assert math.nextafter(P[0], math.inf) == P_NEXT[0]

    region = Region.from_polygons([[TRIANGLE_A], [TRIANGLE_B]])

    assert region.area_mm2 == pytest.approx(BOTH_AREAS, rel=1e-9)
    # Corrected by the fixer: (16.0, 24.0) was given here as "well inside triangle B",
    # but it lies 0.68 mm outside it. B's centroid is inside B and outside A.
    inside_b = shapely.Polygon(TRIANGLE_B).centroid
    assert shapely.Polygon(TRIANGLE_B).contains(inside_b)
    assert not shapely.Polygon(TRIANGLE_A).intersects(inside_b)
    assert region.contains((inside_b.x, inside_b.y))


def test_two_paths_sharing_an_edge_to_one_ulp_are_both_engraved():
    region = Region.from_artwork(artwork(path([TRIANGLE_A]), path([TRIANGLE_B])))

    assert region.area_mm2 == pytest.approx(BOTH_AREAS, rel=1e-9)


@pytest.mark.parametrize("eps", [1e-17, 1e-20, 1e-30])
def test_ring_with_two_nearly_coincident_edges_keeps_both_filled_triangles(eps):
    # Minimised by hypothesis (reversing the ring), then by hand. The ring runs
    # (0, eps) -> (1, 1) -> (0, 0) -> (0, 1) -> (1, 0). Its first two edges are the same
    # diagonal out and back, eps apart at x = 0. By the winding count both the lower
    # triangle (0,0)-(1,0)-(0.5,0.5) and the left one (0,0)-(0.5,0.5)-(0,1) have a winding
    # number of magnitude 1, so the region is 0.5 mm2. Traced forward it comes out as 0.25 mm2: the
    # faces are found and kept correctly, but the union of the kept faces drops one.
    ring = [(0.0, eps), (1.0, 1.0), (0.0, 0.0), (0.0, 1.0), (1.0, 0.0)]
    assert abs(winding((0.2, 0.5), [ring])) == 1
    assert abs(winding((0.5, 0.2), [ring])) == 1

    forward = Region.from_artwork(artwork(path([ring])))
    backward = Region.from_artwork(artwork(path([ring[::-1]])))

    assert backward.area_mm2 == pytest.approx(0.5, abs=1e-9)
    assert forward.area_mm2 == pytest.approx(0.5, abs=1e-9)


# ---------------------------------------------------------- region: a bound on the work

TANGLE_SCRIPT = """
import sys, time
from laserstation.errors import ArtworkError
from laserstation.geometry.region import Region
from laserstation.model import Artwork, FilledPath
n = int(sys.argv[1])
ring = []
for i in range(n):
    y = 10 + 40 * i / n
    ring += [(10.0, y), (70.0, y + 0.01)] if i % 2 == 0 else [(70.0, y), (10.0, y + 0.01)]
for i in range(n):
    x = 10 + 60 * i / n
    ring += [(x, 10.0), (x + 0.01, 50.0)] if i % 2 == 0 else [(x, 50.0), (x + 0.01, 10.0)]
art = Artwork(80.0, 61.0, (FilledPath((tuple(ring),), "nonzero"),), "0" * 64)
try:
    Region.from_artwork(art)
    print("built")
except ArtworkError:
    print("refused")
"""


def test_tangled_ring_of_1600_points_is_built_or_refused_within_20_seconds():
    # One ring of 400 strokes each way: 1600 corners, about 22 KB of profile SVG, far
    # inside the profile's 1 MB and 200,000 command limits. Its arrangement has about
    # 160,000 faces. The region must either be built or be refused with ArtworkError in
    # bounded time; it must not keep the planner busy for minutes.
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    try:
        result = subprocess.run(
            [sys.executable, "-c", TANGLE_SCRIPT, "400"],
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("Region.from_artwork took more than 20 s on a 1600-point ring")
    assert result.stdout.strip() in ("built", "refused"), result.stderr


# ---------------------------------------------------------- hatch: against shapely lines

angle_values = st.one_of(
    st.sampled_from([0.0, 90.0, 180.0, 270.0, -90.0, -45.0, 225.0, 359.0, 361.0, -721.5]),
    st.floats(-720.0, 720.0),
)


@settings(max_examples=150, deadline=None)
@given(
    polygon=star_polygons(),
    lines_across=st.floats(10.0, 120.0),
    angle=angle_values,
    min_length=st.sampled_from([0.0, 0.01, 0.2]),
)
def test_every_hatch_line_is_cut_exactly_where_shapely_cuts_it(
    polygon, lines_across, angle, min_length
):
    exterior, hole = polygon
    region = Region.from_polygons([[exterior] + ([] if hole is None else [hole])])
    minx, miny, maxx, maxy = region.bounds
    spacing = min(5.0, max(0.005, math.hypot(maxx - minx, maxy - miny) / lines_across))

    hatch_against_shapely(region, spacing, angle, min_length)


@settings(max_examples=80, deadline=None)
@given(
    rings=st.lists(float_ring, min_size=1, max_size=3),
    fill_rule=st.sampled_from(["nonzero", "evenodd"]),
    spacing=st.sampled_from([0.05, 0.13, 0.37]),
    angle=angle_values,
)
def test_hatch_of_tangled_float_rings_matches_shapely(rings, fill_rule, spacing, angle):
    region = Region.from_artwork(artwork(path(rings, fill_rule)))
    assume(not region.is_empty)

    hatch_against_shapely(region, spacing, angle, 0.0)


@settings(max_examples=40, deadline=None)
@given(polygon=star_polygons(), scale=st.sampled_from([1e-2, 1e2, 1e3]), angle=angle_values)
def test_hatch_at_huge_and_tiny_scales_matches_shapely(polygon, scale, angle):
    exterior, hole = polygon

    def scaled(ring):
        return [(x * scale, y * scale) for x, y in ring]

    region = Region.from_polygons([[scaled(exterior)] + ([] if hole is None else [scaled(hole)])])
    minx, miny, maxx, maxy = region.bounds
    spacing = min(5.0, max(0.005, math.hypot(maxx - minx, maxy - miny) / 40))

    hatch_against_shapely(region, spacing, angle, 0.0)


# ------------------------------------------------------- hatch: order, phase, direction


@settings(max_examples=80, deadline=None)
@given(polygon=star_polygons(), spacing=st.floats(0.05, 1.0), angle=angle_values)
def test_bidirectional_is_one_way_with_odd_lines_reversed(polygon, spacing, angle):
    exterior, hole = polygon
    region = Region.from_polygons([[exterior] + ([] if hole is None else [hole])])
    cos_a, sin_a = cos_sin_deg(angle)

    one_way = hatch(region, spacing, angle, bidirectional=False)
    both_ways = hatch(region, spacing, angle, bidirectional=True)

    expected = []
    for k, group in itertools.groupby(one_way, key=lambda s: line_number(s, spacing, cos_a, sin_a)):
        pieces = list(group)
        if k % 2 != 0:
            pieces = [(b, a) for a, b in reversed(pieces)]
        expected.extend(pieces)
    assert both_ways == tuple(expected)
    for a, b in one_way:
        assert along_of(b, cos_a, sin_a) > along_of(a, cos_a, sin_a)


@settings(max_examples=80, deadline=None)
@given(polygon=star_polygons(), spacing=st.floats(0.05, 1.0), angle=st.floats(-360.0, 360.0))
def test_half_a_turn_gives_the_same_strokes_and_a_whole_turn_the_same_plan(polygon, spacing, angle):
    exterior, hole = polygon
    region = Region.from_polygons([[exterior] + ([] if hole is None else [hole])])

    base = hatch(region, spacing, angle, min_length_mm=0.0)
    turned = hatch(region, spacing, angle + 180.0, min_length_mm=0.0)
    whole = hatch(region, spacing, angle - 360.0, min_length_mm=0.0)

    def undirected(segments):
        return sorted(tuple(sorted((round(a[0], 6), round(a[1], 6)) for a in s)) for s in segments)

    assert len(base) == len(whole)
    for (a, b), (c, d) in zip(base, whole, strict=True):
        assert math.dist(a, c) < 1e-9
        assert math.dist(b, d) < 1e-9
    assert len(base) == len(turned)
    assert np.allclose(np.array(undirected(base)), np.array(undirected(turned)), atol=2e-6)


# --------------------------------------------------------------- hatch: coverage


@settings(max_examples=120, deadline=None)
@given(
    polygon=star_polygons(max_corners=10, min_ratio=0.6),
    angle=angle_values,
    spacing=st.sampled_from([0.005, 0.02, 0.05, 0.1]),
)
def test_coverage_of_a_large_featured_polygon_is_within_two_percent(polygon, angle, spacing):
    exterior, _ = polygon
    # Scale the polygon so its smallest radius is a hundred lines.
    cx = sum(x for x, _ in exterior) / len(exterior)
    cy = sum(y for _, y in exterior) / len(exterior)
    radius = min(math.dist((cx, cy), p) for p in exterior)
    factor = 100 * spacing / radius
    ring = [(40 + (x - cx) * factor, 30 + (y - cy) * factor) for x, y in exterior]
    region = Region.from_polygons([[ring]])

    segments = hatch(region, spacing, angle)

    assert total_length(segments) * spacing == pytest.approx(region.area_mm2, rel=0.02)


# -------------------------------------------------- hatch: thin shapes and alignment


@settings(max_examples=100, deadline=None)
@given(
    x=st.floats(5.0, 60.0),
    y=st.floats(10.0, 50.0),
    length=st.floats(0.5, 15.0),
    thickness_in_lines=st.floats(0.01, 1.5),
    tilt=st.floats(-90.0, 90.0),
    angle=angle_values,
    spacing=st.sampled_from([0.02, 0.05, 0.1]),
)
def test_strokes_thinner_than_the_spacing_never_leave_the_shape(
    x, y, length, thickness_in_lines, tilt, angle, spacing
):
    thickness = thickness_in_lines * spacing
    c, s = math.cos(math.radians(tilt)), math.sin(math.radians(tilt))
    corners = [(0, 0), (length, 0), (length, thickness), (0, thickness)]
    ring = [(x + u * c - v * s, y + u * s + v * c) for u, v in corners]
    region = Region.from_polygons([[ring]])
    assume(not region.is_empty)
    shape = region.to_shapely()

    segments = hatch(region, spacing, angle, min_length_mm=0.0)

    for a, b in segments:
        outside = shapely.difference(shapely.LineString([a, b]), shape.buffer(1e-9))
        assert outside.length < 1e-9


def test_bar_exactly_one_line_tall_on_the_lines_gets_one_line():
    # Minimised from a sweep over bars whose edges are written with three decimals, as
    # the profile writes them, at 0.03 mm spacing. Line k lies at y = (k + 0.5) * 0.03,
    # so lines 300 and 301 lie at y = 9.015 and y = 9.045: exactly on the bar's top and
    # bottom edges. The documented rule draws the top edge's line (the bar lies on its
    # higher-offset side) and not the bottom edge's, so the bar gets one line. It gets
    # none: the whole bar is left unmarked.
    region = Region.from_polygons([[[(10.0, 9.015), (12.0, 9.015), (12.0, 9.045), (10.0, 9.045)]]])

    segments = hatch(region, 0.03)

    assert len(segments) == 1
    assert segments[0][0][1] == pytest.approx(9.015, abs=1e-9)


def test_bar_exactly_one_line_tall_does_not_get_a_line_on_its_lower_edge():
    # Same sweep: this bar gets two lines, one along each edge, so a line is marked
    # along the bottom edge where the shape lies on the lower-offset side.
    region = Region.from_polygons([[[(10.0, 9.225), (12.0, 9.225), (12.0, 9.255), (10.0, 9.255)]]])

    segments = hatch(region, 0.03)

    assert [round(start[1], 6) for start, _ in segments] == [9.225]


@pytest.mark.parametrize("spacing", [0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.08, 0.1])
def test_bars_on_the_lines_get_one_line_per_spacing_of_height(spacing):
    # The bar edges are written with three decimals, as the profile writes them, and lie
    # exactly on hatch lines. A bar h lines tall must get exactly h lines.
    wrong = []
    first = math.ceil(9.0 / spacing)
    for m in range(first, first + 120):
        y0 = float(f"{(m + 0.5) * spacing:.3f}")
        if abs(y0 - (m + 0.5) * spacing) > 1e-9:
            continue
        for h in (1, 2):
            y1 = float(f"{(m + h + 0.5) * spacing:.3f}")
            region = Region.from_polygons([[[(10.0, y0), (12.0, y0), (12.0, y1), (10.0, y1)]]])
            count = len(hatch(region, spacing))
            if count != h:
                wrong.append((y0, y1, count))
    assert wrong == []


@pytest.mark.parametrize("angle", [0.0, 90.0, 180.0, 270.0, -90.0])
def test_square_on_lines_at_right_angles_covers_exactly(angle):
    # A 2 x 2 mm square whose four edges lie on lines at 0.1 spacing, built from the
    # line formula itself.
    lo, hi = (100 + 0.5) * 0.1, (120 + 0.5) * 0.1
    region = Region.from_polygons([[[(lo, lo), (hi, lo), (hi, hi), (lo, hi)]]])

    segments = hatch(region, 0.1, angle)

    assert len(segments) == 20
    assert total_length(segments) * 0.1 == pytest.approx(region.area_mm2, rel=1e-9)


# ------------------------------------------------------------------ flatten: error bounds


def bezier(controls, t):
    t = np.asarray(t)[:, None]
    p = np.asarray(controls, dtype=float)
    if len(p) == 3:
        return (1 - t) ** 2 * p[0] + 2 * (1 - t) * t * p[1] + t**2 * p[2]
    return (
        (1 - t) ** 3 * p[0] + 3 * (1 - t) ** 2 * t * p[1] + 3 * (1 - t) * t**2 * p[2] + t**3 * p[3]
    )


def distance_points_to_polyline(points, polyline):
    """For each point, the distance to the nearest segment of the polyline."""
    a = polyline[:-1][None, :, :]
    b = polyline[1:][None, :, :]
    p = points[:, None, :]
    ab = b - a
    length2 = np.sum(ab * ab, axis=2)
    t = np.where(length2 > 0, np.sum((p - a) * ab, axis=2) / np.where(length2 > 0, length2, 1), 0)
    t = np.clip(t, 0, 1)
    nearest = a + t[:, :, None] * ab
    return np.min(np.linalg.norm(p - nearest, axis=2), axis=1)


def check_flattening(controls, tolerance):
    flatten = flatten_quadratic if len(controls) == 3 else flatten_cubic
    try:
        points = flatten(*controls, tolerance)
    except ValueError:
        return None
    assert 1 <= len(points) <= MAX_POINTS
    assert points[-1] == (float(controls[-1][0]), float(controls[-1][1]))
    polyline = np.array([controls[0], *points], dtype=float)
    dense_t = np.linspace(0.0, 1.0, 4001)
    curve = bezier(controls, dense_t)
    scale = 1.0 + float(np.max(np.abs(curve)))
    # Curve to polyline.
    assert float(np.max(distance_points_to_polyline(curve, polyline))) <= tolerance + 1e-9 * scale
    # Polyline to curve: densify the chords and measure against a much denser curve.
    finer = bezier(controls, np.linspace(0.0, 1.0, 40001))
    chord_t = np.linspace(0.0, 1.0, 9)[:, None, None]
    chords = (polyline[:-1][None] * (1 - chord_t) + polyline[1:][None] * chord_t).reshape(-1, 2)
    step = float(np.max(np.linalg.norm(np.diff(finer, axis=0), axis=1)))
    worst = 0.0
    for chunk in np.array_split(chords, max(1, len(chords) // 200)):
        d = np.min(np.linalg.norm(chunk[:, None, :] - finer[None, :, :], axis=2), axis=1)
        worst = max(worst, float(np.max(d)))
    assert worst <= tolerance + step / 2 + 1e-9 * scale
    return points


coordinate = st.floats(-100.0, 100.0)
point = st.tuples(coordinate, coordinate)


def memory_gib() -> float:
    """This machine's memory in GiB; infinite where the system does not say (Windows)."""
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
    except (AttributeError, OSError, ValueError):
        return math.inf


# One call of check_flattening holds 370 to 680 MB of arrays at once (measured on the dev
# PC with tracemalloc: 372 MB for a random cubic that needs 652 points at 0.001 mm, 390 MB
# for a quadratic that needs 377, 676 MB for the cusp below at 0.01 mm). On the 1 GB Pi
# that is more than the test process can get: the kernel's out-of-memory killer ended the
# whole test run there, twice. The check is plain arithmetic, the same on every platform;
# it runs in full on the dev PC.
needs_two_gib = pytest.mark.skipif(
    memory_gib() < 2.0,
    reason="the dense sampling needs up to 700 MB at once; this machine has under 2 GB",
)


@needs_two_gib
@settings(max_examples=150, deadline=None)
@given(p0=point, p1=point, p2=point, p3=point, tolerance=st.sampled_from([0.001, 0.01, 0.1, 1.0]))
def test_cubic_stays_within_the_tolerance_by_dense_sampling(p0, p1, p2, p3, tolerance):
    check_flattening((p0, p1, p2, p3), tolerance)


@needs_two_gib
@settings(max_examples=150, deadline=None)
@given(p0=point, p1=point, p2=point, tolerance=st.sampled_from([0.001, 0.01, 0.1, 1.0]))
def test_quadratic_stays_within_the_tolerance_by_dense_sampling(p0, p1, p2, tolerance):
    check_flattening((p0, p1, p2), tolerance)


@pytest.mark.parametrize(
    "controls",
    [
        # A cusp: the curve stops and turns back.
        ((0.0, 0.0), (10.0, 10.0), (0.0, 10.0), (10.0, 0.0)),
        # A loop.
        ((0.0, 0.0), (30.0, 10.0), (-20.0, 10.0), (10.0, 0.0)),
        # Collinear controls that overshoot both ends.
        ((0.0, 0.0), (-10.0, 0.0), (20.0, 0.0), (10.0, 0.0)),
        # Control points on top of the ends.
        ((0.0, 0.0), (0.0, 0.0), (10.0, 10.0), (10.0, 10.0)),
        # Many decimals far from the origin.
        ((12345.678901234, 0.1), (12345.6789, 7.123456789), (12346.1, -3.3), (12350.0, 0.0)),
        # Tiny curve.
        ((1.0, 1.0), (1.0000001, 1.0000002), (1.0000003, 0.9999999), (1.0000004, 1.0)),
    ],
    ids=["cusp", "loop", "collinear-overshoot", "coincident", "far-away", "tiny"],
)
@pytest.mark.parametrize("tolerance", [0.001, 0.01])
@needs_two_gib
def test_awkward_cubics_stay_within_the_tolerance(controls, tolerance):
    assert check_flattening(controls, tolerance) is not None


def test_flatten_of_a_huge_curve_refuses_rather_than_truncating():
    with pytest.raises(ValueError, match="too large"):
        flatten_cubic((0.0, 0.0), (1e6, 1e6), (-1e6, 1e6), (0.0, 0.0), 0.01)


# --------------------------------------------------------------- transform: compositions


def matrix_oracle(jig, p):
    theta = math.radians(jig.rotation_deg)
    rotation = np.array([[math.cos(theta), -math.sin(theta)], [math.sin(theta), math.cos(theta)]])
    flip = np.array([[1.0, 0.0], [0.0, -1.0]])
    centre_face = np.array([jig.face_width_mm / 2, jig.face_height_mm / 2])
    return rotation @ flip @ (np.asarray(p) - centre_face) + np.asarray(jig.centre_mm)


jig_values = st.builds(
    JigCalibration,
    face_width_mm=st.floats(10.0, 200.0),
    face_height_mm=st.floats(10.0, 200.0),
    centre_mm=st.tuples(st.floats(-50.0, 50.0), st.floats(-50.0, 50.0)),
    rotation_deg=st.floats(-1080.0, 1080.0),
)
face_point_values = st.tuples(st.floats(-100.0, 300.0), st.floats(-100.0, 300.0))


@settings(max_examples=200, deadline=None)
@given(jig=jig_values, p=face_point_values)
def test_transform_matches_a_plain_matrix_product(jig, p):
    got = FaceToField(jig).point(p)
    assert np.allclose(got, matrix_oracle(jig, p), atol=1e-9)


@settings(max_examples=200, deadline=None)
@given(
    a=st.floats(-720.0, 720.0),
    b=st.floats(-720.0, 720.0),
    centre=st.tuples(st.floats(-50.0, 50.0), st.floats(-50.0, 50.0)),
    p=face_point_values,
)
def test_rotating_by_a_then_by_b_is_rotating_by_a_plus_b(a, b, centre, p):
    first = FaceToField(JigCalibration(centre_mm=centre, rotation_deg=a)).point(p)
    both = FaceToField(JigCalibration(centre_mm=centre, rotation_deg=a + b)).point(p)
    cos_b, sin_b = math.cos(math.radians(b)), math.sin(math.radians(b))
    dx, dy = first[0] - centre[0], first[1] - centre[1]
    expected = (centre[0] + dx * cos_b - dy * sin_b, centre[1] + dx * sin_b + dy * cos_b)
    assert math.dist(both, expected) < 1e-9


@settings(max_examples=200, deadline=None)
@given(jig=jig_values, box=st.lists(face_point_values, min_size=2, max_size=2))
def test_bounds_hold_every_point_of_the_rectangle(jig, box):
    (x0, y0), (x1, y1) = box
    b = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    transform = FaceToField(jig)
    minx, miny, maxx, maxy = transform.bounds(b)
    for u, v in itertools.product(np.linspace(0, 1, 7), repeat=2):
        x, y = transform.point((b[0] + u * (b[2] - b[0]), b[1] + v * (b[3] - b[1])))
        assert minx - 1e-9 <= x <= maxx + 1e-9
        assert miny - 1e-9 <= y <= maxy + 1e-9


@pytest.mark.parametrize("turns", [1, -1, 3, 1000, 10**6])
@pytest.mark.parametrize("quarter", [0, 1, 2, 3])
def test_right_angles_stay_exact_after_any_whole_number_of_turns(turns, quarter):
    assert cos_sin_deg(90.0 * quarter + 360.0 * turns) == cos_sin_deg(90.0 * quarter)


@pytest.mark.parametrize("turns", [2**40])
def test_whole_turns_added_to_an_angle_change_nothing(turns):
    # Minimised: math.radians of a large angle is rounded before the cosine and sine are
    # taken, so 10 degrees plus 2**40 whole turns comes out about 1.4e-4 degrees off, and
    # 1e17 degrees (below) about 74 degrees off. The angle should be reduced modulo 360
    # (exactly, with math.fmod) before it is turned into radians.
    cos_a, sin_a = cos_sin_deg(10.0 + 360.0 * turns)
    assert cos_a == pytest.approx(math.cos(math.radians(10.0)), abs=1e-9)
    assert sin_a == pytest.approx(math.sin(math.radians(10.0)), abs=1e-9)


def test_angle_of_1e17_degrees_is_280_degrees():
    # 1e17 is exactly representable and 1e17 mod 360 is 280.
    cos_a, sin_a = cos_sin_deg(1e17)
    assert cos_a == pytest.approx(math.cos(math.radians(280.0)), abs=1e-12)
    assert sin_a == pytest.approx(math.sin(math.radians(280.0)), abs=1e-12)


@pytest.mark.parametrize("angle", [-1e-300, 1e-300, -0.0, 89.99999999999999, 90.00000000000001])
def test_angles_next_to_right_angles_are_handled_smoothly(angle):
    cos_a, sin_a = cos_sin_deg(angle)
    assert cos_a == pytest.approx(math.cos(math.radians(angle)), abs=1e-15)
    assert sin_a == pytest.approx(math.sin(math.radians(angle)), abs=1e-15)
    assert cos_a * cos_a + sin_a * sin_a == pytest.approx(1.0, abs=1e-15)
