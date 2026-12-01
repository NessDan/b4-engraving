"""Visual checks for the stroke font used on test-grid labels.

Checks that every glyph has ink, rendered texts stay inside their bounding boxes, and
look-alike glyph pairs remain visually distinct even at 1.5 mm height with a heavy 0.15 mm
burn bloom.
"""

from __future__ import annotations

import itertools
import math

import numpy as np
import pytest

from laserstation.geometry import SUPPORTED, text_polylines, text_width
from laserstation.geometry.render import render_segments

pytestmark = pytest.mark.reference

FONT_PX_PER_MM = 40
FONT_TEXTS = ("P40 S1500 F50", "0O 1I 5S 8B 2Z 6G", "GOLD 45KHZ 0.04MM")
GLYPHS = sorted(SUPPORTED - {" "})


def largest_block(diff: np.ndarray, limit: int) -> int:
    """The side of the largest square of set pixels, up to ``limit``."""
    side = 0
    eroded = diff.copy()
    while side < limit and eroded.any():
        side += 1
        eroded = eroded[:-1, :-1] & eroded[1:, :-1] & eroded[:-1, 1:] & eroded[1:, 1:]
    return side


def iou(a: np.ndarray, b: np.ndarray) -> float:
    return np.count_nonzero(a & b) / max(1, np.count_nonzero(a | b))


def font_render(text: str, height_mm: float, line_mm: float, width_mm: float | None = None):
    """Ink of ``text`` with a 0.2 mm border, at 40 px/mm. Returns (mask, border_px)."""
    border = 0.2
    lines = text_polylines(text, height_mm, origin=(border, border + height_mm))
    segments = [(a, b) for line in lines for a, b in itertools.pairwise(line)]
    width = text_width(text, height_mm) if width_mm is None else width_mm
    size = (width + 2 * border, height_mm + 2 * border)
    image = render_segments(segments, line_mm, FONT_PX_PER_MM, size)
    return np.asarray(image) > 0, round(border * FONT_PX_PER_MM)


@pytest.mark.parametrize("glyph", GLYPHS)
def test_font_every_glyph_has_ink_at_1_5_mm(glyph: str) -> None:
    ink, _ = font_render(glyph, 1.5, 0.05)
    assert np.count_nonzero(ink) >= 10, glyph


@pytest.mark.parametrize("height_mm", [1.5, 6.0])
@pytest.mark.parametrize("text", FONT_TEXTS)
def test_font_texts_stay_in_their_box_and_every_character_is_drawn(
    text: str, height_mm: float
) -> None:
    line = 0.05
    ink, border = font_render(text, height_mm, line)
    reach = math.ceil(line / 2 * FONT_PX_PER_MM) + 1
    rows, cols = np.nonzero(ink)
    assert rows.min() >= border - reach
    assert rows.max() < ink.shape[0] - border + reach
    assert cols.min() >= border - reach
    assert cols.max() < ink.shape[1] - border + reach
    # Each character's own cell has ink of its own.
    for index, char in enumerate(text):
        if char == " ":
            continue
        left = text_width(text[:index], height_mm) if index else 0.0
        if index:
            left += 0.25 * height_mm
        right = text_width(text[: index + 1], height_mm)
        c0 = round((0.2 + left) * FONT_PX_PER_MM)
        c1 = round((0.2 + right) * FONT_PX_PER_MM)
        assert ink[:, c0 : c1 + 1].any(), (text, index, char)


LOOKALIKES = [
    ("0", "O"),
    ("1", "I"),
    ("1", "7"),
    ("5", "S"),
    ("8", "B"),
    ("3", "B"),
    ("3", "S"),
    ("2", "Z"),
    ("6", "G"),
    ("9", "G"),
    ("O", "Q"),
    ("0", "Q"),
    ("O", "D"),
    ("0", "D"),
    ("C", "G"),
    ("P", "R"),
    ("E", "F"),
    ("M", "N"),
    ("U", "V"),
    ("4", "A"),
    (".", ","),
    (".", ":"),
    ("-", "="),
]


@pytest.mark.parametrize(("a", "b"), LOOKALIKES)
def test_font_lookalikes_stay_apart_at_1_5_mm_with_a_heavy_burn(a: str, b: str) -> None:
    """Drawn with a 0.15 mm line (a tenth of the height, a generous bloom), the two glyphs
    in the same cell still differ by a solid patch at least 0.075 mm across."""
    width = max(text_width(a, 1.5), text_width(b, 1.5))
    ink_a, _ = font_render(a, 1.5, 0.15, width)
    ink_b, _ = font_render(b, 1.5, 0.15, width)
    assert iou(ink_a, ink_b) < 0.9, (a, b)
    assert largest_block(ink_a ^ ink_b, 3) >= 3, (a, b)
