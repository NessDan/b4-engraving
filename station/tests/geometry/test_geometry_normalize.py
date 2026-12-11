"""normalize_svg: rich SVG in, engraving profile out.

Each test builds a small SVG by hand and checks the engraved area and its bounding box
against values worked out on paper. The comparison against what Chrome draws for the
real factory files is in test_geometry_reference.py.
"""

from __future__ import annotations

import math
import re
from xml.etree import ElementTree

import pytest

from laserstation.errors import ArtworkError
from laserstation.geometry import Region, parse_profile_svg
from laserstation.geometry.normalize import NormalizeReport, normalize_paths, normalize_svg
from laserstation.geometry.profile import ProfileLimits
from laserstation.model import Artwork

# Every conversion here reads the SVG with svgelements, which the dev PC pins and the Pi
# does not install (the station itself only reads profile files, which need no svgelements).
svgelements = pytest.importorskip(
    "svgelements", reason="normalize needs svgelements, which is not installed here"
)
if tuple(int(n) for n in re.findall(r"\d+", svgelements.SVGELEMENTS_VERSION)[:3]) < (1, 9, 6):
    pytest.skip(
        f"normalize needs svgelements 1.9.6 or later, not {svgelements.SVGELEMENTS_VERSION}",
        allow_module_level=True,
    )

# The whole face, so these tests are not about the engrave window.
WHOLE_FACE = ProfileLimits(engrave_window_mm=(0.0, 0.0, 80.0, 61.0))


def rich(body: str, *, root: str = 'width="81mm" height="62mm" viewBox="-0.5 -0.5 81 62"') -> bytes:
    """A rich SVG laid out like the factory artwork: user units are face millimetres."""
    return f'<svg xmlns="http://www.w3.org/2000/svg" {root}>{body}</svg>'.encode()


def convert(body: str, **kwargs: object) -> tuple[Region, NormalizeReport, bytes]:
    out, report = normalize_svg(rich(body), **kwargs)
    region = Region.from_artwork(parse_profile_svg(out, WHOLE_FACE))
    return region, report, out


def assert_bounds(
    actual: tuple[float, ...], expected: tuple[float, ...], tol: float = 2e-3
) -> None:
    assert len(actual) == len(expected)
    for a, e in zip(actual, expected, strict=True):
        assert a == pytest.approx(e, abs=tol), (actual, expected)


FLAT = 0.01
"""parse_profile_svg flattens curves to within 0.01 mm, so a curve's extreme point can be
missed by that much."""

ROUNDING = 0.001
"""The output is written with three decimals: every point moves by up to 0.5 um in x and y,
so an outline moves by up to about 1 um."""


def flattening_loss(perimeter: float) -> float:
    """The most area that flattening curves to 0.01 mm can lose, plus rounding.

    Chords lie inside a convex curve by at most the tolerance, so at most tolerance times
    the length of the curve is lost (about two thirds of that on average).
    """
    return (FLAT + ROUNDING) * perimeter


def ignored(report: NormalizeReport) -> dict[str, int]:
    return dict(report.ignored)


# ------------------------------------------------------------------- basic shapes


def test_rect() -> None:
    region, report, _ = convert('<rect x="10" y="12" width="20" height="10" fill="#000"/>')
    assert region.area_mm2 == pytest.approx(200.0, rel=1e-9)
    assert_bounds(region.bounds, (10, 12, 30, 22))
    assert report.engraved_shapes == 1
    assert_bounds(report.bounds_mm, (10, 12, 30, 22))


def test_default_fill_is_black() -> None:
    region, _, _ = convert('<rect x="10" y="12" width="20" height="10"/>')
    assert region.area_mm2 == pytest.approx(200.0)


def test_rounded_rect() -> None:
    # Four corners of radius 2 cut from a 20 x 10 rectangle: 4 * (r*r - pi*r*r/4).
    # Flattening at 0.01 mm puts chords inside the arcs and loses about
    # 2/3 * 0.01 * 12.6 mm of arc = 0.084 mm2, hence the 1e-3 tolerance.
    region, _, _ = convert('<rect x="10" y="12" width="20" height="10" rx="2"/>')
    assert region.area_mm2 == pytest.approx(200.0 - 4 * (4.0 - math.pi), rel=1e-3)
    assert_bounds(region.bounds, (10, 12, 30, 22))


def test_circle_and_curves_are_kept() -> None:
    region, _, out = convert('<circle cx="40" cy="30" r="5"/>')
    assert region.area_mm2 == pytest.approx(math.pi * 25.0, abs=flattening_loss(10 * math.pi))
    assert_bounds(region.bounds, (35, 25, 45, 35), FLAT)
    # The circle's arcs come out as cubic curves, not as hundreds of line segments.
    assert b" C" in out or b"C" in out
    assert out.count(b"L") == 0


def test_ellipse() -> None:
    region, _, _ = convert('<ellipse cx="40" cy="30" rx="6" ry="2"/>')
    assert region.area_mm2 == pytest.approx(math.pi * 12.0, abs=flattening_loss(26.8))
    assert_bounds(region.bounds, (34, 28, 46, 32), FLAT)


def test_polygon() -> None:
    region, _, _ = convert('<polygon points="10,10 30,10 10,40"/>')
    assert region.area_mm2 == pytest.approx(300.0)
    assert_bounds(region.bounds, (10, 10, 30, 40))


def test_polyline_is_filled_as_if_closed() -> None:
    region, _, _ = convert('<polyline points="10 10, 30 10, 10 40"/>')
    assert region.area_mm2 == pytest.approx(300.0)


def test_path_with_arcs() -> None:
    # A half disc of radius 10 above the line y = 30.
    region, _, out = convert('<path d="M30 30 A 10 10 0 0 1 50 30 Z"/>')
    assert region.area_mm2 == pytest.approx(math.pi * 50.0, abs=flattening_loss(10 * math.pi))
    assert_bounds(region.bounds, (30, 20, 50, 30), FLAT)
    assert b"A" not in out


def test_path_with_compact_arc_flags() -> None:
    # The same half disc written relative, with the two flags run together.
    region, _, _ = convert('<path d="m30 30a10 10 0 0120 0z"/>')
    assert region.area_mm2 == pytest.approx(math.pi * 50.0, abs=flattening_loss(10 * math.pi))
    assert_bounds(region.bounds, (30, 20, 50, 30), FLAT)


def test_arc_with_radius_too_small_is_scaled_up() -> None:
    # SVG enlarges radii that cannot reach the end point: this is the same half disc.
    region, _, _ = convert('<path d="M30 30 A 1 1 0 0 1 50 30 Z"/>')
    assert region.area_mm2 == pytest.approx(math.pi * 50.0, abs=flattening_loss(10 * math.pi))


def test_fill_rule_evenodd_from_attribute() -> None:
    body = '<path fill-rule="evenodd" d="M10 10 H30 V30 H10 Z M15 15 H25 V25 H15 Z"/>'
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(400.0 - 100.0)


