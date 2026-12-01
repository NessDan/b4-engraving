"""Map artwork coordinates (FACE) to laser field coordinates (FIELD).

FACE has its origin at the face's top-left corner with y pointing down. FIELD has its
origin at the centre of the laser's field with y pointing away from the operator. See
``laserstation.model`` for both.

For a FACE point (x, y) on a face W wide and H high:

1. u = (x - W/2, -(y - H/2)): move the origin to the face's centre and turn y up.
2. Rotate u counter-clockwise by the jig's ``rotation_deg``.
3. Add the jig's ``centre_mm``.

With rotation 0 the artwork reads upright from the operator's side and the face's top
edge is the edge farthest from the operator.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from laserstation.model import Bounds, JigCalibration, Point

_QUARTER_TURNS = ((1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0))
"""(cos, sin) of 0, 90, 180 and 270 degrees."""


def cos_sin_deg(angle_deg: float) -> tuple[float, float]:
    """The cosine and sine of an angle in degrees, exact at every multiple of 90.

    ``math.cos(math.radians(90))`` is 6e-17, not 0. Left alone, that would tilt every
    quarter-turned jig and every vertical hatch line by a hair, so the right angles are
    looked up instead of computed.

    The angle is first reduced to less than a whole turn with ``math.fmod``, which is
    exact. Turning a huge angle into radians directly rounds away part of its fraction of
    a turn: 1e17 degrees is exactly 280 degrees, which ``math.radians(1e17)`` no longer
    holds.
    """
    if not math.isfinite(angle_deg):
        raise ValueError("an angle must be a finite number of degrees")
    within_a_turn = math.fmod(angle_deg, 360.0)
    quarter_turns, remainder = divmod(within_a_turn, 90.0)
    if remainder == 0.0:
        return _QUARTER_TURNS[int(quarter_turns) % 4]
    radians = math.radians(within_a_turn)
    return (math.cos(radians), math.sin(radians))


class FaceToField:
    """The rigid motion that carries FACE millimetres to FIELD millimetres for one jig."""

    def __init__(self, jig: JigCalibration) -> None:
        values = (jig.face_width_mm, jig.face_height_mm, *jig.centre_mm, jig.rotation_deg)
        if not all(math.isfinite(value) for value in values):
            raise ValueError("every value of the jig calibration must be finite")
        if not (jig.face_width_mm > 0.0 and jig.face_height_mm > 0.0):
            raise ValueError("the jig calibration's face must have a width and a height")
        self._half_width = jig.face_width_mm / 2.0
        self._half_height = jig.face_height_mm / 2.0
        self._cos, self._sin = cos_sin_deg(jig.rotation_deg)
        self._centre_x, self._centre_y = jig.centre_mm

    def point(self, p: Point) -> Point:
        """The FIELD position of one FACE point. Raises ValueError if it is not finite."""
        ux = p[0] - self._half_width
        uy = -(p[1] - self._half_height)
        x = ux * self._cos - uy * self._sin + self._centre_x
        y = ux * self._sin + uy * self._cos + self._centre_y
        # A NaN or infinite input always gives a NaN or infinite result, so one check of
        # the result covers both. Such a point must never reach the laser.
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("a point to transform must be finite")
        return (x, y)

    def points(self, pts: Iterable[Point]) -> tuple[Point, ...]:
        """The FIELD positions of several FACE points, in the same order."""
        return tuple(self.point(p) for p in pts)

    def bounds(self, b: Bounds) -> Bounds:
        """The FIELD bounding box of a FACE rectangle (min_x, min_y, max_x, max_y).

        A rotated rectangle's box is wider than the rectangle, so all four corners are
        transformed and the box is taken around them.
        """
        min_x, min_y, max_x, max_y = b
        corners = self.points(((min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y)))
        xs = [x for x, _ in corners]
        ys = [y for _, y in corners]
        return (min(xs), min(ys), max(xs), max(ys))
