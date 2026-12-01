"""Draw regions and hatch lines as images: for tests, for checks, and for the screen.

``render_region`` and ``render_segments`` are exact at pixel centres: a pixel is set when
its centre is inside the shape, with no anti-aliasing. That makes them good for
comparing geometry: at 20 px/mm a pixel is 0.05 mm, and the only error is where an edge
falls between two pixel centres. The pixel in column i, row j has its centre at
((i + 0.5) / px_per_mm, (j + 0.5) / px_per_mm) millimetres in FACE coordinates.

A centre that lies exactly on an edge counts as inside on the left and top edges of a
shape and outside on its right and bottom edges, so shapes that share an edge never both
claim, or both leave out, a pixel.

``render_preview`` is for people: anti-aliased, with the face drawn in the blank's
colour and rounded corners.

Pillow is imported inside the functions, so the rest of the geometry package works
without it.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

import numpy as np

from laserstation.geometry.hatch import Segment
from laserstation.geometry.region import Region
from laserstation.model import Point

if TYPE_CHECKING:
    from PIL import Image

MAX_PIXELS = 64_000_000
"""The largest image any of these functions makes."""

FACE_CORNER_RADIUS_MM = 3.0
"""Corner radius of the face in the preview. A guess for looks only: no drawing of the
enclosure gives it, and nothing is measured from the preview."""

PREVIEW_SUPERSAMPLING = 4
"""The preview is drawn this many times larger and scaled down, to smooth its edges."""


def render_region(region: Region, px_per_mm: float, size_mm: tuple[float, float]) -> Image.Image:
    """The region as a mode "L" image, 255 where engraved and 0 elsewhere.

    The image covers FACE (0, 0) to ``size_mm`` and is ``round(size_mm * px_per_mm)``
    pixels. Raises ValueError for a scale or size that is not positive and finite, or an
    image of more than MAX_PIXELS pixels.
    """
    width, height = _image_size(px_per_mm, size_mm)
    edges = _ring_edges(region.contours(), px_per_mm, (0.0, 0.0))
    return _to_image(_fill(edges, width, height, nonzero=False))


def render_segments(
    segments: Sequence[Segment],
    line_width_mm: float,
    px_per_mm: float,
    size_mm: tuple[float, float],
) -> Image.Image:
    """Hatch lines drawn as bars ``line_width_mm`` wide with square-cut ends.

    Each segment becomes the rectangle it would sweep: as long as the segment, centred on
    it. Bars that overlap are simply both drawn. Segments of no length draw nothing.
    Raises ValueError as ``render_region`` does, and for a line width that is not a
    positive finite number.
    """
    if not (math.isfinite(line_width_mm) and line_width_mm > 0.0):
        raise ValueError("the line width must be a positive, finite number of millimetres")
    width, height = _image_size(px_per_mm, size_mm)
    bars = list(_bars(segments, line_width_mm / 2.0))
    edges = _ring_edges(bars, px_per_mm, (0.0, 0.0))
    return _to_image(_fill(edges, width, height, nonzero=True))


def render_preview(
    region: Region,
    *,
    face_rgb: tuple[int, int, int],
    mark_rgb: tuple[int, int, int],
    size_px: tuple[int, int],
    face_size_mm: tuple[float, float] = (80.0, 61.0),
) -> Image.Image:
    """The face in the blank's colour with the engraving on it, for the screen.

    The face is scaled to fit ``size_px`` and centred, with rounded corners. Everything
    outside the face is black. Returns a mode "RGB" image of exactly ``size_px``.
    """
    from PIL import Image  # noqa: PLC0415 - Pillow only where it is needed

    out_width, out_height = size_px
    if (
        type(out_width) is not int
        or type(out_height) is not int
        or out_width <= 0
        or out_height <= 0
    ):
        raise ValueError("the preview size must be a positive number of pixels, not too large")
    k = PREVIEW_SUPERSAMPLING
    width, height = out_width * k, out_height * k
    if width * height > MAX_PIXELS:
        raise ValueError("the preview size must be a positive number of pixels, not too large")
    face_width, face_height = face_size_mm
    if not (
        math.isfinite(face_width)
        and math.isfinite(face_height)
        and face_width > 0
        and face_height > 0
    ):
        raise ValueError("the face size must be positive")
    scale = min(width / face_width, height / face_height)
    offset = ((width - face_width * scale) / 2.0, (height - face_height * scale) / 2.0)

    face_ring = _rounded_rectangle(face_width, face_height, FACE_CORNER_RADIUS_MM)
    face = _fill(_ring_edges([face_ring], scale, offset), width, height, nonzero=False)
    mark = _fill(_ring_edges(region.contours(), scale, offset), width, height, nonzero=False)
    mark &= face

    def coverage(mask: np.ndarray) -> np.ndarray:
        blocks = mask.reshape(out_height, k, out_width, k).mean(axis=(1, 3))
        return blocks[:, :, None]

    face_share = coverage(face)
    mark_share = coverage(mark)
    face_colour = np.array(face_rgb, dtype=float)
    mark_colour = np.array(mark_rgb, dtype=float)
    picture = face_share * face_colour + mark_share * (mark_colour - face_colour)
    picture = np.clip(np.rint(picture), 0, 255).astype(np.uint8)
    return Image.fromarray(picture, mode="RGB")


# ---------------------------------------------------------------- rasterizing


def _image_size(px_per_mm: float, size_mm: tuple[float, float]) -> tuple[int, int]:
    if not (math.isfinite(px_per_mm) and px_per_mm > 0.0):
        raise ValueError("the pixels per millimetre must be a positive, finite number")
    width_mm, height_mm = size_mm
    if not (
        math.isfinite(width_mm) and math.isfinite(height_mm) and width_mm > 0 and height_mm > 0
    ):
        raise ValueError("the image size must be positive and finite")
    width, height = round(width_mm * px_per_mm), round(height_mm * px_per_mm)
    if width < 1 or height < 1 or width * height > MAX_PIXELS:
        raise ValueError(f"the image must have between 1 and {MAX_PIXELS:,} pixels")
    return width, height


def _ring_edges(
    rings: Iterable[Sequence[Point]], scale: float, offset: tuple[float, float]
) -> np.ndarray:
    """Every edge of every closed ring, in pixel units, as rows (x1, y1, x2, y2)."""
    pieces = []
    for ring in rings:
        if len(ring) < 2:
            continue
        points = np.asarray(ring, dtype=float) * scale + np.asarray(offset, dtype=float)
        pieces.append(np.hstack([points, np.roll(points, -1, axis=0)]))
    if not pieces:
        return np.zeros((0, 4))
    return np.vstack(pieces)


def _fill(edges: np.ndarray, width: int, height: int, *, nonzero: bool) -> np.ndarray:
    """A boolean image: True where the pixel centre is inside the rings.

    Scanlines through the pixel centres: every edge that crosses a scanline is found at
    once with numpy, the crossings of each row are sorted, and the stretches between
    them that the fill rule fills are marked with a running sum.
    """
    if len(edges) == 0:
        return np.zeros((height, width), dtype=bool)
    x1, y1, x2, y2 = edges.T
    upward = y2 > y1
    low = np.where(upward, y1, y2)
    high = np.where(upward, y2, y1)
    # Rows whose centre y = j + 0.5 satisfies low <= y < high.
    first = np.clip(np.ceil(low - 0.5), 0, height).astype(np.int64)
    last = np.clip(np.ceil(high - 0.5), 0, height).astype(np.int64)
    counts = np.maximum(last - first, 0)
    total = int(counts.sum())
    if total == 0:
        return np.zeros((height, width), dtype=bool)

    edge = np.repeat(np.arange(len(edges)), counts)
    starts = np.repeat(first, counts)
    within = np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts)
    row = starts + within
    centre = row + 0.5
    ex1, ey1, ex2, ey2 = x1[edge], y1[edge], x2[edge], y2[edge]
    x = ex1 + (centre - ey1) * (ex2 - ex1) / (ey2 - ey1)
    order = np.lexsort((x, row))
    row, x = row[order], x[order]
    # Every closed ring crosses a scanline as often going up as going down, so the
    # running sum is back to zero at the end of every row.
    if nonzero:
        direction = np.where(upward[edge][order], 1, -1)
        inside = np.cumsum(direction) != 0
    else:
        inside = (np.arange(total) & 1) == 0

    same_row = row[:-1] == row[1:]
    fill = inside[:-1] & same_row
    span_row = row[:-1][fill]
    # Columns whose centre x = i + 0.5 satisfies start <= x < end.
    span_start = np.clip(np.ceil(x[:-1][fill] - 0.5), 0, width).astype(np.int64)
    span_end = np.clip(np.ceil(x[1:][fill] - 0.5), 0, width).astype(np.int64)
    keep = span_end > span_start
    marks = np.zeros((height, width + 1), dtype=np.int32 if nonzero else np.int8)
    np.add.at(marks, (span_row[keep], span_start[keep]), 1)
    np.add.at(marks, (span_row[keep], span_end[keep]), -1)
    np.cumsum(marks, axis=1, out=marks)
    return marks[:, :width] > 0


def _to_image(mask: np.ndarray) -> Image.Image:
    from PIL import Image  # noqa: PLC0415 - Pillow only where it is needed

    return Image.fromarray(mask.astype(np.uint8) * np.uint8(255), mode="L")


def _bars(segments: Sequence[Segment], half: float) -> Iterable[tuple[Point, ...]]:
    """Each segment as the rectangle it sweeps, every one turning the same way."""
    for (ax, ay), (bx, by) in segments:
        length = math.hypot(bx - ax, by - ay)
        if length == 0.0:
            continue
        nx, ny = -(by - ay) / length * half, (bx - ax) / length * half
        yield ((ax + nx, ay + ny), (bx + nx, by + ny), (bx - nx, by - ny), (ax - nx, ay - ny))


def _rounded_rectangle(width: float, height: float, radius: float) -> list[Point]:
    radius = max(0.0, min(radius, width / 2.0, height / 2.0))
    corners = [
        (width - radius, radius, -90.0),
        (width - radius, height - radius, 0.0),
        (radius, height - radius, 90.0),
        (radius, radius, 180.0),
    ]
    ring: list[Point] = []
    for cx, cy, start in corners:
        for step in range(17):
            angle = math.radians(start + 90.0 * step / 16)
            ring.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return ring