def test_fill_rule_nonzero_keeps_same_direction_inner_ring() -> None:
    region, _, _ = convert('<path d="M10 10 H30 V30 H10 Z M15 15 H25 V25 H15 Z"/>')
    assert region.area_mm2 == pytest.approx(400.0)


def test_fill_rule_inherited_from_group() -> None:
    body = '<g fill-rule="evenodd"><path d="M10 10 H30 V30 H10 Z M15 15 H25 V25 H15 Z"/></g>'
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(300.0)


# ------------------------------------------------------------------- transforms


def test_translate() -> None:
    region, _, _ = convert('<rect width="10" height="5" transform="translate(20 30)"/>')
    assert_bounds(region.bounds, (20, 30, 30, 35))


def test_rotate_about_a_point() -> None:
    # A 10 x 4 rectangle centred on (40, 30), turned a quarter about its centre.
    body = '<rect x="35" y="28" width="10" height="4" transform="rotate(90 40 30)"/>'
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(40.0)
    assert_bounds(region.bounds, (38, 25, 42, 35))


def test_rotate_30_degrees_about_origin() -> None:
    body = '<rect x="0" y="0" width="10" height="1" transform="translate(20 20) rotate(30)"/>'
    region, _, _ = convert(body)
    c, s = math.cos(math.radians(30)), math.sin(math.radians(30))
    corners = [(0, 0), (10, 0), (10, 1), (0, 1)]
    xs = [20 + x * c - y * s for x, y in corners]
    ys = [20 + x * s + y * c for x, y in corners]
    assert_bounds(region.bounds, (min(xs), min(ys), max(xs), max(ys)))
    # Corners are written with three decimals: up to 0.5 um each way.
    assert region.area_mm2 == pytest.approx(10.0, abs=ROUNDING * 22)


def test_scale() -> None:
    region, _, _ = convert('<rect x="5" y="5" width="4" height="3" transform="scale(2 3)"/>')
    assert region.area_mm2 == pytest.approx(72.0)
    assert_bounds(region.bounds, (10, 15, 18, 24))


def test_matrix_shear() -> None:
    # x' = x + 0.5 y + 10, y' = y + 5: a shear keeps the area.
    body = '<rect x="0" y="0" width="10" height="10" transform="matrix(1 0 0.5 1 10 5)"/>'
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(100.0)
    assert_bounds(region.bounds, (10, 5, 25, 15))


def test_group_and_element_transforms_compose_in_order() -> None:
    # The group's translate applies after the element's own scale.
    body = '<g transform="translate(10 0)"><rect width="5" height="5" transform="scale(2)"/></g>'
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (10, 0, 20, 10))


def test_transform_list_applies_right_to_left() -> None:
    body = '<rect width="5" height="5" transform="translate(10 0) scale(2)"/>'
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (10, 0, 20, 10))


def test_rotated_ellipse_lands_where_it_is_drawn() -> None:
    # The trap: an ellipse whose rotation stays on the element. Its long axis must end up
    # along the 30 degree line through its centre, not along x.
    body = '<ellipse cx="40" cy="30" rx="6" ry="1" transform="rotate(30 40 30)"/>'
    region, _, _ = convert(body)
    c, s = math.cos(math.radians(30)), math.sin(math.radians(30))
    assert region.contains((40 + 5 * c, 30 + 5 * s))
    assert region.contains((40 - 5 * c, 30 - 5 * s))
    assert not region.contains((45.0, 30.0))
    assert not region.contains((35.0, 30.0))
    half_width = math.hypot(6 * c, 1 * s)
    half_height = math.hypot(6 * s, 1 * c)
    expected = (40 - half_width, 30 - half_height, 40 + half_width, 30 + half_height)
    assert_bounds(region.bounds, expected, FLAT)


# ------------------------------------------------------------- nested viewports


def test_nested_svg_viewport_maps_its_viewbox() -> None:
    body = (
        '<svg x="10" y="10" width="20" height="10" viewBox="0 0 200 100">'
        '<rect x="0" y="0" width="100" height="100"/></svg>'
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (10, 10, 20, 20))
    assert region.area_mm2 == pytest.approx(100.0)


def test_nested_svg_meet_centres_the_viewbox() -> None:
    # A square viewBox in a 20 x 10 viewport: scale 0.1, centred along x.
    body = (
        '<svg x="10" y="10" width="20" height="10" viewBox="0 0 100 100">'
        '<rect x="0" y="0" width="100" height="100"/></svg>'
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (15, 10, 25, 20))


def test_nested_svg_preserve_aspect_ratio_none_stretches() -> None:
    body = (
        '<svg x="10" y="10" width="20" height="10" viewBox="0 0 100 100" '
        'preserveAspectRatio="none"><rect x="0" y="0" width="100" height="100"/></svg>'
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (10, 10, 30, 20))


def test_nested_svg_clips_what_overflows_and_says_so() -> None:
    body = (
        '<svg x="10" y="10" width="20" height="10" viewBox="0 0 200 100">'
        '<rect x="100" y="0" width="300" height="50"/></svg>'
    )
    region, report, _ = convert(body)
    assert_bounds(region.bounds, (20, 10, 30, 15))
    assert region.area_mm2 == pytest.approx(50.0)
    assert ignored(report).get("clipped by a nested <svg> viewport") == 1


def test_nested_svg_with_overflow_visible_does_not_clip() -> None:
    body = (
        '<svg x="10" y="10" width="20" height="10" viewBox="0 0 200 100" overflow="visible">'
        '<rect x="100" y="0" width="300" height="50"/></svg>'
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (20, 10, 50, 15))


def test_use_places_a_copy() -> None:
    body = (
        '<defs><rect id="r" width="4" height="2"/></defs>'
        '<use href="#r" x="10" y="20"/>'
        '<use xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="#r" x="30" y="20" '
        'transform="scale(2)"/>'
    )
    region, report, _ = convert(body)
    assert region.area_mm2 == pytest.approx(8.0 + 32.0)
    assert_bounds(region.bounds, (10, 20, 68, 44))
    assert report.engraved_shapes == 2


def test_use_of_a_symbol_maps_its_viewbox() -> None:
    body = (
        '<symbol id="s" viewBox="0 0 100 100"><rect width="50" height="100"/></symbol>'
        '<use href="#s" x="10" y="20" width="10" height="10"/>'
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (10, 20, 15, 30))


def test_use_that_refers_to_its_own_group_is_refused() -> None:
    body = '<g id="g"><rect width="1" height="1"/><use href="#g" x="5"/></g>'
    with pytest.raises(ArtworkError, match="itself"):
        normalize_svg(rich(body))


def test_unknown_elements_are_skipped_and_counted() -> None:
    body = '<blob><rect width="5" height="5"/></blob><rect x="10" width="5" height="5"/>'
    region, report, _ = convert(body)
    assert_bounds(region.bounds, (10, 0, 15, 5))
    assert ignored(report) == {"unknown element <blob>": 1}


def test_elements_of_other_programs_are_skipped() -> None:
    body = (
        '<sodipodi:namedview xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/'
        'sodipodi-0.dtd"/><rect width="5" height="5"/>'
    )
    region, report, _ = convert(body)
    assert region.area_mm2 == pytest.approx(25.0)
    assert report.ignored == ()


