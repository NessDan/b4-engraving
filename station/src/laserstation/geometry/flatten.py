"""Turn Bezier curves into polylines that stay within a tolerance of the true curve.

The curve is cut into chords at equal steps of its parameter t. How many chords are
needed follows from one fact: over a parameter step h, a chord strays from the curve by
at most h * h / 8 times the largest second derivative of the curve. That bound holds in
both directions, so no point of the curve is farther than the tolerance from the
polyline and no point of the polyline is farther than the tolerance from the curve.

For a quadratic the second derivative is the constant 2 * (p0 - 2*p1 + p2). For a cubic
it runs in a straight line from 6 * (p0 - 2*p1 + p2) to 6 * (p1 - 2*p2 + p3), so its
largest length is at one of those two ends.

The engraving profile's checkers in the backend and the admin page make the same points
from the same curves (to count them for rule 7, check them for rule 11 and test them for
"nothing to engrave"), so the arithmetic here uses only +, -, *, / and a square root, in an
order JavaScript repeats bit for bit. Lengths are worked out as sqrt(x*x + y*y), not with
``math.hypot``, which Python and JavaScript round differently.
"""

from __future__ import annotations

import math

from laserstation.model import Bounds, Point

MAX_POINTS = 10_000
"""The most points one curve may become. A curve that would need more is refused."""


def flatten_quadratic(p0: Point, p1: Point, p2: Point, tolerance: float) -> list[Point]:
    """Flatten the quadratic Bezier curve from ``p0`` to ``p2`` with control point ``p1``.

    Returns the points after ``p0``, up to and including ``p2`` exactly as given. Every
    point lies inside the bounding box of the three control points.

    Raises ValueError if a coordinate or the tolerance is not finite, if the tolerance is
    not positive, or if the curve is too large to flatten within the tolerance using at
    most ``MAX_POINTS`` points. The result is never cut short to fit.
    """
    controls = (p0, p1, p2)
    _check_arguments(controls, tolerance)
    bend = _length(p0[0] - 2.0 * p1[0] + p2[0], p0[1] - 2.0 * p1[1] + p2[1])
    chords = _chords_needed(2.0 * bend, tolerance)
    box = _bounding_box(controls)

    p0x, p0y = p0
    p1x, p1y = p1
    p2x, p2y = p2
    min_x, min_y, max_x, max_y = box
    points: list[Point] = []
    for i in range(1, chords):
        t = i / chords
        s = 1.0 - t
        w0, w1, w2 = s * s, 2.0 * s * t, t * t
        x = w0 * p0x + w1 * p1x + w2 * p2x
        y = w0 * p0y + w1 * p1y + w2 * p2y
        points.append((min(max(x, min_x), max_x), min(max(y, min_y), max_y)))
    points.append((float(p2x), float(p2y)))
    return points


def flatten_cubic(p0: Point, p1: Point, p2: Point, p3: Point, tolerance: float) -> list[Point]:
    """Flatten the cubic Bezier curve from ``p0`` to ``p3`` with control points ``p1``, ``p2``.

    Returns the points after ``p0``, up to and including ``p3`` exactly as given. Every
    point lies inside the bounding box of the four control points.

    Raises ValueError in the same cases as ``flatten_quadratic``.
    """
    controls = (p0, p1, p2, p3)
    _check_arguments(controls, tolerance)
    bend_at_start = _length(p0[0] - 2.0 * p1[0] + p2[0], p0[1] - 2.0 * p1[1] + p2[1])
    bend_at_end = _length(p1[0] - 2.0 * p2[0] + p3[0], p1[1] - 2.0 * p2[1] + p3[1])
    chords = _chords_needed(6.0 * max(bend_at_start, bend_at_end), tolerance)
    box = _bounding_box(controls)

    p0x, p0y = p0
    p1x, p1y = p1
    p2x, p2y = p2
    p3x, p3y = p3
    min_x, min_y, max_x, max_y = box
    points: list[Point] = []
    for i in range(1, chords):
        t = i / chords
        s = 1.0 - t
        w0, w1, w2, w3 = s * s * s, 3.0 * s * s * t, 3.0 * s * t * t, t * t * t
        x = w0 * p0x + w1 * p1x + w2 * p2x + w3 * p3x
        y = w0 * p0y + w1 * p1y + w2 * p2y + w3 * p3y
        points.append((min(max(x, min_x), max_x), min(max(y, min_y), max_y)))
    points.append((float(p3x), float(p3y)))
    return points


def _check_arguments(controls: tuple[Point, ...], tolerance: float) -> None:
    if not (math.isfinite(tolerance) and tolerance > 0.0):
        raise ValueError("the flattening tolerance must be a positive, finite number")
    for x, y in controls:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("every coordinate of a curve must be finite")


def _length(x: float, y: float) -> float:
    """The length of the vector (x, y), as sqrt(x*x + y*y) (see the module notes).

    It differs from ``math.hypot`` by a rounding step or two at most, for every coordinate a
    profile file can hold. For a part above about 1e154 it gives infinity, which
    ``_chords_needed`` refuses as it would refuse the true length.
    """
    return math.sqrt(x * x + y * y)


def _chords_needed(largest_second_derivative: float, tolerance: float) -> int:
    """How many equal parameter steps keep every chord within ``tolerance`` of the curve.

    With n chords the step is 1/n and a chord strays by at most
    largest_second_derivative / (8 * n * n), so n must be at least the square root below.
    """
    needed = math.sqrt(largest_second_derivative / (8.0 * tolerance))
    # Written so that infinity and NaN (from coordinates near the largest float) are
    # refused too: neither compares as less than or equal to anything.
    if not needed <= MAX_POINTS:
        raise ValueError("the curve is too large to flatten within the tolerance")
    return max(1, math.ceil(needed))


def _bounding_box(controls: tuple[Point, ...]) -> Bounds:
    xs = [point[0] for point in controls]
    ys = [point[1] for point in controls]
    return (min(xs), min(ys), max(xs), max(ys))
