"""Tests for laserstation.geometry.transform: FACE millimetres to FIELD millimetres.

A wrong sign here engraves the artwork mirrored or upside down, so the right-angle
cases are worked by hand and compared exactly.

The standard face is 80 x 61 mm, so its centre is FACE (40, 30.5). Centring a FACE point
and turning y up gives u = (x - 40, 30.5 - y):

    corner or point      FACE        u
    A  top-left          (0, 0)      (-40,  30.5)
    B  top-right         (80, 0)     ( 40,  30.5)
    C  bottom-right      (80, 61)    ( 40, -30.5)
    D  bottom-left       (0, 61)     (-40, -30.5)
    E  centre            (40, 30.5)  (  0,   0)
    F  off-centre        (50, 20)    ( 10,  10.5)

Turning u counter-clockwise by 90 degrees sends (ux, uy) to (-uy, ux); by 180 to
(-ux, -uy); by 270 to (uy, -ux).
"""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import laserstation.geometry as geometry
from laserstation.geometry.transform import FaceToField, cos_sin_deg
from laserstation.model import JigCalibration

A, B, C, D, E, F = (0.0, 0.0), (80.0, 0.0), (80.0, 61.0), (0.0, 61.0), (40.0, 30.5), (50.0, 20.0)

RIGHT_ANGLE_CASES = [
    # rotation, FACE point, FIELD point
    (0.0, A, (-40.0, 30.5)),
    (0.0, B, (40.0, 30.5)),
    (0.0, C, (40.0, -30.5)),
    (0.0, D, (-40.0, -30.5)),
    (0.0, E, (0.0, 0.0)),
    (0.0, F, (10.0, 10.5)),
    (90.0, A, (-30.5, -40.0)),
    (90.0, B, (-30.5, 40.0)),
    (90.0, C, (30.5, 40.0)),
    (90.0, D, (30.5, -40.0)),
    (90.0, E, (0.0, 0.0)),
    (90.0, F, (-10.5, 10.0)),
    (180.0, A, (40.0, -30.5)),
    (180.0, B, (-40.0, -30.5)),
    (180.0, C, (-40.0, 30.5)),
    (180.0, D, (40.0, 30.5)),
    (180.0, E, (0.0, 0.0)),
    (180.0, F, (-10.0, -10.5)),
    (270.0, A, (30.5, 40.0)),
    (270.0, B, (30.5, -40.0)),
    (270.0, C, (-30.5, -40.0)),
    (270.0, D, (-30.5, 40.0)),
    (270.0, E, (0.0, 0.0)),
    (270.0, F, (10.5, -10.0)),
]


@pytest.mark.parametrize(("rotation", "face", "field"), RIGHT_ANGLE_CASES)
def test_right_angle_rotations_match_hand_computed_points_exactly(rotation, face, field):
    transform = FaceToField(JigCalibration(rotation_deg=rotation))

    assert transform.point(face) == field


def test_unrotated_face_reads_upright_with_its_top_edge_away_from_the_operator():
    transform = FaceToField(JigCalibration())

    top_left, top_right = transform.point(A), transform.point(B)
    bottom_left = transform.point(D)

    # FIELD y points away from the operator and x to the operator's right.
    assert top_left[1] > bottom_left[1]
    assert top_left[1] == top_right[1]
    assert top_left[0] < top_right[0]


@pytest.mark.parametrize(
    ("rotation", "same_as"),
    [(-90.0, 270.0), (450.0, 90.0), (360.0, 0.0), (-180.0, 180.0), (-360.0, 0.0), (720.0, 0.0)],
)
def test_rotations_a_whole_turn_apart_give_identical_points(rotation, same_as):
    turned = FaceToField(JigCalibration(rotation_deg=rotation))
    reference = FaceToField(JigCalibration(rotation_deg=same_as))

    assert turned.points([A, B, C, D, E, F]) == reference.points([A, B, C, D, E, F])