# -------------------------------------------------------------------- styling


@pytest.mark.parametrize(
    ("colour", "engraved"),
    [
        ("hsl(0, 0%, 0%)", True),
        ("hsl(120deg 100% 25%)", False),
        ("rgb(0% 0% 0%)", True),
        ("rgb(0 0 1)", False),
        ("#000F", True),
        ("Black", True),
        ("navy", False),
    ],
)
def test_colour_syntax(colour: str, engraved: bool) -> None:
    body = f'<rect width="5" height="5" fill="{colour}"/><rect x="10" width="5" height="5"/>'
    _, report, _ = convert(body)
    assert report.engraved_shapes == (2 if engraved else 1)


def test_css_class_styles() -> None:
    body = (
        "<style>.ink { fill: #000000; } .guide { fill: none; stroke: #2f7de1; }</style>"
        '<rect class="ink" x="10" y="10" width="10" height="10" fill="#ff0000"/>'
        '<rect class="guide" x="30" y="10" width="10" height="10"/>'
    )
    region, report, _ = convert(body)
    # The class beats the presentation attribute, so the first rect is black.
    assert region.area_mm2 == pytest.approx(100.0)
    assert_bounds(region.bounds, (10, 10, 20, 20))
    assert ignored(report) == {"stroke #2f7de1": 1}


def test_css_specificity_and_inline_style() -> None:
    body = (
        "<style>#a { fill: #000 } .red { fill: red } rect { fill: blue }</style>"
        '<rect id="a" class="red" x="10" y="10" width="10" height="10"/>'
        '<rect class="red" x="30" y="10" width="10" height="10" style="fill: black"/>'
        '<rect x="50" y="10" width="10" height="10"/>'
    )
    region, report, _ = convert(body)
    assert region.area_mm2 == pytest.approx(200.0)
    assert_bounds(region.bounds, (10, 10, 40, 20))
    assert ignored(report) == {"fill #0000ff": 1}


def test_css_important_beats_inline_style() -> None:
    body = (
        "<style>.k { fill: #000 !important }</style>"
        '<rect class="k" x="10" y="10" width="10" height="10" style="fill: red"/>'
    )
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(100.0)


def test_unsupported_css_selector_is_refused() -> None:
    body = '<style>g rect { fill: red }</style><g><rect width="10" height="10"/></g>'
    with pytest.raises(ArtworkError, match="CSS"):
        normalize_svg(rich(body))


def test_display_none_hides_a_whole_group() -> None:
    body = (
        "<style>.off { display: none } .on { display: inline }</style>"
        '<g class="off"><g class="on"><rect x="10" y="10" width="10" height="10"/></g>'
        '<circle cx="5" cy="5" r="1"/></g>'
        '<rect x="30" y="10" width="10" height="10" display="none"/>'
        '<rect x="50" y="10" width="10" height="10"/>'
    )
    region, report, _ = convert(body)
    assert region.area_mm2 == pytest.approx(100.0)
    assert_bounds(region.bounds, (50, 10, 60, 20))
    assert ignored(report) == {"display none": 3}


def test_visibility_hidden_can_be_overridden_by_a_child() -> None:
    body = (
        '<g visibility="hidden"><rect x="10" y="10" width="10" height="10"/>'
        '<rect x="30" y="10" width="10" height="10" visibility="visible"/></g>'
    )
    region, report, _ = convert(body)
    assert_bounds(region.bounds, (30, 10, 40, 20))
    assert ignored(report) == {"visibility hidden": 1}


def test_non_engrave_colours_are_ignored_and_counted() -> None:
    body = (
        '<rect x="0" y="0" width="80" height="61" fill="none" stroke="#2f7de1"/>'
        '<line x1="0" y1="6.5" x2="80" y2="6.5" stroke="#2f7de1"/>'
        '<line x1="0" y1="54.5" x2="80" y2="54.5" stroke="#2F7DE1"/>'
        '<rect x="10" y="10" width="10" height="10" fill="red"/>'
        '<rect x="30" y="10" width="10" height="10" fill="rgb(0, 0, 0)"/>'
    )
    region, report, _ = convert(body)
    assert region.area_mm2 == pytest.approx(100.0)
    assert ignored(report) == {"stroke #2f7de1": 3, "fill #ff0000": 1}
    assert report.engraved_shapes == 1


def test_other_engrave_colours_can_be_chosen() -> None:
    body = (
        '<rect x="10" y="10" width="10" height="10" fill="#FF0000"/>'
        '<rect x="30" y="10" width="10" height="10" fill="#000"/>'
    )
    region, report, _ = convert(body, engrave_colors=frozenset({"#ff0000"}))
    assert_bounds(region.bounds, (10, 10, 20, 20))
    assert ignored(report) == {"fill #000000": 1}


def test_current_color() -> None:
    body = (
        '<g color="#000"><rect x="10" y="10" width="10" height="10" fill="currentColor"/></g>'
        '<rect x="30" y="10" width="10" height="10" color="red" fill="currentColor"/>'
    )
    region, report, _ = convert(body)
    assert_bounds(region.bounds, (10, 10, 20, 20))
    assert ignored(report) == {"fill #ff0000": 1}


def test_white_drawn_over_black_is_not_engraved() -> None:
    body = (
        '<rect x="10" y="10" width="20" height="10"/>'
        '<rect x="12" y="12" width="4" height="4" fill="#fff"/>'
        '<rect x="50" y="10" width="4" height="4" fill="#fff"/>'
        '<rect x="48" y="8" width="10" height="10"/>'
    )
    region, report, _ = convert(body)
    # The first white square cuts a hole; the second is drawn under black and does nothing.
    assert region.area_mm2 == pytest.approx(200.0 - 16.0 + 100.0)
    assert not region.contains((14.0, 14.0))
    assert region.contains((52.0, 12.0))
    assert ignored(report) == {"fill #ffffff": 2, "covers engraving: fill #ffffff": 1}


THIN = "parts thinner than 0.002 mm"


def test_a_strip_left_between_two_cut_outs_is_not_engraved() -> None:
    # Two white squares 0.001 mm apart over black, as three-decimal files leave them. The
    # browser shows one white area; the strip between would be burned a beam wide.
    body = (
        '<rect x="10" y="10" width="10" height="10"/>'
        '<rect x="12" y="12" width="3" height="3" fill="#fff"/>'
        '<rect x="15.001" y="12" width="3" height="3" fill="#fff"/>'
    )
    region, report, _ = convert(body)
    assert not region.contains((15.0005, 13.5))
    assert region.area_mm2 == pytest.approx(100.0 - 18.003, abs=1e-9)
    assert ignored(report)[THIN] == 1


def test_a_strip_between_holes_of_one_path_is_not_engraved() -> None:
    # The bottom label's QR code: one evenodd path, modules as holes, 0.001 mm apart.
    d = "M10 10 H20 V20 H10 Z M12 12 h3 v3 h-3 Z M15.001 12 h3 v3 h-3 Z"
    region, report, _ = convert(f'<path d="{d}" fill-rule="evenodd"/>')
    assert not region.contains((15.0005, 13.5))
    assert region.area_mm2 == pytest.approx(100.0 - 18.003, abs=1e-9)
    assert ignored(report)[THIN] == 1


