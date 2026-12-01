"""Tests for laserstation.geometry.region: which area of the face gets engraved.

The fill rules are checked against areas worked out by hand, and against a winding
number computed here by a different method from the one the code uses (summing the
angles a ring sweeps as seen from the point).
"""

from __future__ import annotations

import math
import time

import pytest
import shapely
from hypothesis import given, settings
from hypothesis import strategies as st

import laserstation.geometry as geometry
from laserstation.errors import ArtworkError
from laserstation.geometry.region import Region
from laserstation.model import Artwork, FilledPath

# ------------------------------------------------------------------------- helpers


def artwork(*paths):
    return Artwork(face_width_mm=80.0, face_height_mm=61.0, paths=tuple(paths), sha256="")


def path(rings, fill_rule="nonzero"):
    return FilledPath(rings=tuple(tuple(ring) for ring in rings), fill_rule=fill_rule)


def region_of(rings, fill_rule="nonzero"):
    return Region.from_artwork(artwork(path(rings, fill_rule)))


def square(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def canonical(ring):
    """A ring as a list that starts at its smallest point and runs the smaller way round,
    so two descriptions of the same closed ring compare equal."""
    ring = [tuple(point) for point in ring]
    start = ring.index(min(ring))
    forward = ring[start:] + ring[:start]
    backward = [forward[0], *reversed(forward[1:])]
    return min(forward, backward)


def canonical_rings(rings):
    return sorted(canonical(ring) for ring in rings)


def winding_by_angles(point, ring):
    """How many times ``ring`` goes round ``point``: the angles it sweeps, in whole turns."""
    px, py = point
    swept = 0.0
    for i in range(len(ring)):
        ax, ay = ring[i][0] - px, ring[i][1] - py
        bx, by = ring[(i + 1) % len(ring)][0] - px, ring[(i + 1) % len(ring)][1] - py
        swept += math.atan2(ax * by - ay * bx, ax * bx + ay * by)
    return round(swept / (2.0 * math.pi))


def distance_to_ring(point, ring):
    px, py = point
    nearest = math.inf
    for i in range(len(ring)):
        ax, ay = ring[i]
        bx, by = ring[(i + 1) % len(ring)]
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        t = 0.0 if length_sq == 0.0 else ((px - ax) * dx + (py - ay) * dy) / length_sq
        t = min(1.0, max(0.0, t))
        nearest = min(nearest, math.hypot(px - (ax + t * dx), py - (ay + t * dy)))
    return nearest


A = square(0, 0, 10, 10)
B = square(5, 5, 15, 15)
OUTER = square(0, 0, 30, 30)
MIDDLE = square(5, 5, 25, 25)
INNER = square(10, 10, 20, 20)
BOWTIE = [(0, 0), (10, 10), (10, 0), (0, 10)]


def reverse(ring):
    return list(reversed(ring))


# ---------------------------------------------------------------- one simple shape


def test_square_has_its_area_bounds_and_outline():
    region = region_of([square(20, 15, 30, 40)])

    assert not region.is_empty
    assert region.area_mm2 == pytest.approx(250.0, abs=1e-9)
    assert region.bounds == (20.0, 15.0, 30.0, 40.0)
    assert canonical_rings(region.contours()) == [[(20, 15), (20, 40), (30, 40), (30, 15)]]


def test_direction_of_a_single_ring_does_not_matter():
    for fill_rule in ("nonzero", "evenodd"):
        assert region_of([reverse(A)], fill_rule).area_mm2 == pytest.approx(100.0, abs=1e-9)


# ------------------------------------------------------- self-intersecting rings


@pytest.mark.parametrize("fill_rule", ["nonzero", "evenodd"])
def test_bowtie_fills_both_triangles_under_either_rule(fill_rule):
    # The ring crosses itself at (5, 5). The left triangle (0,0) (5,5) (0,10) is wound one
    # way and the right triangle (10,10) (10,0) (5,5) the other: winding +1 and -1.
    # Each is 10 wide at its base and 5 deep: 25 mm2.
    region = region_of([BOWTIE], fill_rule)

    assert region.area_mm2 == pytest.approx(50.0, abs=1e-9)
    assert region.contains((2.0, 5.0))
    assert region.contains((8.0, 5.0))
    assert not region.contains((5.0, 2.0))
    assert not region.contains((5.0, 8.0))
    assert len(region.contours()) == 2


def pentagram(cx, cy, radius):
    """A five-pointed star drawn in one stroke: every second corner of a pentagon."""
    return [
        (
            cx + radius * math.cos(math.radians(90 + 144 * i)),
            cy + radius * math.sin(math.radians(90 + 144 * i)),
        )
        for i in range(5)
    ]


# For a pentagram whose points lie on a circle of radius R, the strokes cross on a small
# pentagon of circumradius r = R * cos(72) / cos(36). The outline of the whole star is
# ten triangles with sides R and r and 36 degrees between them; the small pentagon is
# five triangles with sides r and r and 72 degrees between them.
STAR_R = 10.0
STAR_SMALL_R = STAR_R * math.cos(math.radians(72)) / math.cos(math.radians(36))
STAR_OUTLINE_AREA = 5.0 * STAR_R * STAR_SMALL_R * math.sin(math.radians(36))
STAR_CENTRE_AREA = 2.5 * STAR_SMALL_R * STAR_SMALL_R * math.sin(math.radians(72))


def test_hand_values_for_the_pentagram():
    outline, centre = STAR_OUTLINE_AREA, STAR_CENTRE_AREA

    assert outline == pytest.approx(112.25699, abs=1e-5)
    assert centre == pytest.approx(34.68932, abs=1e-5)


def test_pentagram_under_nonzero_is_the_whole_star():
    # The centre pentagon is wound twice, which is not zero, so it is filled.
    region = region_of([pentagram(40.0, 30.0, STAR_R)], "nonzero")

    assert region.area_mm2 == pytest.approx(STAR_OUTLINE_AREA, abs=1e-9)
    assert region.contains((40.0, 30.0))
    assert len(region.contours()) == 1


def test_pentagram_under_evenodd_has_a_hollow_centre():
    # The centre pentagon is wound twice, which is even, so it is left out.
    region = region_of([pentagram(40.0, 30.0, STAR_R)], "evenodd")

    assert region.area_mm2 == pytest.approx(STAR_OUTLINE_AREA - STAR_CENTRE_AREA, abs=1e-9)
    assert not region.contains((40.0, 30.0))
    assert region.contains((40.0, 30.0 + 0.8 * STAR_R))  # inside the point drawn first


def test_ring_that_goes_round_twice_with_shared_edges():
    # One ring: round a 20 mm square, then round the 10 mm square in its corner, running
    # along the big square's edges on the way. The small square is wound twice.
    ring = [*square(0, 0, 20, 20), *square(0, 0, 10, 10)]

    assert region_of([ring], "nonzero").area_mm2 == pytest.approx(400.0, abs=1e-9)
    assert region_of([ring], "evenodd").area_mm2 == pytest.approx(300.0, abs=1e-9)
    assert not region_of([ring], "evenodd").contains((5.0, 5.0))


def test_spike_that_goes_out_and_back_adds_nothing():
    ring = [(0, 0), (10, 0), (10, 10), (15, 15), (10, 10), (0, 10)]

    for fill_rule in ("nonzero", "evenodd"):
        region = region_of([ring], fill_rule)
        assert region.area_mm2 == pytest.approx(100.0, abs=1e-9)
        assert region.bounds == (0.0, 0.0, 10.0, 10.0)


# --------------------------------------------------------- several rings, one path


def test_overlapping_rings_wound_the_same_way():
    # Each square is 100 mm2 and they share 25 mm2. Nonzero: the shared part is wound
    # twice and is filled, 100 + 100 - 25. Evenodd: it is left out, 175 - 25.
    assert region_of([A, B], "nonzero").area_mm2 == pytest.approx(175.0, abs=1e-9)
    assert region_of([A, B], "evenodd").area_mm2 == pytest.approx(150.0, abs=1e-9)
    assert region_of([A, B], "nonzero").contains((7.5, 7.5))
    assert not region_of([A, B], "evenodd").contains((7.5, 7.5))


def test_overlapping_rings_wound_opposite_ways():
    # The shared part is wound +1 - 1 = 0 times: left out under both rules.
    rings = [A, reverse(B)]

    assert region_of(rings, "nonzero").area_mm2 == pytest.approx(150.0, abs=1e-9)
    assert region_of(rings, "evenodd").area_mm2 == pytest.approx(150.0, abs=1e-9)
    assert not region_of(rings, "nonzero").contains((7.5, 7.5))


@pytest.mark.parametrize("rings", [[A, A], [[*A, *A]]], ids=["two rings", "one ring twice round"])
def test_ring_traced_twice(rings):
    # Wound twice everywhere inside: filled under nonzero, nothing at all under evenodd.
    assert region_of(rings, "nonzero").area_mm2 == pytest.approx(100.0, abs=1e-9)

    hollow = region_of(rings, "evenodd")
    assert hollow.is_empty
    assert hollow.area_mm2 == 0.0
    assert hollow.contours() == ()


def test_ring_traced_twice_and_once_back():
    # Wound 2 - 1 = 1 time: filled under both rules.
    rings = [A, A, reverse(A)]

    assert region_of(rings, "nonzero").area_mm2 == pytest.approx(100.0, abs=1e-9)
    assert region_of(rings, "evenodd").area_mm2 == pytest.approx(100.0, abs=1e-9)


def test_nested_rings_wound_the_same_way():
    # Nonzero ignores the inner ring (wound twice inside it). Evenodd makes it a hole.
    assert region_of([OUTER, INNER], "nonzero").area_mm2 == pytest.approx(900.0, abs=1e-9)

    ring_shape = region_of([OUTER, INNER], "evenodd")
    assert ring_shape.area_mm2 == pytest.approx(800.0, abs=1e-9)
    assert not ring_shape.contains((15.0, 15.0))
    assert ring_shape.contains((5.0, 5.0))


def test_nested_rings_wound_opposite_ways_make_a_hole_under_either_rule():
    for fill_rule in ("nonzero", "evenodd"):
        region = region_of([OUTER, reverse(INNER)], fill_rule)
        assert region.area_mm2 == pytest.approx(800.0, abs=1e-9)
        assert not region.contains((15.0, 15.0))


@pytest.mark.parametrize("fill_rule", ["nonzero", "evenodd"])
def test_corner_of_one_ring_level_with_the_middle_of_another_does_not_disturb_it(fill_rule):
    # The diamond's left and right corners are at y = 5, level with the middle of the
    # square, where a winding count for the square is likely to be taken. Passing through
    # a corner must count as one crossing or none, never two. The diamond is 10 x 10 / 2.
    diamond = [(20, 5), (25, 0), (30, 5), (25, 10)]

    for rings in ([A, diamond], [A, reverse(diamond)], [diamond, A]):
        region = region_of(rings, fill_rule)
        assert region.area_mm2 == pytest.approx(150.0, abs=1e-9)
        assert region.contains((5.0, 5.0))
        assert region.contains((25.0, 5.0))


def test_three_nested_rings():
    # Areas 900, 400 and 100. Evenodd alternates: 900 - 400 + 100.
    rings = [OUTER, MIDDLE, INNER]

    assert region_of(rings, "nonzero").area_mm2 == pytest.approx(900.0, abs=1e-9)

    target = region_of(rings, "evenodd")
    assert target.area_mm2 == pytest.approx(600.0, abs=1e-9)
    assert target.contains((15.0, 15.0))
    assert not target.contains((7.0, 7.0))
    assert target.contains((2.0, 2.0))


# ------------------------------------------------------------------- several paths


@pytest.mark.parametrize("first_rule", ["nonzero", "evenodd"])
@pytest.mark.parametrize("second_rule", ["nonzero", "evenodd"])
@pytest.mark.parametrize("second_ring", [B, reverse(B)], ids=["same way", "opposite way"])
def test_paths_always_merge_and_never_cancel(first_rule, second_rule, second_ring):
    region = Region.from_artwork(artwork(path([A], first_rule), path([second_ring], second_rule)))

    assert region.area_mm2 == pytest.approx(175.0, abs=1e-9)
    assert region.contains((7.5, 7.5))
    assert len(region.contours()) == 1


def test_second_path_can_fill_part_of_a_hole_left_by_the_first():
    donut = path([OUTER, INNER], "evenodd")
    patch = path([square(12, 12, 18, 18)])

    region = Region.from_artwork(artwork(donut, patch))

    assert region.area_mm2 == pytest.approx(800.0 + 36.0, abs=1e-9)
    assert region.contains((15.0, 15.0))
    assert not region.contains((11.0, 11.0))


def test_same_path_twice_engraves_once():
    region = Region.from_artwork(artwork(path([A], "evenodd"), path([A], "evenodd")))

    assert region.area_mm2 == pytest.approx(100.0, abs=1e-9)


# ------------------------------------------------- against an independent winding


def filled(point, rings, fill_rule):
    winding = sum(winding_by_angles(point, ring) for ring in rings)
    return winding != 0 if fill_rule == "nonzero" else winding % 2 == 1


corner = st.tuples(st.integers(0, 20), st.integers(0, 20))
random_ring = st.lists(corner, min_size=3, max_size=8)
random_path = st.tuples(
    st.lists(random_ring, min_size=1, max_size=3), st.sampled_from(["nonzero", "evenodd"])
)

SAMPLES = [(i + 0.31, j + 0.57) for i in range(-1, 21) for j in range(-1, 21)]


@settings(max_examples=120, deadline=None)
@given(paths=st.lists(random_path, min_size=1, max_size=2))
def test_random_tangled_rings_fill_exactly_where_the_winding_number_says(paths):
    region = Region.from_artwork(artwork(*(path(rings, rule) for rings, rule in paths)))

    shape = region.to_shapely()
    assert shape.geom_type in ("Polygon", "MultiPolygon")
    assert shapely.is_valid(shape)
    for sample in SAMPLES:
        # Leave out samples within a thousandth of a millimetre of an edge. That skips
        # the edges themselves and every sliver the region is allowed to remove: a piece
        # under 1e-6 mm2 has no point farther than 0.0006 mm from its own edge.
        if any(distance_to_ring(sample, ring) < 1e-3 for rings, _ in paths for ring in rings):
            continue
        expected = any(filled(sample, rings, rule) for rings, rule in paths)
        assert region.contains(sample) == expected, sample


# ------------------------------------------------------------- nothing to engrave


@pytest.mark.parametrize(
    "rings",
    [
        [],
        [[]],
        [[(1, 1)]],
        [[(1, 1), (5, 5)]],
        [[(1, 1), (1, 1), (1, 1)]],
        [[(0, 0), (5, 5), (10, 10)]],
        [[(0, 0), (10, 0), (0, 0), (10, 0)]],
    ],
    ids=["no rings", "empty ring", "one point", "two points", "same point", "in a line", "back"],
)
def test_rings_that_enclose_nothing_give_an_empty_region(rings):
    region = region_of(rings)

    assert region.is_empty
    assert region.area_mm2 == 0.0
    assert region.contours() == ()
    assert region.hull() == ()
    assert not region.contains((1.0, 1.0))


def test_artwork_without_paths_gives_an_empty_region():
    assert Region.from_artwork(artwork()).is_empty


def test_empty_region_has_no_bounds_to_hand_out():
    # shapely would answer (nan, nan, nan, nan). A NaN must never travel toward the laser.
    with pytest.raises(ValueError, match="empty"):
        _ = region_of([]).bounds


def test_ring_that_encloses_nothing_does_not_disturb_its_neighbour():
    region = region_of([A, [(-5, 5), (15, 5), (5, 5)]], "evenodd")

    assert region.area_mm2 == pytest.approx(100.0, abs=1e-9)
    assert len(region.contours()) == 1


# --------------------------------------------------------------------------- slivers


def test_speck_smaller_than_a_millionth_of_a_square_millimetre_is_removed():
    # 0.001 x 0.0008 / 2 = 4e-7 mm2
    speck = [(50, 50), (50.001, 50), (50, 50.0008)]

    assert region_of([speck]).is_empty

    with_square = Region.from_artwork(artwork(path([A]), path([speck])))
    assert with_square.area_mm2 == pytest.approx(100.0, abs=1e-12)
    assert len(with_square.contours()) == 1
    assert with_square.bounds == (0.0, 0.0, 10.0, 10.0)


def test_shape_just_over_the_sliver_limit_is_kept():
    # 0.002 x 0.002 / 2 = 2e-6 mm2
    small = [(50, 50), (50.002, 50), (50, 50.002)]

    region = region_of([small])

    assert not region.is_empty
    assert region.area_mm2 == pytest.approx(2e-6, rel=1e-6)


def test_pinhole_smaller_than_the_sliver_limit_is_closed():
    pinhole = [(5, 5), (5.001, 5), (5, 5.0008)]

    region = region_of([A, pinhole], "evenodd")

    assert region.area_mm2 == pytest.approx(100.0, abs=1e-12)
    assert len(region.contours()) == 1


def test_hole_just_over_the_sliver_limit_is_kept():
    hole = [(5, 5), (5.002, 5), (5, 5.002)]

    region = region_of([A, hole], "evenodd")

    assert region.area_mm2 == pytest.approx(100.0 - 2e-6, abs=1e-9)
    assert len(region.contours()) == 2


# ------------------------------------------------------------------- from_polygons


def test_polygon_with_a_hole():
    region = Region.from_polygons([[OUTER, INNER]])

    assert region.area_mm2 == pytest.approx(800.0, abs=1e-9)
    assert not region.contains((15.0, 15.0))
    assert canonical_rings(region.contours()) == canonical_rings([OUTER, INNER])


def test_hole_direction_does_not_matter_in_from_polygons():
    assert Region.from_polygons([[OUTER, reverse(INNER)]]).area_mm2 == pytest.approx(800.0)
    assert Region.from_polygons([[reverse(OUTER), INNER]]).area_mm2 == pytest.approx(800.0)


def test_polygons_merge():
    region = Region.from_polygons([[A], [B]])

    assert region.area_mm2 == pytest.approx(175.0, abs=1e-9)
    assert len(region.contours()) == 1


def test_separate_polygons_stay_separate():
    region = Region.from_polygons([[A], [square(20, 0, 25, 5)]])

    assert region.area_mm2 == pytest.approx(125.0, abs=1e-9)
    assert region.bounds == (0.0, 0.0, 25.0, 10.0)
    assert canonical_rings(region.contours()) == canonical_rings([A, square(20, 0, 25, 5)])


def test_hole_only_ever_removes_area_from_its_own_polygon():
    # A hole that sticks out past the exterior removes the 25 mm2 it shares with it, and
    # a hole that lies outside removes nothing. Neither adds an island.
    sticking_out = Region.from_polygons([[A, B]])
    outside = Region.from_polygons([[A, square(20, 20, 30, 30)]])

    assert sticking_out.area_mm2 == pytest.approx(75.0, abs=1e-9)
    assert not sticking_out.contains((12.0, 12.0))
    assert outside.area_mm2 == pytest.approx(100.0, abs=1e-9)
    assert not outside.contains((25.0, 25.0))


def test_hole_of_one_polygon_does_not_cut_into_another():
    region = Region.from_polygons([[OUTER, INNER], [square(12, 12, 18, 18)]])

    assert region.area_mm2 == pytest.approx(836.0, abs=1e-9)


def test_self_crossing_exterior_still_gives_a_valid_region():
    region = Region.from_polygons([[BOWTIE]])

    assert region.area_mm2 == pytest.approx(50.0, abs=1e-9)
    assert shapely.is_valid(region.to_shapely())


@pytest.mark.parametrize("polygons", [[], [[]], [[[]]], [[[(0, 0), (1, 1)]]]])
def test_from_polygons_with_nothing_in_it_is_empty(polygons):
    assert Region.from_polygons(polygons).is_empty


# ----------------------------------------------------------- contours, hull, contains


def test_contours_are_closed_rings_without_a_repeated_first_point():
    region = region_of([OUTER, INNER], "evenodd")

    contours = region.contours()

    assert isinstance(contours, tuple)
    assert all(isinstance(ring, tuple) for ring in contours)
    assert all(ring[0] != ring[-1] for ring in contours)
    assert all(type(value) is float for ring in contours for pair in ring for value in pair)
    assert canonical_rings(contours) == canonical_rings([OUTER, INNER])


def test_same_area_described_in_different_ways_gives_identical_contours():
    # Same donut and same separate square each time: rings started at other corners,
    # wound the other way, listed in another order, or given as polygons.
    island = square(40, 0, 45, 5)
    turned = [*OUTER[2:], *OUTER[:2]]

    reference = Region.from_artwork(artwork(path([OUTER, INNER], "evenodd"), path([island])))
    variants = [
        Region.from_artwork(artwork(path([island]), path([reverse(INNER), turned], "nonzero"))),
        Region.from_artwork(artwork(path([reverse(island)]), path([INNER, turned], "evenodd"))),
        Region.from_polygons([[island], [turned, INNER]]),
        Region.from_polygons([[reverse(OUTER), reverse(INNER)], [island]]),
    ]

    assert len(reference.contours()) == 3
    for variant in variants:
        assert variant.contours() == reference.contours()
        assert variant.hull() == reference.hull()


def test_hull_of_an_l_shape_cuts_the_corner():
    # A 10 mm square with the 5 mm square at (5..10, 5..10) taken out. The hull adds back
    # the triangle (10,5) (5,10) (10,10): half of that 5 mm square.
    l_shape = [(0, 0), (10, 0), (10, 5), (5, 5), (5, 10), (0, 10)]

    region = region_of([l_shape])
    hull = region.hull()

    assert region.area_mm2 == pytest.approx(75.0, abs=1e-9)
    assert canonical(hull) == canonical([(0, 0), (10, 0), (10, 5), (5, 10), (0, 10)])
    assert hull[0] != hull[-1]


def test_hull_spans_separate_shapes():
    region = Region.from_polygons([[A], [square(20, 0, 30, 10)]])

    assert canonical(region.hull()) == canonical([(0, 0), (30, 0), (30, 10), (0, 10)])


def test_contains_counts_the_edge_as_inside_and_a_hole_as_outside():
    region = region_of([OUTER, INNER], "evenodd")

    assert region.contains((5.0, 5.0))
    assert region.contains((0.0, 15.0))  # on the outer edge
    assert region.contains((10.0, 15.0))  # on the hole's edge
    assert region.contains((30.0, 30.0))  # on a corner
    assert not region.contains((15.0, 15.0))  # in the hole
    assert not region.contains((30.001, 15.0))
    assert not region.contains((-0.001, 15.0))


@pytest.mark.parametrize(
    "bad", [(math.nan, 5.0), (5.0, math.nan), (math.inf, 5.0), (5.0, -math.inf)]
)
def test_contains_is_false_for_a_point_that_is_not_finite(bad):
    assert not region_of([A]).contains(bad)


def test_to_shapely_is_a_valid_polygon_or_multipolygon_even_when_empty():
    for region in (region_of([A]), region_of([BOWTIE]), region_of([]), Region.from_polygons([])):
        shape = region.to_shapely()
        assert shape.geom_type in ("Polygon", "MultiPolygon")
        assert shapely.is_valid(shape)
        assert shape.area == region.area_mm2


# ---------------------------------------------------------------------- robustness


def test_circle_of_many_points():
    count = 20_000
    circle = [
        (40 + 20 * math.cos(2 * math.pi * i / count), 30 + 20 * math.sin(2 * math.pi * i / count))
        for i in range(count)
    ]

    region = region_of([circle], "evenodd")

    # A regular polygon of n sides on a circle of radius R has area n/2 * R^2 * sin(2 pi/n).
    assert region.area_mm2 == pytest.approx(
        count / 2 * 400.0 * math.sin(2 * math.pi / count), abs=1e-6
    )
    assert len(region.contours()) == 1
    assert len(region.contours()[0]) == count


def test_region_cannot_be_changed_after_it_is_built():
    region = region_of([A])

    with pytest.raises(AttributeError):
        region.area_mm2 = 5.0
    with pytest.raises(AttributeError):
        region.something_new = 1
    for name in type(region).__slots__:
        with pytest.raises(AttributeError):
            setattr(region, name, None)
        with pytest.raises(AttributeError):
            delattr(region, name)
    assert region.area_mm2 == pytest.approx(100.0, abs=1e-9)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_coordinate_that_is_not_finite_is_refused(bad):
    with pytest.raises(ValueError, match="finite"):
        region_of([[(0, 0), (10, bad), (10, 10)]])

    with pytest.raises(ValueError, match="finite"):
        Region.from_polygons([[A, [(1, 1), (bad, 2), (3, 3)]]])


def test_unknown_fill_rule_is_refused():
    with pytest.raises(ValueError, match="fill rule"):
        region_of([A], "winding")


def test_geos_failure_rejects_the_artwork_instead_of_crashing(monkeypatch):
    def fail(*args, **kwargs):
        raise shapely.errors.GEOSException("TopologyException: made up for this test")

    monkeypatch.setattr(shapely, "unary_union", fail)

    with pytest.raises(ArtworkError, match="filled area"):
        region_of([A])


def test_a_face_geos_loses_is_refused_not_left_out(monkeypatch):
    # The planar arrangement of two overlapping squares has three faces. If GEOS hands
    # back all but the largest, the winding numbers no longer account for the rings'
    # area, and the artwork must be refused rather than engraved smaller.
    real = shapely.polygonize

    def lose_the_largest(*args, **kwargs):
        faces = shapely.get_parts(real(*args, **kwargs))
        return shapely.GeometryCollection(list(faces[shapely.area(faces) < 70.0]))

    monkeypatch.setattr(shapely, "polygonize", lose_the_largest)

    with pytest.raises(ArtworkError, match="filled area"):
        region_of([A, B])


def test_too_many_corners_are_refused():
    many = [(40 + 10 * math.cos(i / 1e4), 30 + 10 * math.sin(i / 1e4)) for i in range(60_000)]
    region_of([many[:50_000]])  # within the limit

    with pytest.raises(ArtworkError, match="corners"):
        region_of([many, many[:40_001]])


def tangle(strokes):
    """One ring that zigzags ``strokes`` times across and ``strokes`` times down, so every
    stroke one way crosses every stroke the other way."""
    ring = []
    for i in range(strokes):
        y = 10 + 40 * i / strokes
        ring += [(10.0, y), (70.0, y + 0.01)] if i % 2 == 0 else [(70.0, y), (10.0, y + 0.01)]
    for i in range(strokes):
        x = 10 + 60 * i / strokes
        ring += [(x, 10.0), (x + 0.01, 50.0)] if i % 2 == 0 else [(x, 50.0), (x + 0.01, 10.0)]
    return ring


def test_outlines_that_cross_too_often_are_refused_before_any_cutting(monkeypatch):
    # 250 strokes each way cross 62,500 times, over the limit of 50,000.
    def no_cutting(*args, **kwargs):
        raise AssertionError("the outlines were cut although they cross too often")

    monkeypatch.setattr(shapely, "unary_union", no_cutting)
    started = time.perf_counter()

    with pytest.raises(ArtworkError, match="too often"):
        region_of([tangle(250)])
    assert time.perf_counter() - started < 5.0


@pytest.mark.parametrize("fill_rule", ["nonzero", "evenodd"])
def test_a_tangle_inside_the_limits_is_filled_exactly(fill_rule):
    # 60 strokes each way: 3,600 crossings, well inside the limits.
    ring = tangle(60)
    region = region_of([ring], fill_rule)

    checked = 0
    for i in range(37):
        for j in range(23):
            point = (10.13 + i * 1.637, 10.27 + j * 1.759)
            if distance_to_ring(point, ring) < 1e-3:
                continue
            assert region.contains(point) == filled(point, [ring], fill_rule), point
            checked += 1
    assert checked > 700


# Found by fuzzing: corners 1e-308 and 1e-38 beside the edges through 0. Cutting in
# floating point lost faces here (they covered 0.93 of the ring's 4.5 mm2); the region
# must still be exact, which it is after snap rounding to a 1e-9 mm grid.
NEARLY_DEGENERATE = [
    (1.1, 1.5),
    (2.220446049250313e-16, 2.00001),
    (0.5, 1.5),
    (9.0, 0.0),
    (1.5, 1.5),
    (1.1754943508222875e-38, 0.0),
    (2.2250738585072014e-308, 9.482341796047404),
    (1.1, 1.1),
    (0.5, 1.5),
]


@pytest.mark.parametrize("fill_rule", ["nonzero", "evenodd"])
def test_corners_a_rounding_error_from_an_edge_still_fill_exactly(fill_rule):
    region = region_of([NEARLY_DEGENERATE], fill_rule)

    checked = 0
    for x in range(1, 100):
        for y in range(1, 100):
            point = (x * 0.0937, y * 0.0961)
            if distance_to_ring(point, NEARLY_DEGENERATE) < 1e-3:
                continue
            assert region.contains(point) == filled(point, [NEARLY_DEGENERATE], fill_rule), point
            checked += 1
    assert checked > 9000


def test_invalid_geometry_from_geos_is_never_handed_out(monkeypatch):
    # A self-crossing polygon that is not a valid area, with an area well above a sliver.
    broken = shapely.Polygon([(0, 0), (10, 10), (10, 0), (0, 4)])
    assert not shapely.is_valid(broken)

    monkeypatch.setattr(shapely, "unary_union", lambda *args, **kwargs: broken)

    with pytest.raises(ArtworkError, match="filled area"):
        region_of([A])


# -------------------------------------------------------------------------- package


def test_package_exports_region():
    assert geometry.Region is Region