def test_jig_centre_is_added_after_the_rotation():
    transform = FaceToField(JigCalibration(centre_mm=(5.0, -3.0), rotation_deg=90.0))

    # F turns to (-10.5, 10) and is then shifted by the centre.
    assert transform.point(F) == (-5.5, 7.0)
    assert transform.point(E) == (5.0, -3.0)


def test_thirty_degree_rotation_matches_hand_computed_points():
    transform = FaceToField(JigCalibration(rotation_deg=30.0))

    # FACE (50, 30.5) is u = (10, 0): ten millimetres to the right of the centre.
    # FACE (40, 20.5) is u = (0, 10): ten millimetres above it.
    right = transform.point((50.0, 30.5))
    above = transform.point((40.0, 20.5))

    assert right == pytest.approx((5.0 * math.sqrt(3.0), 5.0), abs=1e-12)
    assert above == pytest.approx((-5.0, 5.0 * math.sqrt(3.0)), abs=1e-12)


def test_face_size_comes_from_the_jig():
    transform = FaceToField(JigCalibration(face_width_mm=100.0, face_height_mm=50.0))

    assert transform.point((50.0, 25.0)) == (0.0, 0.0)
    assert transform.point((0.0, 0.0)) == (-50.0, 25.0)
    assert transform.point((100.0, 50.0)) == (50.0, -25.0)


# ------------------------------------------------------------------- rigid motion

angle = st.floats(min_value=-720.0, max_value=720.0, allow_nan=False, allow_infinity=False)
offset = st.floats(min_value=-60.0, max_value=60.0, allow_nan=False, allow_infinity=False)
coordinate = st.floats(min_value=-200.0, max_value=200.0, allow_nan=False, allow_infinity=False)
face_point = st.tuples(coordinate, coordinate)


@settings(max_examples=300, deadline=None)
@given(rotation=angle, cx=offset, cy=offset, p=face_point, q=face_point)
def test_distances_are_preserved(rotation, cx, cy, p, q):
    transform = FaceToField(JigCalibration(centre_mm=(cx, cy), rotation_deg=rotation))

    moved_p, moved_q = transform.point(p), transform.point(q)

    assert math.dist(moved_p, moved_q) == pytest.approx(math.dist(p, q), abs=1e-9)