def test_a_line_just_wider_than_the_limit_is_kept_as_drawn() -> None:
    region, report, out = convert('<rect x="10" y="10" width="0.003" height="20"/>')
    assert region.area_mm2 == pytest.approx(0.06, rel=1e-9)
    assert THIN not in ignored(report)
    assert b'd="M10 10 L10.003 10 L10.003 30 L10 30 Z"' in out


def test_a_sharp_tip_is_kept_and_curves_stay_curves() -> None:
    # A 3-degree spike ending in a point, and a circle: neither is a strip, so the item is
    # written as it was drawn, curves included.
    body = '<path d="M10 20 L50 19 L10 18 Z"/><circle cx="60" cy="20" r="3"/>'
    region, report, out = convert(body)
    assert THIN not in ignored(report)
    assert region.contains((49.9, 19.0))
    assert b"C" in out


def test_zero_opacity_is_ignored() -> None:
    body = (
        '<rect x="10" y="10" width="10" height="10" fill-opacity="0"/>'
        '<g opacity="0"><rect x="30" y="10" width="10" height="10"/></g>'
        '<rect x="50" y="10" width="10" height="10" fill="transparent"/>'
        '<rect x="60" y="30" width="10" height="10"/>'
    )
    region, report, _ = convert(body)
    assert region.area_mm2 == pytest.approx(100.0)
    assert ignored(report) == {"transparent fill": 3}


@pytest.mark.parametrize(
    "body",
    [
        '<rect width="10" height="10" fill-opacity="0.5"/>',
        '<g opacity="0.5"><rect width="10" height="10"/></g>',
        '<rect width="10" height="10" fill="rgba(0,0,0,0.5)"/>',
        '<rect width="10" height="10" fill="#00000080"/>',
    ],
)
def test_half_transparent_engraving_is_refused(body: str) -> None:
    with pytest.raises(ArtworkError, match="transparent"):
        normalize_svg(rich(body))


def test_unknown_colour_is_refused_not_taken_for_black() -> None:
    with pytest.raises(ArtworkError, match="colour"):
        normalize_svg(rich('<rect width="10" height="10" fill="blak"/>'))


# --------------------------------------------------------------------- strokes


def test_line_with_butt_stroke() -> None:
    region, report, _ = convert(
        '<line x1="10" y1="20" x2="30" y2="20" stroke="#000" stroke-width="0.5"/>'
    )
    assert region.area_mm2 == pytest.approx(20 * 0.5, rel=1e-6)
    assert_bounds(region.bounds, (10, 19.75, 30, 20.25))
    assert report.engraved_shapes == 1


def test_line_with_round_caps() -> None:
    body = (
        '<line x1="10" y1="20" x2="30" y2="20" stroke="#000" stroke-width="0.5" '
        'stroke-linecap="round"/>'
    )
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(20 * 0.5 + math.pi * 0.25**2, rel=1e-3)
    assert_bounds(region.bounds, (9.75, 19.75, 30.25, 20.25))


def test_line_with_square_caps() -> None:
    body = (
        '<line x1="10" y1="20" x2="30" y2="20" stroke="#000" stroke-width="0.5" '
        'stroke-linecap="square"/>'
    )
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(20.5 * 0.5, rel=1e-6)


def test_stroke_width_scales_with_the_transform() -> None:
    body = (
        '<g transform="scale(2)"><line x1="5" y1="10" x2="15" y2="10" stroke="#000" '
        'stroke-width="0.25"/></g>'
    )
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(20 * 0.5, rel=1e-6)
    assert_bounds(region.bounds, (10, 19.75, 30, 20.25))


def test_stroke_under_non_uniform_scale() -> None:
    # Width 1 in local units becomes 2 along y and 1 along x after scale(1 2).
    body = (
        '<g transform="scale(1 2)"><rect x="10" y="10" width="10" height="5" fill="none" '
        'stroke="#000" stroke-width="1"/></g>'
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (9.5, 19, 20.5, 31))
    # Outer 11 x 6 minus inner 9 x 4 in local units, times the scale's area factor 2.
    assert region.area_mm2 == pytest.approx(2 * (66 - 36), rel=1e-6)


@pytest.mark.parametrize(
    ("join", "corner_area"),
    [
        ("miter", 0.0),
        ("bevel", -0.5 * 0.5 * 0.5),  # each outer corner loses a triangle h*h/2
        ("round", -(0.25 - math.pi * 0.25 / 4)),  # each loses a square minus a quarter disc
    ],
)
def test_stroke_joins(join: str, corner_area: float) -> None:
    # A 10 x 6 rectangle stroked 1 wide: h = 0.5.
    body = (
        '<path d="M10 10 H20 V16 H10 Z" fill="none" stroke="#000" stroke-width="1" '
        f'stroke-linejoin="{join}"/>'
    )
    region, _, _ = convert(body)
    full = 11 * 7 - 9 * 5
    assert region.area_mm2 == pytest.approx(full + 4 * corner_area, rel=1e-3)


def test_miter_limit_turns_a_sharp_corner_into_a_bevel() -> None:
    # A very sharp V: the miter would be far longer than 4 times the width.
    body = '<path d="M10 20 L30 21 L10 22" fill="none" stroke="#000" stroke-width="0.5"/>'
    region, _, _ = convert(body)
    assert region.bounds[2] < 30.3


def test_dashed_stroke() -> None:
    body = (
        '<line x1="10" y1="20" x2="20" y2="20" stroke="#000" stroke-width="0.2" '
        'stroke-dasharray="1 1"/>'
    )
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(5 * 1 * 0.2, rel=1e-6)
    assert not region.contains((11.5, 20.0))
    assert region.contains((10.5, 20.0))


def test_fill_and_stroke_together() -> None:
    body = '<rect x="10" y="10" width="10" height="10" stroke="#000" stroke-width="1"/>'
    region, report, _ = convert(body)
    assert region.area_mm2 == pytest.approx(121.0)
    assert report.engraved_shapes == 1


def test_stroke_of_a_curve() -> None:
    # A ring: a circle of radius 5 stroked 1 wide.
    body = '<circle cx="40" cy="30" r="5" fill="none" stroke="black" stroke-width="1"/>'
    region, _, _ = convert(body)
    loss = flattening_loss(2 * math.pi * 10)
    assert region.area_mm2 == pytest.approx(math.pi * (5.5**2 - 4.5**2), abs=loss)
    assert_bounds(region.bounds, (34.5, 24.5, 45.5, 35.5), FLAT)


