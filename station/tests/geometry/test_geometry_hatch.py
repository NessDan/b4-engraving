"""Tests for laserstation.geometry.hatch: the parallel lines the laser fills a region with.

Conventions being tested (FACE coordinates, y down):

- Line k lies at perpendicular offset (k + 0.5) * spacing from the FACE origin. At angle 0
  that is the line y = (k + 0.5) * spacing; at angle 90 it is x = (k + 0.5) * spacing.
- The direction of travel is the x axis turned counter-clockwise on screen by the angle:
  left to right at angle 0, bottom to top (toward smaller y) at angle 90.
- Odd-numbered lines run the other way when hatching in both directions.
"""

from __future__ import annotations

import itertools
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest
import shapely
from hypothesis import example, given, settings
from hypothesis import strategies as st

import laserstation.geometry as geometry
from laserstation.geometry.hatch import hatch
from laserstation.geometry.region import Region
from laserstation.model import Artwork, FilledPath

# ------------------------------------------------------------------------- helpers


def square(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def rect(x0, y0, x1, y1):
    return Region.from_polygons([[square(x0, y0, x1, y1)]])


def numbers(segments):
    return [value for segment in segments for point in segment for value in point]


def assert_segments(actual, expected):
    """Same segments in the same order and direction, to within a nanometre."""
    assert len(actual) == len(expected)
    assert numbers(actual) == pytest.approx(numbers(expected), abs=1e-9)


def total_length(segments):
    return sum(math.dist(start, end) for start, end in segments)


ROOT2 = math.sqrt(2.0)
ROOT3 = math.sqrt(3.0)


# ----------------------------------------------------------- line phase, angle zero


def test_horizontal_lines_lie_half_a_spacing_off_the_face_origin():
    # A rectangle from y = 1 to y = 3 at 1 mm spacing holds the lines y = 1.5 (line 1) and
    # y = 2.5 (line 2), each cut to the rectangle's width.
    segments = hatch(rect(1, 1, 4, 3), 1.0, bidirectional=False)

    assert segments == (((1.0, 1.5), (4.0, 1.5)), ((1.0, 2.5), (4.0, 2.5)))


def test_odd_numbered_lines_run_the_other_way_when_bidirectional():
    segments = hatch(rect(1, 1, 4, 3), 1.0)

    assert segments == (((4.0, 1.5), (1.0, 1.5)), ((1.0, 2.5), (4.0, 2.5)))


def test_lines_do_not_shift_when_the_shape_moves():
    # The same lines y = 1.5 and y = 2.5 serve a rectangle starting at y = 1.2, and a
    # rectangle starting at y = 1.6 gets y = 2.5 and y = 3.5: never lines measured from
    # the shape's own edge.
    assert hatch(rect(1, 1.2, 4, 3.2), 1.0, bidirectional=False) == (
        ((1.0, 1.5), (4.0, 1.5)),
        ((1.0, 2.5), (4.0, 2.5)),
    )
    assert hatch(rect(1, 1.6, 4, 3.6), 1.0, bidirectional=False) == (
        ((1.0, 2.5), (4.0, 2.5)),
        ((1.0, 3.5), (4.0, 3.5)),
    )


def test_direction_belongs_to_the_line_not_to_its_place_in_the_shape():
    # Line 2 (y = 2.5) is the second line of one rectangle and the first of the other.
    # It runs left to right in both, because 2 is even.
    assert hatch(rect(1, 1, 4, 3), 1.0)[1] == ((1.0, 2.5), (4.0, 2.5))
    assert hatch(rect(1, 1.6, 4, 3.6), 1.0) == (
        ((1.0, 2.5), (4.0, 2.5)),
        ((4.0, 3.5), (1.0, 3.5)),
    )


def test_spacing_sets_the_distance_between_lines():
    segments = hatch(rect(0, 0, 2, 1), 0.5, bidirectional=False)

    assert segments == (
        ((0.0, 0.25), (2.0, 0.25)),
        ((0.0, 0.75), (2.0, 0.75)),
    )


def test_lines_above_the_face_origin_have_negative_numbers():
    # y = -1.5 is line -2 (even) and y = -0.5 is line -1 (odd).
    segments = hatch(rect(-3, -2, -1, 0), 1.0)

    assert segments == (((-3.0, -1.5), (-1.0, -1.5)), ((-1.0, -0.5), (-3.0, -0.5)))


def test_result_is_a_tuple_of_pairs_of_float_points():
    segments = hatch(rect(1, 1, 4, 3), 1)

    assert isinstance(segments, tuple)
    assert all(isinstance(segment, tuple) and len(segment) == 2 for segment in segments)
    assert all(type(value) is float for value in numbers(segments))


# ----------------------------------------------------------------------- angles


def test_ninety_degrees_gives_lines_parallel_to_the_y_axis():
    # Lines x = 1.5, 2.5, 3.5 (lines 1, 2, 3). Travel is toward smaller y.
    segments = hatch(rect(1, 1, 4, 3), 1.0, 90.0, bidirectional=False)

    assert segments == (
        ((1.5, 3.0), (1.5, 1.0)),
        ((2.5, 3.0), (2.5, 1.0)),
        ((3.5, 3.0), (3.5, 1.0)),
    )


def test_ninety_degrees_bidirectional():
    segments = hatch(rect(1, 1, 4, 3), 1.0, 90.0)

    assert segments == (
        ((1.5, 1.0), (1.5, 3.0)),
        ((2.5, 3.0), (2.5, 1.0)),
        ((3.5, 1.0), (3.5, 3.0)),
    )


def test_forty_five_degrees():
    # The offset of (x, y) from the origin across the lines is (x + y) / sqrt(2). With a
    # spacing of sqrt(2), line k is x + y = 2k + 1: the diagonals x + y = 1, 3, 5, 7 of a
    # 4 mm square. Travel is toward larger x and smaller y.
    region = rect(0, 0, 4, 4)

    one_way = hatch(region, ROOT2, 45.0, bidirectional=False)
    both_ways = hatch(region, ROOT2, 45.0)

    assert_segments(
        one_way,
        [((0, 1), (1, 0)), ((0, 3), (3, 0)), ((1, 4), (4, 1)), ((3, 4), (4, 3))],
    )
    assert_segments(
        both_ways,
        [((0, 1), (1, 0)), ((3, 0), (0, 3)), ((1, 4), (4, 1)), ((4, 3), (3, 4))],
    )


def test_thirty_degrees():
    # The offset across the lines is x/2 + y*sqrt(3)/2. At 1 mm spacing line k is
    # x + sqrt(3)*y = 2k + 1. In a 2 mm square:
    #   line 0, x + sqrt(3)*y = 1: from (0, 1/sqrt(3)) to (1, 0)
    #   line 1, x + sqrt(3)*y = 3: from (0, sqrt(3)) to (2, 1/sqrt(3))
    #   line 2, x + sqrt(3)*y = 5: from (5 - 2*sqrt(3), 2) to (2, sqrt(3))
    region = rect(0, 0, 2, 2)

    one_way = hatch(region, 1.0, 30.0, bidirectional=False)
    both_ways = hatch(region, 1.0, 30.0)

    line0 = ((0, 1 / ROOT3), (1, 0))
    line1 = ((0, ROOT3), (2, 1 / ROOT3))
    line2 = ((5 - 2 * ROOT3, 2), (2, ROOT3))
    assert_segments(one_way, [line0, line1, line2])
    assert_segments(both_ways, [line0, (line1[1], line1[0]), line2])


def test_one_hundred_and_eighty_degrees_turns_numbering_and_travel_round():
    # Travel is toward smaller x, and offsets are measured toward smaller y, so y = 2.5 is
    # line -3 and y = 1.5 is line -2. Line -3 is odd and runs the other way.
    assert hatch(rect(1, 1, 4, 3), 1.0, 180.0, bidirectional=False) == (
        ((4.0, 2.5), (1.0, 2.5)),
        ((4.0, 1.5), (1.0, 1.5)),
    )
    assert hatch(rect(1, 1, 4, 3), 1.0, 180.0) == (
        ((1.0, 2.5), (4.0, 2.5)),
        ((4.0, 1.5), (1.0, 1.5)),
    )


def test_angles_a_whole_turn_apart_give_the_same_lines():
    region = rect(1, 1, 4, 3)

    assert hatch(region, 1.0, -90.0) == hatch(region, 1.0, 270.0)
    assert hatch(region, 1.0, 360.0) == hatch(region, 1.0, 0.0)
    assert hatch(region, 1.0, 450.0) == hatch(region, 1.0, 90.0)


# ----------------------------------------------------- holes and concave shapes


def test_hole_cuts_the_lines_that_cross_it():
    region = Region.from_polygons([[square(0, 0, 10, 10), square(4, 4, 6, 6)]])

    segments = hatch(region, 1.0)

    assert segments == (
        ((0.0, 0.5), (10.0, 0.5)),
        ((10.0, 1.5), (0.0, 1.5)),
        ((0.0, 2.5), (10.0, 2.5)),
        ((10.0, 3.5), (0.0, 3.5)),
        # line 4 crosses the hole: two pieces, in the direction of travel
        ((0.0, 4.5), (4.0, 4.5)),
        ((6.0, 4.5), (10.0, 4.5)),
        # line 5 crosses it too and runs the other way: far piece first, ends swapped
        ((10.0, 5.5), (6.0, 5.5)),
        ((4.0, 5.5), (0.0, 5.5)),
        ((0.0, 6.5), (10.0, 6.5)),
        ((10.0, 7.5), (0.0, 7.5)),
        ((0.0, 8.5), (10.0, 8.5)),
        ((10.0, 9.5), (0.0, 9.5)),
    )


COMB = [
    (0, 0),
    (7, 0),
    (7, 4),
    (6, 4),
    (6, 1),
    (4, 1),
    (4, 4),
    (3, 4),
    (3, 1),
    (1, 1),
    (1, 4),
    (0, 4),
]
"""A bar 7 x 1 with three teeth 1 wide and 3 long hanging from it: 16 mm2."""


def test_concave_shape_cuts_a_line_into_several_pieces():
    region = Region.from_polygons([[COMB]])

    segments = hatch(region, 1.0)

    assert region.area_mm2 == pytest.approx(16.0, abs=1e-9)
    assert segments == (
        ((0.0, 0.5), (7.0, 0.5)),
        ((7.0, 1.5), (6.0, 1.5)),
        ((4.0, 1.5), (3.0, 1.5)),
        ((1.0, 1.5), (0.0, 1.5)),
        ((0.0, 2.5), (1.0, 2.5)),
        ((3.0, 2.5), (4.0, 2.5)),
        ((6.0, 2.5), (7.0, 2.5)),
        ((7.0, 3.5), (6.0, 3.5)),
        ((4.0, 3.5), (3.0, 3.5)),
        ((1.0, 3.5), (0.0, 3.5)),
    )


def test_concave_shape_hatched_one_way_keeps_every_piece_left_to_right():
    region = Region.from_polygons([[COMB]])

    segments = hatch(region, 1.0, bidirectional=False)

    assert segments[1:4] == (
        ((0.0, 1.5), (1.0, 1.5)),
        ((3.0, 1.5), (4.0, 1.5)),
        ((6.0, 1.5), (7.0, 1.5)),
    )
    assert all(start[0] < end[0] for start, end in segments)


def test_concave_shape_hatched_along_its_teeth():
    # At 90 degrees the lines are x = 0.5 ... 6.5. Lines inside a tooth run its full 4 mm;
    # the lines between teeth only cross the 1 mm bar.
    region = Region.from_polygons([[COMB]])

    segments = hatch(region, 1.0, 90.0, bidirectional=False)

    assert segments == (
        ((0.5, 4.0), (0.5, 0.0)),
        ((1.5, 1.0), (1.5, 0.0)),
        ((2.5, 1.0), (2.5, 0.0)),
        ((3.5, 4.0), (3.5, 0.0)),
        ((4.5, 1.0), (4.5, 0.0)),
        ((5.5, 1.0), (5.5, 0.0)),
        ((6.5, 4.0), (6.5, 0.0)),
    )


def test_separate_shapes_on_one_line_come_in_the_order_of_travel():
    region = Region.from_polygons([[square(5, 0, 7, 1)], [square(0, 0, 2, 1)]])

    assert hatch(region, 1.0) == (((0.0, 0.5), (2.0, 0.5)), ((5.0, 0.5), (7.0, 0.5)))
    # At 180 degrees travel is toward smaller x, so the piece at larger x comes first.
    assert hatch(region, 1.0, 180.0, bidirectional=False) == (
        ((7.0, 0.5), (5.0, 0.5)),
        ((2.0, 0.5), (0.0, 0.5)),
    )


# ------------------------------------------------------ lines through corners


DIAMOND = [(0, 1.5), (1, 0.5), (2, 1.5), (1, 2.5)]


def test_line_through_two_corners_is_cut_once_and_lines_grazing_a_corner_leave_nothing():
    # y = 0.5 and y = 2.5 only touch the top and bottom corners. y = 1.5 runs through the
    # left and right corners.
    region = Region.from_polygons([[DIAMOND]])

    assert hatch(region, 1.0, bidirectional=False) == (((0.0, 1.5), (2.0, 1.5)),)
    assert hatch(region, 1.0) == (((2.0, 1.5), (0.0, 1.5)),)
    assert hatch(region, 1.0, min_length_mm=0.0) == (((2.0, 1.5), (0.0, 1.5)),)


def test_shapes_touching_at_a_corner_on_the_line_are_marked_in_one_stroke():
    second = [(x + 2, y) for x, y in DIAMOND]
    region = Region.from_polygons([[DIAMOND], [second]])

    assert len(region.contours()) == 2
    assert hatch(region, 1.0, bidirectional=False) == (((0.0, 1.5), (4.0, 1.5)),)


def test_an_edge_a_rounding_error_off_a_line_counts_as_on_it():
    # The bar's edges are the three-decimal values 9.015 and 9.045, which lie on lines
    # 300 and 301 at 0.03 mm in decimal. In doubles line 300 comes out a hair outside the
    # bar and line 301 exactly on its far edge, so without a tolerance the bar got no
    # line at all. Within the tolerance its near edge counts as lying on line 300, and it
    # gets that line only, as a bar whose edges lie exactly on the lines does.
    region = rect(10.0, 9.015, 12.0, 9.045)
    assert (300 + 0.5) * 0.03 < 9.015
    assert (301 + 0.5) * 0.03 == 9.045

    segments = hatch(region, 0.03)

    assert [round(start[1], 9) for start, _ in segments] == [9.015]


def test_a_piece_no_longer_than_the_tolerance_is_not_a_mark():
    # This ring makes a region with a spike a few 1e-16 mm wide up to (1.5, 2): every line
    # that crosses the spike would get a piece that short, even with no minimum length.
    ring = [(2.220446049250313e-16, 0.0), (1.5, 2.0), (0.0, 0.0), (1.0, 0.0), (0.0, 1.0)]
    region = Region.from_artwork(
        Artwork(80.0, 61.0, (FilledPath((tuple(ring),), "nonzero"),), sha256="")
    )

    segments = hatch(region, 0.05, min_length_mm=0.0)

    assert segments
    assert all(math.dist(start, end) > 1e-9 for start, end in segments)
    assert not [segment for segment in segments if segment[0][1] > 1.0]


def test_pieces_a_rounding_error_apart_are_one_stroke():
    # Two squares 5e-10 mm apart: as one stroke as if they touched.
    region = Region.from_polygons([[square(0, 0, 1, 1)], [square(1 + 5e-10, 0, 2, 1)]])
    assert len(region.contours()) == 2

    assert hatch(region, 1.0, bidirectional=False) == (((0.0, 0.5), (2.0, 0.5)),)


def test_line_along_an_edge_is_drawn_on_the_low_edge_only():
    # A rectangle from y = 0.5 to y = 2.5 has hatch lines exactly on both edges. It gets
    # the one on its low edge and the one in the middle: two lines for 2 mm at 1 mm
    # spacing, not three and not one.
    segments = hatch(rect(0, 0.5, 3, 2.5), 1.0, bidirectional=False)

    assert segments == (((0.0, 0.5), (3.0, 0.5)), ((0.0, 1.5), (3.0, 1.5)))


# ------------------------------------------------------------------ short pieces


TRIANGLE = [(0, 0), (2, 0), (1, 1)]
"""At 0.5 mm spacing: line 0 (y = 0.25) crosses it from x = 0.25 to 1.75, 1.5 mm long,
and line 1 (y = 0.75) from x = 0.75 to 1.25, 0.5 mm long."""


def test_pieces_shorter_than_the_minimum_are_dropped():
    region = Region.from_polygons([[TRIANGLE]])

    assert hatch(region, 0.5, min_length_mm=0.6) == (((0.25, 0.25), (1.75, 0.25)),)


def test_piece_exactly_as_long_as_the_minimum_is_kept():
    region = Region.from_polygons([[TRIANGLE]])

    assert hatch(region, 0.5, min_length_mm=0.5) == (
        ((0.25, 0.25), (1.75, 0.25)),
        ((1.25, 0.75), (0.75, 0.75)),
    )


def test_default_minimum_length_is_a_hundredth_of_a_millimetre():
    thin = rect(0, 0.25, 0.005, 0.75)

    assert hatch(thin, 1.0) == ()
    assert hatch(thin, 1.0, min_length_mm=0.001) == (((0.0, 0.5), (0.005, 0.5)),)


# ---------------------------------------------------------------------- coverage


spacing_values = st.floats(min_value=0.02, max_value=1.0, allow_nan=False, allow_infinity=False)
angle_values = st.one_of(
    st.sampled_from([0.0, 30.0, 45.0, 90.0, 135.0, 180.0, 270.0]),
    st.floats(min_value=-360.0, max_value=360.0, allow_nan=False, allow_infinity=False),
)
position = st.floats(min_value=-40.0, max_value=40.0, allow_nan=False, allow_infinity=False)


def check_lines(region, segments, spacing, angle):
    """Every piece lies on one of the fixed lines, inside the region, in line order."""
    cos_a, sin_a = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    shape = region.to_shapely()
    line_numbers = []
    for start, end in segments:
        offsets = [x * sin_a + y * cos_a for x, y in (start, end)]
        number = offsets[0] / spacing - 0.5
        assert number == pytest.approx(round(number), abs=1e-6)
        assert offsets[1] == pytest.approx(offsets[0], abs=1e-9)
        line_numbers.append(round(number))
        middle = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
        assert region.contains(middle)
        assert shape.distance(shapely.Point(start)) < 1e-9
        assert shape.distance(shapely.Point(end)) < 1e-9
    assert line_numbers == sorted(line_numbers)


@settings(max_examples=120, deadline=None)
@given(
    spacing=spacing_values,
    angle=angle_values,
    x=position,
    y=position,
    width_in_lines=st.floats(min_value=60.0, max_value=300.0),
    height_in_lines=st.floats(min_value=60.0, max_value=300.0),
)
def test_lines_cover_a_rectangle_to_within_two_percent(
    spacing, angle, x, y, width_in_lines, height_in_lines
):
    region = rect(x, y, x + width_in_lines * spacing, y + height_in_lines * spacing)

    segments = hatch(region, spacing, angle)

    check_lines(region, segments, spacing, angle)
    assert total_length(segments) * spacing == pytest.approx(region.area_mm2, rel=0.02)


@settings(max_examples=120, deadline=None)
@given(
    spacing=spacing_values,
    angle=angle_values,
    x=position,
    y=position,
    radius_in_lines=st.floats(min_value=30.0, max_value=200.0),
)
def test_lines_cover_a_circle_to_within_two_percent(spacing, angle, x, y, radius_in_lines):
    radius = radius_in_lines * spacing
    corners = 180
    circle = [
        (
            x + radius * math.cos(2 * math.pi * i / corners),
            y + radius * math.sin(2 * math.pi * i / corners),
        )
        for i in range(corners)
    ]
    region = Region.from_polygons([[circle]])

    segments = hatch(region, spacing, angle)

    check_lines(region, segments, spacing, angle)
    assert total_length(segments) * spacing == pytest.approx(region.area_mm2, rel=0.02)


def test_station_spacing_covers_a_ring_shape():
    # A 10 mm ring with a 6 mm hole, at the station's 0.05 mm spacing and at 45 degrees.
    outer = [
        (40 + 5 * math.cos(math.radians(i)), 30 + 5 * math.sin(math.radians(i))) for i in range(360)
    ]
    inner = [
        (40 + 3 * math.cos(math.radians(i)), 30 + 3 * math.sin(math.radians(i))) for i in range(360)
    ]
    region = Region.from_polygons([[outer, inner]])

    for angle in (0.0, 45.0):
        segments = hatch(region, 0.05, angle)
        check_lines(region, segments, 0.05, angle)
        assert total_length(segments) * 0.05 == pytest.approx(region.area_mm2, rel=0.002)


# ------------------------------------------------- never outside the artwork's box


@pytest.mark.parametrize("angle", [0.0, 30.0, 45.0, 60.0, 90.0, 133.7])
@pytest.mark.parametrize("spacing", [0.05, 0.07])
def test_no_hatch_point_leaves_the_bounding_box_of_the_region_by_even_a_hair(angle, spacing):
    # Artwork may touch the edge of the engrave window (2..78 by 9..52). Turning the
    # lines back from line coordinates rounds, and a point at x = 1.9999999999999998
    # would be outside the window as far as any exact check downstream is concerned.
    triangle_in_the_corner = [(2, 9), (30, 9), (2, 40)]
    region = Region.from_polygons([[square(40, 20, 78, 52)], [triangle_in_the_corner]])

    segments = hatch(region, spacing, angle)

    xs = [point[0] for segment in segments for point in segment]
    ys = [point[1] for segment in segments for point in segment]
    assert len(segments) > 500
    assert region.bounds == (2.0, 9.0, 78.0, 52.0)
    assert min(xs) >= 2.0
    assert max(xs) <= 78.0
    assert min(ys) >= 9.0
    assert max(ys) <= 52.0


# ----------------------------------------------- exact cutting of tangled shapes


corner = st.tuples(st.integers(0, 20), st.integers(0, 20))
tangled_ring = st.lists(corner, min_size=3, max_size=8)
tangled_path = st.tuples(
    st.lists(tangled_ring, min_size=1, max_size=3), st.sampled_from(["nonzero", "evenodd"])
)


@settings(max_examples=100, deadline=None)
@given(
    paths=st.lists(tangled_path, min_size=1, max_size=2),
    spacing=st.sampled_from([0.37, 0.5, 1.0, 1.3]),
    angle=st.sampled_from([0.0, 30.0, 45.0, 90.0, 133.7]),
    bidirectional=st.booleans(),
)
@example(
    paths=[([[(1, 0), (14, 13), (5, 0), (15, 15)], [(10, 11), (0, 7), (18, 15)]], "nonzero")],
    spacing=1.0,
    angle=90.0,
    bidirectional=False,
)
def test_pieces_are_inside_and_the_gaps_between_them_are_outside(
    paths, spacing, angle, bidirectional
):
    artwork = Artwork(
        face_width_mm=80.0,
        face_height_mm=61.0,
        paths=tuple(
            FilledPath(tuple(tuple(ring) for ring in rings), rule) for rings, rule in paths
        ),
        sha256="",
    )
    region = Region.from_artwork(artwork)

    segments = hatch(region, spacing, angle, bidirectional=bidirectional, min_length_mm=0.0)

    check_lines(region, segments, spacing, angle)
    cos_a, sin_a = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    by_line = {}
    for start, end in segments:
        number = round((start[0] * sin_a + start[1] * cos_a) / spacing - 0.5)
        by_line.setdefault(number, []).append((start, end))
    for number, pieces in by_line.items():
        along = [[x * cos_a - y * sin_a for x, y in piece] for piece in pieces]
        # every piece runs in its line's direction of travel ...
        forward = not (bidirectional and number % 2 == 1)
        assert all((b > a) == forward for a, b in along)
        # ... the pieces come in that order too ...
        ordered = sorted(along, key=min, reverse=not forward)
        assert along == ordered
        # ... and between one piece and the next the line is outside the region.
        #
        # Changed by the fixer: the gap was tested at its midpoint with Region.contains,
        # which counts the edge as inside. A line can pass exactly through a crossing
        # where two filled faces meet at one point, and the gap's midpoint can be that
        # point: rings (1,0) (14,13) (5,0) (15,15) and (10,11) (0,7) (18,15) at 1 mm
        # and 90 degrees put it at (13.5, 12.75), where shapely's own cut also has only
        # a point. The gap is now tested at its third and its midpoint, against the
        # inside of the region without its edge; a missed piece would put both inside.
        inside = region.to_shapely()
        for (_, gap_start), (gap_end, _) in itertools.pairwise(pieces):
            if math.dist(gap_start, gap_end) < 1e-6:
                continue
            for share in (1 / 3, 1 / 2):
                point = (
                    gap_start[0] + share * (gap_end[0] - gap_start[0]),
                    gap_start[1] + share * (gap_end[1] - gap_start[1]),
                )
                assert not inside.contains(shapely.Point(point)), (number, point)


# ------------------------------------------------------------------- bad arguments


@pytest.mark.parametrize("spacing", [0.005, 0.05, 5.0])
def test_spacing_at_or_inside_the_limits_is_accepted(spacing):
    assert len(hatch(rect(0, 0, 12, 12), spacing)) > 0


@pytest.mark.parametrize("spacing", [0.0049, 5.0001, 0.0, -0.05, math.nan, math.inf, -math.inf])
def test_spacing_outside_the_limits_is_refused(spacing):
    with pytest.raises(ValueError, match="spacing"):
        hatch(rect(0, 0, 12, 12), spacing)


def test_spacing_is_checked_even_for_an_empty_region():
    with pytest.raises(ValueError, match="spacing"):
        hatch(Region.from_polygons([]), 0.0)


@pytest.mark.parametrize("angle", [math.nan, math.inf, -math.inf])
def test_angle_must_be_finite(angle):
    with pytest.raises(ValueError, match="finite"):
        hatch(rect(0, 0, 12, 12), 1.0, angle)


@pytest.mark.parametrize("minimum", [-0.01, math.nan, math.inf])
def test_minimum_length_must_be_zero_or_more_and_finite(minimum):
    with pytest.raises(ValueError, match="minimum"):
        hatch(rect(0, 0, 12, 12), 1.0, min_length_mm=minimum)


def test_empty_region_gives_no_lines():
    assert hatch(Region.from_polygons([]), 0.05) == ()


def test_region_needing_an_absurd_number_of_lines_is_refused():
    # 1,001 mm at 0.005 mm spacing would be 200,200 lines.
    with pytest.raises(ValueError, match="too large"):
        hatch(rect(0, 0, 1, 1001), 0.005)

    assert len(hatch(rect(0, 0, 1, 100), 0.005)) == 20_000


# -------------------------------------------------------------------------- package


def test_package_exports_hatch_and_segment():
    assert geometry.hatch is hatch
    assert geometry.Segment == tuple[tuple[float, float], tuple[float, float]]


def test_geometry_and_cli_startup_skip_heavy_libraries_and_keep_hatch_callable():
    src = Path(geometry.__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src)
    script = (
        "import sys, laserstation.geometry as g, laserstation.stationd, "
        "laserstation.cli, laserstation.jobs.testgrid; "
        "from laserstation.geometry.hatch import hatch; "
        "assert g.hatch is hatch; "
        "heavy = [m for m in ('numpy', 'shapely', 'PIL', 'svgelements') if m in sys.modules]; "
        "assert not heavy, heavy"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
