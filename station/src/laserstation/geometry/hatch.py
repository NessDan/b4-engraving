"""Fill a region with parallel lines for the laser to mark.

Coordinates are FACE millimetres, with y pointing down.

Two unit vectors describe a hatch at ``angle_deg``:

- ``travel = (cos, -sin)``: the direction the lines run in. It is the FACE x axis turned
  counter-clockwise on screen by the angle: left to right at 0, toward smaller y at 90.
- ``across = (sin, cos)``: at right angles to the lines. The distance of a point from
  the FACE origin measured this way is its offset: y at angle 0, x at angle 90.

Line number k is the set of points whose offset is ``(k + 0.5) * spacing_mm``. The lines
are fixed to the face, not to the artwork, so the same artwork hatches the same way
wherever its neighbours are.

Each line is cut by a scanline rule: walking along a line, every crossing of the region's
outline switches between outside and inside. To make that count reliable when a line
passes exactly through a corner, each corner is first sorted to one side of every line,
once, and an edge crosses a line exactly when its two corners are on different sides. A
closed outline therefore always crosses a line an even number of times.

A line that passes within ``EDGE_TOLERANCE_MM`` of a corner counts as passing through it.
Profile coordinates have three decimals, so at spacings such as 0.03 mm the edges of the
artwork lie on the lines in decimal, while ``(k + 0.5) * spacing_mm`` and the corner come
out a few 1e-15 mm apart in floating point, in either direction. Without the tolerance a
bar exactly one line tall could get no line or two, at random.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from laserstation.geometry.transform import cos_sin_deg
from laserstation.model import Bounds, Point

if TYPE_CHECKING:
    from laserstation.geometry.region import Region

Segment = tuple[Point, Point]
"""One hatch piece: the laser marks from the first point to the second."""

MIN_SPACING_MM = 0.005
MAX_SPACING_MM = 5.0

MAX_LINES = 200_000
"""The most lines one call may produce. A full face at the smallest spacing needs about
20,000; a region that would need more than this is refused, not hatched in part."""

EDGE_TOLERANCE_MM = 1e-9
"""A line this close to a corner, on either side, counts as passing through it. Far below
anything the laser resolves, and far above the rounding of coordinates on the face."""


def hatch(
    region: Region,
    spacing_mm: float,
    angle_deg: float = 0.0,
    bidirectional: bool = True,
    min_length_mm: float = 0.01,
) -> tuple[Segment, ...]:
    """The pieces of the hatch lines that lie inside ``region``, in marking order.

    Order: by line number, ascending. Within a line, in the direction of travel. With
    ``bidirectional``, odd-numbered lines run the other way: their pieces come in the
    opposite order and each piece's ends are swapped. Pieces shorter than
    ``min_length_mm`` are dropped, as are points where a line only touches the region and
    pieces no longer than ``EDGE_TOLERANCE_MM``, whatever ``min_length_mm`` is.

    A line that runs along an edge of the region, to within ``EDGE_TOLERANCE_MM``, is
    drawn where the region lies on its higher-offset side and not where the region lies
    on its lower-offset side.

    No point of the result lies outside the region's bounding box.

    Raises ValueError if ``spacing_mm`` is not between 0.005 and 5, if ``angle_deg`` or
    ``min_length_mm`` is not finite, if ``min_length_mm`` is negative, if the region
    would need more than ``MAX_LINES`` lines, or if it lies so far from the face origin
    (more than 2**50 spacings) that the lines can no longer be told apart.
    """
    if not MIN_SPACING_MM <= spacing_mm <= MAX_SPACING_MM:
        raise ValueError("the hatch spacing must be between 0.005 and 5 mm")
    if not (math.isfinite(min_length_mm) and min_length_mm >= 0.0):
        raise ValueError("the minimum piece length must be zero or more, and finite")
    cos_a, sin_a = cos_sin_deg(angle_deg)
    if region.is_empty:
        return ()

    crossings = _crossings_by_line(region.contours(), spacing_mm, cos_a, sin_a)
    box = region.bounds
    segments: list[Segment] = []
    for k in sorted(crossings):
        line_offset = _line_offset(k, spacing_mm)
        pieces = _pieces_inside(sorted(crossings[k]), min_length_mm)
        if bidirectional and k % 2 == 1:
            pieces = [(end, start) for start, end in reversed(pieces)]
        for start, end in pieces:
            segments.append(
                (
                    _face_point(start, line_offset, cos_a, sin_a, box),
                    _face_point(end, line_offset, cos_a, sin_a, box),
                )
            )
    return tuple(segments)


def _crossings_by_line(
    contours: tuple[tuple[Point, ...], ...], spacing_mm: float, cos_a: float, sin_a: float
) -> dict[int, list[float]]:
    """For each line number, where the line crosses the outlines, as distances along it."""
    # Every outline in line coordinates: how far along the lines each corner is, how far
    # across them, and the number of the first line at or beyond the corner. That number
    # sorts the corner to one side of every line: lines with a lower number are before
    # the corner, all others are at or beyond it.
    outlines = []
    for ring in contours:
        along = [x * cos_a - y * sin_a for x, y in ring]
        offset = [x * sin_a + y * cos_a for x, y in ring]
        first_line = [_first_line_at_or_beyond(value, spacing_mm) for value in offset]
        outlines.append((along, offset, first_line))

    lowest = min(min(first_line) for _, _, first_line in outlines)
    highest = max(max(first_line) for _, _, first_line in outlines)
    if highest - lowest > MAX_LINES:
        raise ValueError("the region is too large to hatch at this spacing")

    crossings: dict[int, list[float]] = {}
    for along, offset, first_line in outlines:
        corners = len(along)
        for i in range(corners):
            j = (i + 1) % corners
            # The edge from corner i to corner j crosses the lines numbered from the
            # lower "first line" up to, but not including, the higher one. An edge whose
            # corners share a number crosses none, which covers edges along a line.
            for k in range(min(first_line[i], first_line[j]), max(first_line[i], first_line[j])):
                line_offset = _line_offset(k, spacing_mm)
                share = (line_offset - offset[i]) / (offset[j] - offset[i])
                # A line taken as passing through a corner may lie a hair outside the
                # edge's span; it meets the edge at that corner, not on its extension.
                share = min(max(share, 0.0), 1.0)
                crossings.setdefault(k, []).append(along[i] + share * (along[j] - along[i]))
    return crossings


def _first_line_at_or_beyond(offset: float, spacing_mm: float) -> int:
    """The number of the first line at or beyond a corner at this offset.

    "At" allows ``EDGE_TOLERANCE_MM``. The answer is checked with the very expression that
    places the lines, ``(k + 0.5) * spacing_mm``, so that the corner is sorted the same
    way as the line is drawn.
    """
    reach = offset - EDGE_TOLERANCE_MM
    if not abs(reach / spacing_mm) < 2.0**50:
        # Beyond this, k + 0.5 is no longer exact and the lines cannot be told apart.
        raise ValueError("the region lies too far from the face origin to hatch")
    k = math.ceil(reach / spacing_mm - 0.5)
    while _line_offset(k - 1, spacing_mm) >= reach:
        k -= 1
    while _line_offset(k, spacing_mm) < reach:
        k += 1
    return k


def _line_offset(k: int, spacing_mm: float) -> float:
    """Where line number k lies: its perpendicular offset from the FACE origin."""
    return (k + 0.5) * spacing_mm


def _pieces_inside(crossings: list[float], min_length_mm: float) -> list[tuple[float, float]]:
    """Pair sorted crossings into the stretches of one line that are inside the region.

    The line is outside before its first crossing, so it is inside between the 1st and
    2nd crossing, the 3rd and 4th, and so on. ``strict=True`` insists on an even count,
    which the corner sorting in ``_crossings_by_line`` guarantees.
    """
    pieces: list[tuple[float, float]] = []
    for start, end in zip(crossings[0::2], crossings[1::2], strict=True):
        if pieces and start - pieces[-1][1] <= EDGE_TOLERANCE_MM:
            # Two stretches that meet at a point, where shapes touch corner to corner on
            # the line, or that rounding leaves a few 1e-17 mm apart: one stroke, not two.
            pieces[-1] = (pieces[-1][0], end)
        else:
            pieces.append((start, end))
    # A piece no longer than the tolerance is a line touching the region as far as
    # rounding can tell (a corner, or a sliver a few 1e-16 mm wide), not a mark.
    return [
        (start, end)
        for start, end in pieces
        if end - start > EDGE_TOLERANCE_MM and end - start >= min_length_mm
    ]


def _face_point(
    distance_along: float, line_offset: float, cos_a: float, sin_a: float, box: Bounds
) -> Point:
    """Back from line coordinates to FACE coordinates, kept inside the region's box.

    Rounding can carry the result a hair outside the region's bounding box, to
    x = 1.9999999999999998 for artwork that starts at x = 2. The true point is inside the
    box, so moving the result back to the box's edge moves it toward the truth.
    """
    x = distance_along * cos_a + line_offset * sin_a
    y = -distance_along * sin_a + line_offset * cos_a
    min_x, min_y, max_x, max_y = box
    return (min(max(x, min_x), max_x), min(max(y, min_y), max_y))