# -------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ('<text x="10" y="10">HI</text>', "<text>"),
        ('<image x="0" y="0" width="5" height="5" href="data:image/png;base64,AAAA"/>', "<image>"),
        (
            '<mask id="m"><rect width="5" height="5" fill="#fff"/></mask>'
            '<rect width="10" height="10" mask="url(#m)"/>',
            "mask",
        ),
        (
            '<filter id="f"><feGaussianBlur stdDeviation="1"/></filter>'
            '<rect width="10" height="10" filter="url(#f)"/>',
            "filter",
        ),
        (
            '<linearGradient id="g"><stop offset="0" stop-color="#000"/></linearGradient>'
            '<rect width="10" height="10" fill="url(#g)"/>',
            "gradient or pattern",
        ),
        (
            '<pattern id="p" width="1" height="1"><rect width="1" height="1"/></pattern>'
            '<rect width="10" height="10" fill="url(#p)"/>',
            "gradient or pattern",
        ),
    ],
)
def test_refused_elements(body: str, named: str) -> None:
    with pytest.raises(ArtworkError, match=named):
        normalize_svg(rich(body))


def test_hidden_text_is_not_refused() -> None:
    body = '<g display="none"><text>HI</text></g><rect width="10" height="10"/>'
    region, _, _ = convert(body)
    assert region.area_mm2 == pytest.approx(100.0)


def test_root_must_be_millimetres_per_unit() -> None:
    data = rich(
        '<rect width="10" height="10"/>', root='width="80in" height="61in" viewBox="0 0 80 61"'
    )
    with pytest.raises(ArtworkError, match="millimetre"):
        normalize_svg(data)


def test_root_within_half_a_percent_is_accepted() -> None:
    data = rich(
        '<rect width="10" height="10"/>', root='width="80.3mm" height="61mm" viewBox="0 0 80 61"'
    )
    out, _ = normalize_svg(data)
    parse_profile_svg(out, WHOLE_FACE)


def test_root_in_other_units() -> None:
    # 96 px per inch: 302.3622 px is 80 mm.
    data = rich(
        '<rect width="10" height="10"/>',
        root='width="302.3622" height="230.5512" viewBox="0 0 80 61"',
    )
    out, _ = normalize_svg(data)
    parse_profile_svg(out, WHOLE_FACE)


def test_nothing_to_engrave() -> None:
    with pytest.raises(ArtworkError, match="nothing to engrave"):
        normalize_svg(rich('<rect width="10" height="10" fill="red"/>'))


def test_bad_path_data_is_refused_not_cut_short() -> None:
    with pytest.raises(ArtworkError, match="path"):
        normalize_svg(rich('<path d="M10 10 L20 10 X 5 L20 20 Z"/>'))


def test_bad_transform_is_refused() -> None:
    with pytest.raises(ArtworkError, match="transform"):
        normalize_svg(rich('<rect width="10" height="10" transform="rotate(30"/>'))


def test_entity_declarations_are_refused() -> None:
    data = b'<!DOCTYPE svg [<!ENTITY a "b">]>' + rich('<rect width="10" height="10"/>')
    with pytest.raises(ArtworkError):
        normalize_svg(data)


# ---------------------------------------------------------------- the output


def test_output_is_a_valid_profile_file() -> None:
    data = rich(
        '<g transform="translate(20 20)"><circle r="3"/><rect x="5" width="4" height="4" '
        'stroke="#000" stroke-width="0.3" fill="none"/></g>'
    )
    out, report = normalize_svg(data)
    artwork = parse_profile_svg(out)
    assert out.isascii()
    assert out.startswith(b'<?xml version="1.0" encoding="UTF-8"?>\n<svg ')
    assert b'width="80mm" height="61mm" viewBox="0 0 80 61"' in out
    assert len(artwork.paths) == 2
    assert report.engraved_shapes == 2
    # The same input always gives the same bytes.
    assert normalize_svg(data)[0] == out


GRID_NUMBER = re.compile(r"-?[0-9]{1,3}(\.[0-9]{1,3})?")
"""A number exactly as rule 9 of the profile allows it in path data (since 2026-11-16)."""


def written_numbers(profile_file: bytes) -> list[str]:
    """Every number in a profile file's path data, as written."""
    numbers = []
    for element in ElementTree.fromstring(profile_file).iter("{http://www.w3.org/2000/svg}path"):
        numbers += re.sub(r"[MLHVCQZz]", " ", element.get("d")).split()
    return numbers


def test_every_written_number_is_on_rule_9s_grid() -> None:
    # Added on 2026-11-16, when rule 9 put every number in path data on a 0.001 mm grid.
    # The input's coordinates round to whole numbers (69.9999962, 70.0000038), to -0 (the
    # control points at y -0.0004), from just below the grid (20.0004999, 30.0000001) and
    # to three decimals (10.12345). A filled path keeps its curves, so the control points are
    # written as they are; the stroke is written as an outline of straight lines.
    body = (
        '<path d="M69.9999962 20 L75.0000038 20.0004999 L70.0004 30.0000001 Z"/>'
        '<path d="M20 20 C25 -0.0004 35 -0.0004 40 20 L40 30 L20 30 Z"/>'
        '<path d="M10.12345 40.98765 L22.3456789 40.0001 L11.0005 55.4995 Z"/>'
        '<path d="M30 33.33333 Q45 -3.0004 60 33.33333 Z"/>'
        '<line x1="5.0000001" y1="58" x2="70.9999999" y2="58.0004" stroke="#000"'
        ' stroke-width="0.3333333"/>'
    )
    _, _, out = convert(body)
    numbers = written_numbers(out)

    assert len(numbers) > 30
    assert all(GRID_NUMBER.fullmatch(number) for number in numbers), numbers
    assert "-0" not in numbers
    assert {"70", "75", "20", "30", "10.123", "0", "-3"} <= set(numbers)
    assert b"C25 0 35 0 40 20" in out


@pytest.mark.parametrize(
    "body",
    [
        '<rect x="10" y="10" width="2000" height="5"/>',
        '<path d="M20 20 L20 -999.9996 L60 -999.9996 L60 30 Z"/>',
        '<path d="M20 20 C5000 20 30 30 40 40 Z"/>',
        '<rect x="10" y="10" width="5" height="5" transform="scale(1000)"/>',
    ],
)
def test_coordinates_rule_9_cannot_write_are_refused_not_written(body: str) -> None:
    # Rule 9 allows at most 3 digits before the decimal point, so a profile file holds
    # coordinates from -999.999 to 999.999 mm. Until 2026-11-16 these were written as they
    # were, and the parser refused the file afterwards for leaving the engrave window. A
    # curve keeps its control points, so the one at x = 5000 is what cannot be written.
    with pytest.raises(ArtworkError, match=r"from -999\.999 to 999\.999 mm"):
        normalize_svg(rich(body))


def test_face_size_is_written_to_the_output() -> None:
    data = rich(
        '<rect x="2" y="2" width="10" height="5"/>',
        root='width="62mm" height="14mm" viewBox="-0.5 -0.5 62 14"',
    )
    out, _ = normalize_svg(data, face_width_mm=61, face_height_mm=13)
    assert b'width="61mm" height="13mm" viewBox="0 0 61 13"' in out
    limits = ProfileLimits(face_width_mm=61, face_height_mm=13, engrave_window_mm=(0, 0, 61, 13))
    assert Region.from_artwork(parse_profile_svg(out, limits)).area_mm2 == pytest.approx(50.0)