@settings(max_examples=300, deadline=None)
@given(rotation=angle, cx=offset, cy=offset, p=face_point, q=face_point, r=face_point)
def test_artwork_is_never_mirrored(rotation, cx, cy, p, q, r):
    # FACE has y down and FIELD has y up. A triangle that turns clockwise on the face
    # must still turn clockwise in the field as the operator sees it, which in numbers
    # means its cross product changes sign and keeps its size.
    transform = FaceToField(JigCalibration(centre_mm=(cx, cy), rotation_deg=rotation))

    def cross(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    on_face = cross(p, q, r)
    in_field = cross(transform.point(p), transform.point(q), transform.point(r))

    assert in_field == pytest.approx(-on_face, abs=1e-6)


# ------------------------------------------------------------------ points, bounds


def test_points_transforms_any_iterable_in_order():
    transform = FaceToField(JigCalibration(rotation_deg=180.0))

    result = transform.points(point for point in (A, F, E))

    assert result == ((40.0, -30.5), (-10.0, -10.5), (0.0, 0.0))
    assert transform.points([]) == ()


def test_bounds_of_the_engrave_window_unrotated():
    transform = FaceToField(JigCalibration())

    # Corners (2, 9) and (78, 52) are u = (-38, 21.5) and (38, -21.5).
    assert transform.bounds((2.0, 9.0, 78.0, 52.0)) == (-38.0, -21.5, 38.0, 21.5)


def test_bounds_of_the_engrave_window_turned_a_quarter():
    transform = FaceToField(JigCalibration(rotation_deg=90.0))

    assert transform.bounds((2.0, 9.0, 78.0, 52.0)) == (-21.5, -38.0, 21.5, 38.0)


def test_bounds_follow_the_jig_centre():
    transform = FaceToField(JigCalibration(centre_mm=(10.0, 20.0)))

    assert transform.bounds((2.0, 9.0, 78.0, 52.0)) == (-28.0, -1.5, 48.0, 41.5)


def test_bounds_of_a_tilted_rectangle_cover_all_four_corners():
    transform = FaceToField(JigCalibration(rotation_deg=45.0))

    # The face's corners are u = (+-40, +-30.5). Turned 45 degrees, the farthest corner
    # along each axis is at (40 + 30.5) * cos(45) = 49.85102807...
    reach = 70.5 * math.sqrt(0.5)
    assert transform.bounds((0.0, 0.0, 80.0, 61.0)) == pytest.approx(
        (-reach, -reach, reach, reach), abs=1e-12
    )


# ------------------------------------------------------------------- bad arguments


@pytest.mark.parametrize(
    "jig",
    [
        JigCalibration(rotation_deg=math.nan),
        JigCalibration(rotation_deg=math.inf),
        JigCalibration(centre_mm=(math.nan, 0.0)),
        JigCalibration(centre_mm=(0.0, math.inf)),
        JigCalibration(face_width_mm=math.nan),
        JigCalibration(face_height_mm=-math.inf),
    ],
)
def test_jig_with_a_value_that_is_not_finite_is_refused(jig):
    with pytest.raises(ValueError, match="finite"):
        FaceToField(jig)


@pytest.mark.parametrize(
    "jig",
    [
        JigCalibration(face_width_mm=0.0),
        JigCalibration(face_width_mm=-80.0),
        JigCalibration(face_height_mm=0.0),
        JigCalibration(face_height_mm=-61.0),
    ],
)
def test_jig_with_a_face_that_has_no_size_is_refused(jig):
    with pytest.raises(ValueError, match="face"):
        FaceToField(jig)


@pytest.mark.parametrize(
    "bad", [(math.nan, 1.0), (1.0, math.nan), (math.inf, 1.0), (1.0, -math.inf)]
)
@pytest.mark.parametrize("rotation", [0.0, 90.0, 33.0])
def test_point_that_is_not_finite_is_refused_not_passed_on(bad, rotation):
    transform = FaceToField(JigCalibration(rotation_deg=rotation))

    with pytest.raises(ValueError, match="finite"):
        transform.point(bad)

    with pytest.raises(ValueError, match="finite"):
        transform.points([A, bad])

    with pytest.raises(ValueError, match="finite"):
        transform.bounds((0.0, 0.0, *bad))


# --------------------------------------------------------------------- cos and sin


@pytest.mark.parametrize(
    ("degrees", "expected"),
    [
        (0.0, (1.0, 0.0)),
        (90.0, (0.0, 1.0)),
        (180.0, (-1.0, 0.0)),
        (270.0, (0.0, -1.0)),
        (360.0, (1.0, 0.0)),
        (-90.0, (0.0, -1.0)),
        (-180.0, (-1.0, 0.0)),
        (450.0, (0.0, 1.0)),
        (-0.0, (1.0, 0.0)),
    ],
)
def test_cos_sin_is_exact_at_right_angles(degrees, expected):
    assert cos_sin_deg(degrees) == expected


@pytest.mark.parametrize(
    ("degrees", "expected"),
    [
        (30.0, (math.sqrt(3.0) / 2.0, 0.5)),
        (45.0, (math.sqrt(0.5), math.sqrt(0.5))),
        (120.0, (-0.5, math.sqrt(3.0) / 2.0)),
        (-30.0, (math.sqrt(3.0) / 2.0, -0.5)),
        (89.999, (1.7453292519057202e-05, 0.9999999998476913)),
    ],
)
def test_cos_sin_at_other_angles(degrees, expected):
    assert cos_sin_deg(degrees) == pytest.approx(expected, abs=1e-15)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_cos_sin_refuses_an_angle_that_is_not_finite(bad):
    with pytest.raises(ValueError, match="finite"):
        cos_sin_deg(bad)


# -------------------------------------------------------------------------- package


def test_package_exports_the_transform():
    assert geometry.FaceToField is FaceToField
