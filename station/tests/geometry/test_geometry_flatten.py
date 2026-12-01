"""Tests for laserstation.geometry.flatten.

A flattened curve is what the laser follows, so the checks here are geometric: the
polyline must stay within the tolerance of the true curve, end exactly where the curve
ends, stay inside the box of its control points, and never grow without bound.
"""

from __future__ import annotations

import itertools
import math

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import laserstation.geometry as geometry
from laserstation.geometry.flatten import flatten_cubic, flatten_quadratic

# ------------------------------------------------------------------ reference maths
# Written independently of the code under test: de Casteljau's construction by repeated
# interpolation, not a polynomial in t.


def lerp(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def quadratic_point(p0, p1, p2, t):
    return lerp(lerp(p0, p1, t), lerp(p1, p2, t), t)


def cubic_point(p0, p1, p2, p3, t):
    return lerp(quadratic_point(p0, p1, p2, t), quadratic_point(p1, p2, p3, t), t)


def farthest_from_polyline(points, polyline):
    """The largest distance from any of ``points`` to the nearest part of ``polyline``."""
    pts = np.asarray(points, dtype=float)[:, None, :]
    line = np.asarray(polyline, dtype=float)
    start = line[None, :-1, :]
    step = line[None, 1:, :] - start
    length_sq = np.sum(step * step, axis=2)
    along = np.sum((pts - start) * step, axis=2) / np.where(length_sq == 0.0, 1.0, length_sq)
    nearest = start + np.clip(along, 0.0, 1.0)[:, :, None] * step
    distance = np.sqrt(np.sum((pts - nearest) ** 2, axis=2))
    return float(distance.min(axis=1).max())


def corners_and_midpoints(polyline):
    middles = [lerp(a, b, 0.5) for a, b in itertools.pairwise(polyline)]
    return [*polyline, *middles]


DENSE = 400
"""Samples of the true curve used as the reference."""

DENSE_SLACK = 0.002
"""How far the 400-chord reference can itself be from the true curve, for control points
within 50 mm of the origin: at most 6 * 283 / (8 * 400**2) = 0.0013 mm."""

coordinate = st.floats(min_value=-50.0, max_value=50.0, allow_nan=False, allow_infinity=False)
point = st.tuples(coordinate, coordinate)
tolerance = st.floats(min_value=0.05, max_value=5.0, allow_nan=False, allow_infinity=False)


# ------------------------------------------------------------------- worked examples


def test_quadratic_that_needs_two_chords_gets_the_curve_midpoint_and_the_end():
    # Second difference p0 - 2*p1 + p2 = (0, -16), so a chord over a parameter step h
    # strays by h*h/8 * 32. Two chords (h = 1/2) stray by exactly 1.0, the tolerance.
    # The curve's midpoint is p0/4 + p1/2 + p2/4 = (4, 4).
    assert flatten_quadratic((0.0, 0.0), (4.0, 8.0), (8.0, 0.0), 1.0) == [(4.0, 4.0), (8.0, 0.0)]


def test_quadratic_with_a_slightly_tighter_tolerance_gets_a_third_chord():
    points = flatten_quadratic((0.0, 0.0), (4.0, 8.0), (8.0, 0.0), 0.99)

    assert len(points) == 3
    assert points[-1] == (8.0, 0.0)


def test_cubic_that_needs_two_chords_gets_the_curve_midpoint_and_the_end():
    # Second differences are (1, -2) and (-1, -2), both sqrt(5) long, so the second
    # derivative is at most 6 * sqrt(5) = 13.42. Two chords stray by at most
    # 13.42 / 32 = 0.4193, just inside the tolerance of 0.42.
    # The curve's midpoint is (p0 + 3*p1 + 3*p2 + p3) / 8 = (2, 1.5).
    points = flatten_cubic((0.0, 0.0), (1.0, 2.0), (3.0, 2.0), (4.0, 0.0), 0.42)

    assert points == [(2.0, 1.5), (4.0, 0.0)]


def test_cubic_with_a_tolerance_just_too_tight_for_two_chords_gets_three():
    points = flatten_cubic((0.0, 0.0), (1.0, 2.0), (3.0, 2.0), (4.0, 0.0), 0.41)

    assert len(points) == 3
    assert points[-1] == (4.0, 0.0)


def test_curve_that_is_really_a_straight_line_becomes_one_chord():
    assert flatten_quadratic((0.0, 0.0), (5.0, 5.0), (10.0, 10.0), 0.01) == [(10.0, 10.0)]
    assert flatten_cubic((0.0, 0.0), (1.0, 1.0), (2.0, 2.0), (3.0, 3.0), 0.01) == [(3.0, 3.0)]


def test_curve_whose_points_all_coincide_becomes_its_end_point():
    here = (12.5, 30.25)

    assert flatten_quadratic(here, here, here, 0.01) == [here]
    assert flatten_cubic(here, here, here, here, 0.01) == [here]


def test_straight_but_overshooting_cubic_is_followed_past_its_end_points():
    # All four points are on the x axis, but the control points pull the curve out to
    # x = 5.85 before it comes back to end at x = 1. One chord would hide that.
    points = flatten_cubic((0.0, 0.0), (10.0, 0.0), (5.0, 0.0), (1.0, 0.0), 0.01)

    # x(t) = 30t - 45t^2 + 16t^3, so x'(t) = 0 at t = (15 - sqrt(65)) / 16 = 0.4336,
    # where x = 5.8519.
    peak_t = (15.0 - math.sqrt(65.0)) / 16.0
    peak_x = cubic_point((0.0, 0.0), (10.0, 0.0), (5.0, 0.0), (1.0, 0.0), peak_t)[0]
    assert peak_x == pytest.approx(5.8519, abs=1e-4)
    assert peak_x - 0.01 <= max(x for x, _ in points) <= peak_x + 1e-12
    assert all(y == 0.0 for _, y in points)


def test_end_point_is_returned_exactly_and_start_point_is_left_out():
    start = (0.1 + 0.2, 1.0 / 3.0)
    end = (2.0 / 3.0, 0.1 * 7)

    quadratic = flatten_quadratic(start, (5.0, 9.0), end, 0.01)
    cubic = flatten_cubic(start, (5.0, 9.0), (-3.0, 4.0), end, 0.01)

    assert quadratic[-1] == end
    assert cubic[-1] == end
    assert start not in quadratic
    assert start not in cubic


def test_points_are_plain_float_pairs_even_for_integer_input():
    points = flatten_quadratic((0, 0), (4, 8), (8, 0), 1)

    assert points == [(4.0, 4.0), (8.0, 0.0)]
    assert all(type(value) is float for pair in points for value in pair)


# ------------------------------------------------------------------------ tolerance


@settings(max_examples=150, deadline=None)
@given(p0=point, p1=point, p2=point, tol=tolerance)
def test_quadratic_polyline_and_true_curve_stay_within_the_tolerance(p0, p1, p2, tol):
    polyline = [p0, *flatten_quadratic(p0, p1, p2, tol)]
    curve = [quadratic_point(p0, p1, p2, i / DENSE) for i in range(DENSE + 1)]

    assert farthest_from_polyline(curve, polyline) <= tol * (1.0 + 1e-9) + 1e-9
    assert farthest_from_polyline(corners_and_midpoints(polyline), curve) <= tol + DENSE_SLACK


@settings(max_examples=150, deadline=None)
@given(p0=point, p1=point, p2=point, p3=point, tol=tolerance)
def test_cubic_polyline_and_true_curve_stay_within_the_tolerance(p0, p1, p2, p3, tol):
    polyline = [p0, *flatten_cubic(p0, p1, p2, p3, tol)]
    curve = [cubic_point(p0, p1, p2, p3, i / DENSE) for i in range(DENSE + 1)]

    assert farthest_from_polyline(curve, polyline) <= tol * (1.0 + 1e-9) + 1e-9
    assert farthest_from_polyline(corners_and_midpoints(polyline), curve) <= tol + DENSE_SLACK


def test_station_tolerance_on_a_letter_sized_curve():
    # A 3 mm round corner drawn as a cubic, flattened at the station's 0.01 mm.
    k = 0.5522847498
    p0, p1, p2, p3 = (10.0, 13.0), (10.0, 13.0 - 3 * k), (13.0 - 3 * k, 10.0), (13.0, 10.0)

    polyline = [p0, *flatten_cubic(p0, p1, p2, p3, 0.01)]

    curve = [cubic_point(p0, p1, p2, p3, i / 2000) for i in range(2001)]
    assert farthest_from_polyline(curve, polyline) <= 0.01
    assert 2 < len(polyline) < 40


# ------------------------------------------------------------- control points' box


@pytest.mark.parametrize("tol", [0.045, 0.04, 0.03, 0.02, 0.01, 0.005])
def test_curve_drawn_along_a_window_edge_stays_exactly_on_it(tol):
    # Every control point has y = 9 (the top of the engrave window), so the true curve
    # has y = 9 everywhere. Rounding must not push a point to 8.999999999999998, or the
    # profile's window check would reject artwork that touches the edge.
    quadratic = flatten_quadratic((0.0, 9.0), (10.0, 9.0), (0.0, 9.0), tol)
    cubic = flatten_cubic((0.0, 9.0), (10.0, 9.0), (-5.0, 9.0), (3.0, 9.0), tol)

    assert len(quadratic) > 5
    assert len(cubic) > 5
    assert {y for _, y in quadratic} == {9.0}
    assert {y for _, y in cubic} == {9.0}


wide = st.floats(min_value=-1000.0, max_value=1000.0, allow_nan=False, allow_infinity=False)
wide_point = st.tuples(wide, wide)


@settings(max_examples=200, deadline=None)
@given(p0=wide_point, p1=wide_point, p2=wide_point, p3=wide_point, tol=tolerance)
def test_no_point_leaves_the_box_of_the_control_points(p0, p1, p2, p3, tol):
    for controls, points in (
        ((p0, p1, p2), flatten_quadratic(p0, p1, p2, tol)),
        ((p0, p1, p2, p3), flatten_cubic(p0, p1, p2, p3, tol)),
    ):
        xs = [x for x, _ in controls]
        ys = [y for _, y in controls]
        assert all(min(xs) <= x <= max(xs) and min(ys) <= y <= max(ys) for x, y in points)


# ---------------------------------------------------------------------------- bound


def test_curve_needing_exactly_10000_points_is_flattened():
    # Second difference (0, 4e8): chords needed = sqrt(4e8 / (4 * 1)) = 10,000.
    points = flatten_quadratic((0.0, 0.0), (0.0, -2.0e8), (0.0, 0.0), 1.0)

    assert len(points) == 10_000
    assert points[-1] == (0.0, 0.0)


def test_curve_needing_more_than_10000_points_is_refused_not_truncated():
    with pytest.raises(ValueError, match="too large"):
        flatten_quadratic((0.0, 0.0), (0.0, -2.0001e8), (0.0, 0.0), 1.0)

    with pytest.raises(ValueError, match="too large"):
        flatten_cubic((0.0, 0.0), (0.0, 1.0e9), (0.0, -1.0e9), (0.0, 0.0), 0.01)


@pytest.mark.parametrize("huge", [1e150, 1e300, 1.7e308])
def test_absurd_coordinates_are_refused_without_overflow_errors(huge):
    with pytest.raises(ValueError, match="too large"):
        flatten_quadratic((0.0, 0.0), (huge, -huge), (0.0, 0.0), 0.01)

    with pytest.raises(ValueError, match="too large"):
        flatten_cubic((0.0, 0.0), (huge, huge), (-huge, -huge), (0.0, 0.0), 0.01)


any_finite = st.floats(allow_nan=False, allow_infinity=False)
any_point = st.tuples(any_finite, any_finite)
any_tolerance = st.floats(min_value=1e-12, max_value=1e6, allow_nan=False, allow_infinity=False)


def points_or_refusal(flatten, controls, tol):
    try:
        return flatten(*controls, tol)
    except ValueError as refusal:
        return refusal


@settings(max_examples=300, deadline=None)
@given(p0=any_point, p1=any_point, p2=any_point, p3=any_point, tol=any_tolerance)
def test_any_finite_input_gives_at_most_10000_points_or_a_refusal(p0, p1, p2, p3, tol):
    for flatten, controls in ((flatten_quadratic, (p0, p1, p2)), (flatten_cubic, (p0, p1, p2, p3))):
        result = points_or_refusal(flatten, controls, tol)

        if isinstance(result, ValueError):
            assert "too large" in str(result)
        else:
            assert 1 <= len(result) <= 10_000
            assert result[-1] == controls[-1]


# ------------------------------------------------------------------- bad arguments


@pytest.mark.parametrize("bad", [0.0, -0.01, math.nan, math.inf, -math.inf])
def test_tolerance_must_be_positive_and_finite(bad):
    with pytest.raises(ValueError, match="tolerance"):
        flatten_quadratic((0.0, 0.0), (4.0, 8.0), (8.0, 0.0), bad)

    with pytest.raises(ValueError, match="tolerance"):
        flatten_cubic((0.0, 0.0), (1.0, 2.0), (3.0, 2.0), (4.0, 0.0), bad)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("position", [0, 1, 2, 3])
@pytest.mark.parametrize("axis", [0, 1])
def test_every_coordinate_must_be_finite(bad, position, axis):
    controls = [[0.0, 0.0], [1.0, 2.0], [3.0, 2.0], [4.0, 0.0]]
    controls[position][axis] = bad
    p0, p1, p2, p3 = (tuple(pair) for pair in controls)

    with pytest.raises(ValueError, match="finite"):
        flatten_cubic(p0, p1, p2, p3, 0.01)

    if position < 3:
        with pytest.raises(ValueError, match="finite"):
            flatten_quadratic(p0, p1, p2, 0.01)


# -------------------------------------------------------------------------- package


def test_package_exports_the_flatten_functions():
    assert geometry.flatten_quadratic is flatten_quadratic
    assert geometry.flatten_cubic is flatten_cubic