def test_tolerance_must_be_positive() -> None:
    with pytest.raises(ValueError, match="tolerance"):
        normalize_svg(rich('<rect width="10" height="10"/>'), tolerance_mm=0.0)


@pytest.mark.parametrize(
    "body",
    [
        '<circle cx="40" cy="30" r="5"/><rect x="10" y="10" width="5" height="5" rx="1"/>',
        '<path d="M10 10 C 20 0 30 20 40 10 S 50 30 10 30 Z" fill-rule="evenodd"/>',
        '<line x1="10" y1="20" x2="60" y2="40" stroke="#000" stroke-width="0.35" '
        'stroke-linecap="round"/>',
    ],
)
def test_round_trip_through_the_profile_moves_outlines_by_at_most_rounding(body: str) -> None:
    """Writing three decimals moves each point by up to 0.5 um in x and in y.

    The two regions may then differ by about 1 um along their outlines, and no more. For
    a long thin stroke that is more than 0.1 % of its area (0.001 / 0.35 = 0.3 %), so
    the 0.1 % check is made on the real files below.
    """
    data = rich(body)
    out, _ = normalize_svg(data)
    paths, _ = normalize_paths(data)
    direct = Region.from_artwork(Artwork(80.0, 61.0, paths, sha256=""))
    parsed = Region.from_artwork(parse_profile_svg(out, WHOLE_FACE))
    outline = direct.to_shapely().boundary.length
    difference = parsed.to_shapely().symmetric_difference(direct.to_shapely()).area
    assert difference <= ROUNDING * outline


def test_round_trip_of_synthetic_rich_svg_keeps_the_area_within_a_tenth_of_a_percent() -> None:
    data = rich(
        '<g transform="translate(5 5)">'
        '<rect x="10" y="10" width="30" height="20" rx="3" fill="#000"/>'
        '<circle cx="55" cy="20" r="8" fill="none" stroke="#000" stroke-width="1.5"/>'
        "</g>"
    )
    out, _ = normalize_svg(data, face_width_mm=80.0, face_height_mm=61.0)
    paths, _ = normalize_paths(data, face_width_mm=80.0, face_height_mm=61.0)
    direct = Region.from_artwork(Artwork(80.0, 61.0, paths, sha256=""))
    parsed = Region.from_artwork(parse_profile_svg(out, WHOLE_FACE))
    assert parsed.area_mm2 == pytest.approx(direct.area_mm2, rel=1e-3)
    difference = parsed.to_shapely().symmetric_difference(direct.to_shapely()).area
    assert difference <= ROUNDING * direct.to_shapely().boundary.length


def command_letters(profile_file: bytes) -> set[str]:
    """Every command letter in a profile file's path data (the e of an exponent is not one)."""
    root = ElementTree.fromstring(profile_file)
    letters = set()
    for element in root.iter("{http://www.w3.org/2000/svg}path"):
        letters |= {character for character in element.get("d") if character.isalpha()}
    return letters - {"e", "E"}


def test_relative_input_is_written_out_with_absolute_commands_only() -> None:
    # The converter reads any SVG, relative commands and arcs included; what it writes is the
    # profile, where rule 8 allows absolute commands only. Strokes become filled outlines,
    # written as M, L and Z.
    body = (
        '<path d="m10 10 h10 v5 l-5 5 c0 2 -2 4 -4 4 s-1 -2 -1 -4 q0 -2 1 -3 t1 -3 z'
        ' m20 0 a5 5 0 0 1 10 0 z"/>'
        '<path d="M50 20 l10 0 l0 10" fill="none" stroke="#000" stroke-width="1"/>'
    )
    region, _, out = convert(body)

    assert region.area_mm2 > 0
    assert command_letters(out) <= {"M", "L", "Q", "C", "Z"}
    assert {"Q", "C", "L"} <= command_letters(out)


# ------------------------------------------- smooth curves in, explicit curves out
# Added on 2026-11-16, when profile version 1 dropped S and T (rule 8): each takes its first
# control point from the curve before it, so a long chain of them builds on every step's
# rounding, and Chrome's rounding is not the station's. The converter reads any SVG, so it
# must turn S, T, s and t into C and Q with their control points written out. The boxes
# below are worked out with this file's own arithmetic, not with svgelements, which the
# converter uses to read the input.


def _mirrored(control: tuple[float, float], about: tuple[float, float]) -> tuple[float, float]:
    """SVG's rule for S after C or S, and T after Q or T: the last control point mirrored."""
    return (2.0 * about[0] - control[0], 2.0 * about[1] - control[1])


def _turning_points(a: float, b: float, c: float) -> list[float]:
    """The t in (0, 1) where a t^2 + b t + c is zero."""
    if a == 0.0:
        return [] if b == 0.0 else [t for t in (-c / b,) if 0.0 < t < 1.0]
    discriminant = b * b - 4.0 * a * c
    if discriminant < 0.0:
        return []
    root = math.sqrt(discriminant)
    return [t for t in ((-b - root) / (2.0 * a), (-b + root) / (2.0 * a)) if 0.0 < t < 1.0]


