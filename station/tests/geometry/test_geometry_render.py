"""Rasterizing regions and hatch lines, and the screen preview."""

from __future__ import annotations

import math

import numpy as np
import pytest

from laserstation.geometry import Region, hatch
from laserstation.geometry.render import render_preview, render_region, render_segments


def square(x: float, y: float, size: float) -> list[tuple[float, float]]:
    return [(x, y), (x + size, y), (x + size, y + size), (x, y + size)]


def pixels(image) -> np.ndarray:
    return np.asarray(image, dtype=np.uint8)


def test_region_is_drawn_at_pixel_centres() -> None:
    region = Region.from_polygons([[square(5.0, 5.0, 10.0)]])
    image = render_region(region, 10.0, (30.0, 20.0))
    assert image.mode == "L"
    assert image.size == (300, 200)
    a = pixels(image)
    assert set(np.unique(a)) == {0, 255}
    assert np.count_nonzero(a) == 100 * 100
    rows, cols = np.nonzero(a)
    assert (rows.min(), rows.max(), cols.min(), cols.max()) == (50, 149, 50, 149)


def test_holes_and_islands() -> None:
    outer = [square(2.0, 2.0, 16.0), square(6.0, 6.0, 8.0)]
    island = [square(8.0, 8.0, 4.0)]
    region = Region.from_polygons([outer, island])
    a = pixels(render_region(region, 10.0, (20.0, 20.0)))
    assert np.count_nonzero(a) == 160 * 160 - 80 * 80 + 40 * 40
    assert a[70, 70] == 0  # in the hole
    assert a[100, 100] == 255  # on the island
    assert a[30, 30] == 255


def test_pixel_centre_rule_for_a_shape_off_the_grid() -> None:
    # 0.26 to 0.74 mm at 10 px/mm covers the centres 0.35, 0.45, 0.55, 0.65.
    region = Region.from_polygons([[[(0.26, 0.26), (0.74, 0.26), (0.74, 0.74), (0.26, 0.74)]]])
    a = pixels(render_region(region, 10.0, (1.0, 1.0)))
    assert np.count_nonzero(a) == 16
    assert a[3:7, 3:7].all()


def test_circle_area_matches() -> None:
    centre = (10.0, 10.0)
    ring = [
        (centre[0] + 5 * math.cos(t), centre[1] + 5 * math.sin(t))
        for t in np.linspace(0, 2 * math.pi, 720, endpoint=False)
    ]
    region = Region.from_polygons([[ring]])
    a = pixels(render_region(region, 20.0, (20.0, 20.0)))
    assert np.count_nonzero(a) / 400.0 == pytest.approx(region.area_mm2, rel=2e-3)


def test_empty_region_draws_nothing() -> None:
    a = pixels(render_region(Region.from_polygons([]), 10.0, (5.0, 5.0)))
    assert a.shape == (50, 50)
    assert not a.any()


def test_shapes_outside_the_image_are_cut_off() -> None:
    region = Region.from_polygons([[square(-5.0, -5.0, 10.0)]])
    a = pixels(render_region(region, 10.0, (10.0, 10.0)))
    assert np.count_nonzero(a) == 50 * 50


def test_horizontal_segment() -> None:
    image = render_segments([((1.0, 1.0), (5.0, 1.0))], 0.2, 10.0, (10.0, 5.0))
    assert image.mode == "L"
    assert image.size == (100, 50)
    a = pixels(image)
    assert np.count_nonzero(a) == 40 * 2
    rows, cols = np.nonzero(a)
    assert (rows.min(), rows.max(), cols.min(), cols.max()) == (9, 10, 10, 49)


def test_diagonal_segment_area() -> None:
    segment = ((1.0, 1.0), (9.0, 7.0))
    a = pixels(render_segments([segment], 0.5, 40.0, (10.0, 8.0)))
    assert np.count_nonzero(a) / 1600.0 == pytest.approx(10.0 * 0.5, rel=1e-2)


def test_overlapping_segments_do_not_cancel() -> None:
    segments = [((1.0, 1.0), (5.0, 1.0)), ((5.0, 1.0), (1.0, 1.0)), ((3.0, 0.0), (3.0, 2.0))]
    a = pixels(render_segments(segments, 0.2, 10.0, (10.0, 5.0)))
    assert a[10, 15] == 255
    assert a[10, 30] == 255  # where the lines cross
    assert a[5, 30] == 255


def test_hatch_lines_tile_the_region() -> None:
    region = Region.from_polygons([[square(2.0, 3.0, 10.0)]])
    lines = hatch(region, 0.05)
    filled = pixels(render_segments(lines, 0.05, 20.0, (15.0, 15.0)))
    solid = pixels(render_region(region, 20.0, (15.0, 15.0)))
    assert np.array_equal(filled, solid)


def test_bad_arguments() -> None:
    region = Region.from_polygons([[square(0.0, 0.0, 1.0)]])
    with pytest.raises(ValueError, match="pixels per millimetre"):
        render_region(region, 0.0, (1.0, 1.0))
    with pytest.raises(ValueError, match="size"):
        render_region(region, 10.0, (0.0, 1.0))
    with pytest.raises(ValueError, match="line width"):
        render_segments([], -1.0, 10.0, (1.0, 1.0))
    with pytest.raises(ValueError, match="pixels"):
        render_region(region, 1e6, (1000.0, 1000.0))


def test_preview() -> None:
    region = Region.from_polygons([[square(30.0, 20.0, 20.0)]])
    face = (200, 160, 60)
    mark = (90, 70, 30)
    image = render_preview(region, face_rgb=face, mark_rgb=mark, size_px=(320, 244))
    assert image.mode == "RGB"
    assert image.size == (320, 244)
    # 80 x 61 mm fills 320 x 244 px at 4 px/mm.
    assert image.getpixel((160, 120)) == mark
    assert image.getpixel((40, 120)) == face
    # The face's corners are rounded: the very corner pixel is background.
    assert image.getpixel((0, 0)) != face
    assert image.getpixel((0, 0)) == (0, 0, 0)


def test_preview_keeps_the_face_in_proportion() -> None:
    region = Region.from_polygons([[square(30.0, 20.0, 20.0)]])
    image = render_preview(region, face_rgb=(255, 255, 255), mark_rgb=(0, 0, 0), size_px=(400, 400))
    a = pixels(image)[:, :, 0]
    rows = np.nonzero(a[:, 200])[0]
    # 80 mm wide at 5 px/mm is 400 px; 61 mm tall is 305 px, centred.
    assert rows.min() == pytest.approx(47, abs=1)
    assert rows.max() == pytest.approx(352, abs=1)


def test_preview_validates_supersampled_pixel_budget_and_types() -> None:
    region = Region.from_polygons([[square(30.0, 20.0, 20.0)]])
    # 5000 x 5000 = 25M <= MAX_PIXELS (64M), but 4x supersampled is 400M > MAX_PIXELS.
    with pytest.raises(ValueError, match="preview size"):
        render_preview(region, face_rgb=(0, 0, 0), mark_rgb=(255, 255, 255), size_px=(5000, 5000))
    with pytest.raises(ValueError, match="preview size"):
        render_preview(
            region,
            face_rgb=(0, 0, 0),
            mark_rgb=(255, 255, 255),
            size_px=(True, 100),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="face size"):
        render_preview(
            region,
            face_rgb=(0, 0, 0),
            mark_rgb=(255, 255, 255),
            size_px=(100, 100),
            face_size_mm=(math.nan, 61.0),
        )