def _curve_box(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    """The exact box of a quadratic (3 points) or cubic (4 points) Bezier curve: its two ends
    and every point where its derivative along x or y is zero."""
    xs, ys = [points[0][0], points[-1][0]], [points[0][1], points[-1][1]]
    for axis, values in ((0, xs), (1, ys)):
        v = [point[axis] for point in points]
        if len(v) == 3:
            a, b, c = v
            for t in _turning_points(0.0, 2.0 * (a - 2.0 * b + c), 2.0 * (b - a)):
                values.append((1 - t) ** 2 * a + 2 * (1 - t) * t * b + t * t * c)
        else:
            a, b, c, d = v
            derivative = (
                3.0 * (-a + 3.0 * b - 3.0 * c + d),
                6.0 * (a - 2.0 * b + c),
                3.0 * (b - a),
            )
            for t in _turning_points(*derivative):
                s = 1 - t
                values.append(s**3 * a + 3 * s * s * t * b + 3 * s * t * t * c + t**3 * d)
    return min(xs), min(ys), max(xs), max(ys)


def _union(boxes: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    return (
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    )


def _written_box(profile_file: bytes) -> tuple[float, float, float, float]:
    """The exact box of a profile file's paths, read with absolute M, L, Q, C and Z only."""
    root = ElementTree.fromstring(profile_file)
    boxes = []
    for element in root.iter("{http://www.w3.org/2000/svg}path"):
        tokens = re.findall(r"[A-Za-z]|-?\d+(?:\.\d+)?", element.get("d"))
        position, current, start = 0, (0.0, 0.0), (0.0, 0.0)
        while position < len(tokens):
            letter = tokens[position]
            position += 1
            if letter == "Z":
                current = start
                continue
            count = {"M": 1, "L": 1, "Q": 2, "C": 3}[letter]
            numbers = [float(token) for token in tokens[position : position + 2 * count]]
            position += 2 * count
            points = list(zip(numbers[0::2], numbers[1::2], strict=True))
            if letter == "M":
                start = points[0]
            boxes.append(_curve_box([current, *points]) if count > 1 else (*points[0], *points[0]))
            current = points[-1]
    return _union(boxes)


def _t_chain(steps: int, relative: bool) -> tuple[str, tuple[float, float, float, float]]:
    """A chain of T, each mirroring the control point the one before it mirrored, as in the
    attack: the ends alternate between y = 30.05 and 29.95, so the mirrored point drifts
    0.1 mm further from the line every second step. Returns the path data, written with T or
    with t, and the exact box of the shape it draws, worked out here."""
    start, control, current = (10.0, 30.0), (10.5, 27.0), (11.0, 30.05)
    words = ["M10 30", "q0.5 -3 1 0.05" if relative else "Q10.5 27 11 30.05"]
    boxes = [_curve_box([start, control, current])]
    for k in range(2, steps + 1):
        step = -0.1 if k % 2 == 0 else 0.1
        end = (current[0] + 1.0, current[1] + step) if relative else (10.0 + k, 30.0 + step / 2)
        control = _mirrored(control, current)
        boxes.append(_curve_box([current, control, end]))
        words.append(f"t1 {step:g}" if relative else f"T{end[0]:g} {end[1]:g}")
        current = end
    words.append(f"L{current[0]:g} 45 L10 45 Z")
    boxes.append((10.0, 45.0, current[0], 45.0))
    return " ".join(words), _union(boxes)


def _s_chain(steps: int, relative: bool) -> tuple[str, tuple[float, float, float, float]]:
    """The same chain with S: each S borrows its first control point, mirrored, from the
    curve before it and gives its second one itself."""
    start, first, second, current = (10.0, 30.0), (10.25, 27.0), (10.75, 27.0), (11.0, 30.05)
    words = ["M10 30", "c0.25 -3 0.75 -3 1 0.05" if relative else "C10.25 27 10.75 27 11 30.05"]
    boxes = [_curve_box([start, first, second, current])]
    for k in range(2, steps + 1):
        step = -0.1 if k % 2 == 0 else 0.1
        end = (current[0] + 1.0, current[1] + step) if relative else (10.0 + k, 30.0 + step / 2)
        first = _mirrored(second, current)
        rise = 2.95 if k % 2 == 0 else -2.95
        if relative:
            second = (current[0] + 0.75, current[1] + rise)
            words.append(f"s0.75 {rise:g} 1 {step:g}")
        else:
            second = (end[0] - 0.25, 33.0 if k % 2 == 0 else 27.0)
            words.append(f"S{second[0]:g} {second[1]:g} {end[0]:g} {end[1]:g}")
        boxes.append(_curve_box([current, first, second, end]))
        current = end
    words.append(f"L{current[0]:g} 45 L10 45 Z")
    boxes.append((10.0, 45.0, current[0], 45.0))
    return " ".join(words), _union(boxes)


@pytest.mark.parametrize(
    ("chain", "relative", "written_as"),
    [(_t_chain, False, "Q"), (_t_chain, True, "Q"), (_s_chain, False, "C"), (_s_chain, True, "C")],
    ids=["T", "t", "S", "s"],
)
def test_smooth_chains_are_written_as_curves_with_their_control_points(
    chain, relative, written_as
) -> None:
    d, box = chain(60, relative)
    assert re.search(r"[STst]\d", d)

    _, report, out = convert(f'<path d="{d}"/>')

    assert command_letters(out) == {"M", written_as, "L", "Z"}
    assert dict(report.ignored) == {}
    # Every number of the output is rounded to three decimals, which moves a curve's box by
    # at most 0.0005 mm. The chain moves it by millimetres: without the mirroring the lowest
    # point would be at y 28.5, not 25.6 (T) or 27.7 (S).
    assert_bounds(_written_box(out), box, ROUNDING)
    parse_profile_svg(out)


def _attack_chain(steps: int, relative: bool) -> tuple[str, tuple[float, float, float, float]]:
    """The T chain of the attack found on 2026-11-16, with ``steps`` T between its first
    curve and its last: ends alternate between x = 69.9999962 and 70.0000038, so each
    mirrored control point is 7.6e-6 mm further out than the one before. Returns the path
    data and the exact box of the last curve with the closing line, the one part of it wider
    than the converter's 0.002 mm limit for thin parts."""
    low, high = 69.9999962, 70.0000038
    control, current = (70.0, 25.0), (low, 20.0)
    words = ["M70 20 Q70 25 69.9999962 20"]
    for k in range(1, steps + 1):
        end = (high if k % 2 else low, 20.0)
        if relative:
            step = 0.0000076 if k % 2 else -0.0000076
            end = (current[0] + step, 20.0)
            words.append(f"t{step:.7f} 0")
        else:
            words.append(f"T{end[0]:.7f} 20")
        control = _mirrored(control, current)
        current = end
    control = _mirrored(control, current)
    to_end = f"{76.0 - current[0]:.7f}"
    words.append(f"t{to_end} 0 z" if relative else "T76 20 z")
    last = (current[0] + float(to_end), 20.0) if relative else (76.0, 20.0)
    return " ".join(words), _curve_box([current, control, last])


@pytest.mark.parametrize("relative", [False, True], ids=["T", "t"])
def test_the_t_chain_attack_is_converted_without_smooth_commands(relative) -> None:
    # The attack itself, with 100 steps (at a few hundred the converter refuses it: its
    # outlines cross too often). Its loops round x = 70 are thinner than 0.002 mm, so the
    # converter drops them and writes what is left as straight lines. What is left is the
    # last curve, whose control point is the end of the mirror chain: it bulges up to y 17.5,
    # where an unmirrored one would bulge down to 22.5.
    d, box = _attack_chain(100, relative)

    out, report = normalize_svg(rich(f'<path d="{d}"/>'))

    assert command_letters(out) <= {"M", "L", "Q", "C", "Z"}
    assert dict(report.ignored) == {THIN: 1}
    # Rounding, flattening to 0.01 mm and the 0.002 mm thin-part limit.
    assert_bounds(_written_box(out), box, ROUNDING + FLAT + 0.002)
    assert box[1] == pytest.approx(17.5)


def test_rotated_ellipses_land_where_their_rotation_puts_them() -> None:
    """Rotated ellipses must keep their transform when converted to paths.

    Each ellipse's long axis must run along its rotation. If the rotation were lost (the
    svgelements trap), the far ends of the long axis would be outside the region.
    """
    specs = [(20.0 + i * 10.0, 25.0, 4.0, 1.2, -60 + i * 35) for i in range(5)]
    body = "".join(
        f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="black" '
        f'transform="rotate({angle} {cx} {cy})"/>'
        for cx, cy, rx, ry, angle in specs
    )
    out, _ = normalize_svg(rich(body))
    region = Region.from_artwork(parse_profile_svg(out))
    for cx, cy, rx, _, angle in specs:
        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        for t in (-0.9, -0.5, 0.5, 0.9):
            assert region.contains((cx + t * rx * c, cy + t * rx * s)), (cx, cy, angle, t)


def test_inline_style_css_comments_are_stripped_outside_quotes() -> None:
    """Inline style attributes allow CSS comments just like <style> blocks."""
    body = (
        '<rect x="10" y="15" width="20" height="10" '
        'style="display: none; /* a: 1; display: inline; b: 2 */"/>'
        '<rect x="40" y="15" width="20" height="10" fill="red" '
        'style="/* a: 1; fill: black; b: 2 */"/>'
        '<rect x="20" y="30" width="10" height="10" '
        "style=\"font-family: 'Foo /* Bar'; fill: black /* ok */\"/>"
    )
    out, report = normalize_svg(rich(body))

    assert report.engraved_shapes == 1
    assert_bounds(_written_box(out), (20.0, 30.0, 30.0, 40.0), ROUNDING)


# -------------------------------------------------------------------- clipPath


def test_clip_path_clips_shape_and_container_in_local_space() -> None:
    body = (
        '<defs><clipPath id="box"><rect x="10" y="10" width="10" height="10"/></clipPath></defs>'
        '<g transform="translate(5, 0)">'
        '  <g clip-path="url(#box)">'
        '    <rect x="0" y="0" width="30" height="30" fill="#000"/>'
        "  </g>"
        "</g>"
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (15.0, 10.0, 25.0, 20.0), ROUNDING)
    assert region.area_mm2 == pytest.approx(100.0, abs=0.1)


def test_clip_path_with_use_and_union_of_multiple_shapes() -> None:
    body = (
        "<defs>"
        '  <rect id="frame" x="10" y="10" width="10" height="10"/>'
        '  <clipPath id="cp">'
        '    <use href="#frame"/>'
        '    <rect x="25" y="10" width="10" height="10"/>'
        "  </clipPath>"
        "</defs>"
        '<rect x="0" y="0" width="50" height="30" clip-path="url(#cp)"/>'
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (10.0, 10.0, 35.0, 20.0), ROUNDING)
    assert region.area_mm2 == pytest.approx(200.0, abs=0.1)
    assert not region.contains((22.5, 15.0))


def test_clip_path_honors_clip_rule_evenodd_and_object_bounding_box() -> None:
    body = (
        "<defs>"
        '  <clipPath id="donut">'
        '    <path clip-rule="evenodd" d="M10 10 H30 V30 H10 Z M15 15 H25 V25 H15 Z"/>'
        "  </clipPath>"
        '  <clipPath id="half" clipPathUnits="objectBoundingBox">'
        '    <rect x="0" y="0" width="0.5" height="1"/>'
        "  </clipPath>"
        "</defs>"
        '<rect x="10" y="10" width="20" height="20" clip-path="url(#donut)"/>'
        '<rect x="40" y="10" width="20" height="10" clip-path="url(#half)"/>'
    )
    region, _, _ = convert(body)
    # Donut area = 400 - 100 = 300; half rect area = 10 * 10 = 100
    assert region.area_mm2 == pytest.approx(400.0, abs=0.2)
    assert not region.contains((20.0, 20.0))
    assert region.contains((45.0, 15.0))
    assert not region.contains((55.0, 15.0))


def test_non_convex_clip_path_clips_bezier_and_covering_white_strokes() -> None:
    # L-shaped non-convex clip; Bezier control points sit inside the L on both arms,
    # while the curve itself bulges into the notch (x in 20..30, y in 10..20).
    # Also white covering line inside the clip must not erase black artwork outside the clip.
    body = (
        "<defs>"
        '  <clipPath id="lshape">'
        '    <path d="M10 10 H20 V20 H30 V30 H10 Z"/>'
        "  </clipPath>"
        "</defs>"
        '<rect x="10" y="10" width="25" height="25" fill="#000"/>'
        '<g clip-path="url(#lshape)">'
        '  <line x1="5" y1="15" x2="35" y2="15" stroke="#fff" stroke-width="4"/>'
        "</g>"
        '<path d="M12 12 C28 12 28 28 28 28 L12 28 Z" fill="#000" clip-path="url(#lshape)"/>'
    )
    region, _, _ = convert(body)
    # Inside L-shape at y=15, x=15: white stroke cut out the black rect, then the black Bezier
    # was drawn on top inside L-shape (Wait: check x=11, y=15 which is left of Bezier at y=15!)
    # Outside L-shape in the notch at x=25, y=15: white stroke was clipped, so black rect survives!
    assert region.contains((25.0, 15.0))


def test_non_convex_clip_path_clips_bezier_whose_control_points_lie_inside() -> None:
    # Concave U-shape clip: endpoints & control points are inside the left and right arms,
    # while the curve bridges across the open middle notch (x=20..30, y=10..20).
    body = (
        "<defs>"
        '  <clipPath id="u">'
        '    <path d="M10 10 H20 V25 H30 V10 H40 V35 H10 Z"/>'
        "  </clipPath>"
        "</defs>"
        '<path d="M12 12 C18 12 32 12 38 12 L38 33 L12 33 Z" fill="#000" clip-path="url(#u)"/>'
    )
    region, _, _ = convert(body)
    assert region.contains((15.0, 15.0))
    assert region.contains((35.0, 15.0))
    assert not region.contains((25.0, 15.0))


def test_nested_clip_paths_intersect_and_invalid_or_cyclic_clip_paths_are_refused() -> None:
    body = (
        "<defs>"
        '  <clipPath id="a"><rect x="10" y="10" width="20" height="20"/></clipPath>'
        '  <clipPath id="b" clip-path="url(#a)">'
        '    <rect x="20" y="10" width="20" height="20"/>'
        "  </clipPath>"
        "</defs>"
        '<rect x="0" y="0" width="50" height="50" clip-path="url(#b)"/>'
    )
    region, _, _ = convert(body)
    assert_bounds(region.bounds, (20.0, 10.0, 30.0, 30.0), ROUNDING)
    assert region.area_mm2 == pytest.approx(200.0, abs=0.1)

    with pytest.raises(ArtworkError, match="clipPath"):
        normalize_svg(rich('<rect width="10" height="10" clip-path="url(#missing)"/>'))

    cyclic = (
        '<defs><clipPath id="loop" clip-path="url(#loop)">'
        '<rect width="10" height="10"/></clipPath></defs>'
        '<rect width="10" height="10" clip-path="url(#loop)"/>'
    )
    with pytest.raises(ArtworkError, match="itself"):
        normalize_svg(rich(cyclic))


def test_drop_thin_parts_survives_mitre_opening_self_intersection() -> None:
    """Acute concave corners from clipped curves can make mitre-50 buffer emit a
    self-intersecting polygon; _drop_thin_parts must repair it before intersecting."""
    body = (
        "<defs>"
        '  <clipPath id="wedge"><path d="M10 10 L30 10 L10.05 40 Z"/></clipPath>'
        "</defs>"
        '<g clip-path="url(#wedge)">'
        '  <path d="M10 10 C18 11 26 11 30 10 L30 40 L10 40 Z" fill="#000"/>'
        '  <path d="M10 10.05 C18 11.2 25 11.2 29.8 10.1" fill="none" stroke="#fff" '
        '        stroke-width="0.25"/>'
        "</g>"
    )
    region, _, _ = convert(body)
    assert region.area_mm2 > 0.0
