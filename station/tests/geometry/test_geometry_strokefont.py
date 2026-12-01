"""Tests for laserstation.geometry.strokefont: the single-stroke font for test-grid labels.

Whatever this font draws is burned into metal at a capital height of 1.5 to 2 mm, so the
tests check the layout arithmetic, that nothing is marked twice, and that no two characters
look alike at that size.

A person should look at the glyphs as well. ``test_a_specimen_sheet_is_drawn_for_a_person_to_judge``
writes ``strokefont_specimen.png`` into its pytest temporary folder. To keep the picture
somewhere handy, run this from ``station/`` and open the PNG under ``out/``:

    python -m pytest tests/geometry/test_geometry_strokefont.py --basetemp=out/strokefont
"""

from __future__ import annotations

import functools
import itertools
import math
import re
import string
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pytest
import shapely
from hypothesis import given, settings
from hypothesis import strategies as st
from PIL import Image, ImageDraw
from shapely.geometry import LineString

from laserstation.geometry.strokefont import SUPPORTED, text_polylines, text_width

CHARACTERS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ .,:-+/%#=()"
"""The character set the contract lists."""

INK = [ch for ch in CHARACTERS if ch != " "]
"""Every character that leaves a mark."""

FULL_HEIGHT = string.ascii_uppercase + string.digits
"""Characters that must stand on the baseline and reach the full capital height."""


def _points(polylines):
    return [point for polyline in polylines for point in polyline]


def _assert_same_polylines(actual, expected):
    assert len(actual) == len(expected)
    for got, want in zip(actual, expected, strict=True):
        assert len(got) == len(want)
        for p, q in zip(got, want, strict=True):
            assert p == pytest.approx(q, abs=1e-9)


# --------------------------------------------------------------------- character set


def test_supported_is_exactly_the_character_set_the_contract_lists():
    assert isinstance(SUPPORTED, frozenset)
    assert frozenset(CHARACTERS) == SUPPORTED


@pytest.mark.parametrize("ch", INK)
def test_every_visible_character_draws_at_least_one_stroke(ch):
    polylines = text_polylines(ch, 1.5)

    assert len(polylines) >= 1
    for polyline in polylines:
        assert len(polyline) >= 2
        for p, q in itertools.pairwise(polyline):
            assert p != q  # a repeated point would make the laser dwell on one spot


def test_a_space_draws_nothing_and_still_takes_room():
    assert text_polylines(" ", 1.5) == ()
    assert text_width(" ", 1.5) > 0.0
    assert text_width("A A", 1.5) > text_width("AA", 1.5)


def test_empty_text_draws_nothing_and_has_no_width():
    assert text_polylines("", 1.5) == ()
    assert text_width("", 1.5) == 0.0


def test_lowercase_letters_are_drawn_as_capitals():
    lower, upper = string.ascii_lowercase, string.ascii_uppercase

    assert text_polylines(lower, 1.5, (3.0, 4.0)) == text_polylines(upper, 1.5, (3.0, 4.0))
    assert text_width("p40 s1500 f50 khz", 1.5) == text_width("P40 S1500 F50 KHZ", 1.5)


UNSUPPORTED = [
    "!",
    "?",
    "_",
    "*",
    "'",
    '"',
    "<",
    "[",
    "\\",
    "@",
    "&",
    ";",
    "\n",
    "\t",
    "\N{NO-BREAK SPACE}",  # not the space the font has
    "\N{LATIN SMALL LETTER E WITH ACUTE}",
    "\N{LATIN SMALL LETTER SHARP S}",  # str.upper() turns it into "SS"
    "\N{LATIN SMALL LETTER DOTLESS I}",  # str.upper() turns it into "I"
    "\N{LATIN SMALL LETTER LONG S}",  # str.upper() turns it into "S"
    "\N{KELVIN SIGN}",  # str.lower() turns it into "k"
    "\N{FULLWIDTH DIGIT ZERO}",  # str.isdigit() accepts it
    "\N{SUPERSCRIPT TWO}",  # str.isdigit() accepts it
]


@pytest.mark.parametrize("ch", UNSUPPORTED)
def test_an_unsupported_character_raises_value_error(ch):
    with pytest.raises(ValueError, match="character"):
        text_polylines(f"P40{ch}", 1.5)
    with pytest.raises(ValueError, match="character"):
        text_width(f"P40{ch}", 1.5)


def test_the_error_names_the_character_that_cannot_be_drawn():
    with pytest.raises(ValueError, match=re.escape(repr("?"))):
        text_polylines("P40?", 1.5)


# ----------------------------------------------------------------------------- layout


def test_origin_is_the_left_end_of_the_baseline_and_y_runs_down():
    # An L is a stem up the left edge of its cell and a foot along the baseline, so its
    # corner is the origin. Mirrored or upside down, these points would be elsewhere.
    points = _points(text_polylines("L", 3.0, origin=(10.0, 20.0)))

    assert any(p == pytest.approx((10.0, 20.0)) for p in points)  # the corner
    assert any(p == pytest.approx((10.0, 17.0)) for p in points)  # stem top: 3 mm up is smaller y
    foot = [(x, y) for x, y in points if x > 10.0 + 1e-9]
    assert foot  # the foot runs to the right
    assert all(y == pytest.approx(20.0) for _, y in foot)


def test_the_origin_defaults_to_zero_and_the_spacing_to_a_quarter_of_the_height():
    assert text_polylines("P40", 2.0) == text_polylines("P40", 2.0, origin=(0.0, 0.0), spacing=0.25)
    assert text_width("P40", 2.0) == text_width("P40", 2.0, spacing=0.25)


@pytest.mark.parametrize("ch", FULL_HEIGHT)
def test_capitals_and_digits_stand_on_the_baseline_and_are_height_mm_tall(ch):
    ys = [y for _, y in _points(text_polylines(ch, 2.0, origin=(10.0, 30.0)))]

    assert max(ys) == pytest.approx(30.0, abs=1e-12)  # y runs down: the baseline is the largest y
    assert min(ys) == pytest.approx(28.0, abs=1e-12)


@pytest.mark.parametrize("ch", INK)
def test_no_ink_of_a_character_is_above_the_capitals_or_below_the_baseline(ch):
    for _, y in _points(text_polylines(ch, 2.0, origin=(10.0, 30.0))):
        assert 28.0 <= y <= 30.0


@pytest.mark.parametrize("ch", INK)
def test_the_ink_of_a_character_spans_its_cell_from_edge_to_edge(ch):
    # So text_width is the width of the ink, and spacing is the true gap between characters.
    xs = [x for x, _ in _points(text_polylines(ch, 3.0, origin=(7.0, 0.0)))]

    assert min(xs) == pytest.approx(7.0)
    assert max(xs) == pytest.approx(7.0 + text_width(ch, 3.0))
    assert text_width(ch, 3.0) > 0.0


def test_spacing_is_the_gap_between_neighbouring_cells_as_a_fraction_of_the_height():
    one = text_width("H", 4.0)

    assert text_width("HH", 4.0, spacing=0.5) == pytest.approx(2 * one + 0.5 * 4.0)
    assert text_width("HHH", 4.0, spacing=0.5) == pytest.approx(3 * one + 2 * 0.5 * 4.0)
    assert text_width("H", 4.0, spacing=0.5) == one  # nothing is added after the last character


@pytest.mark.parametrize(
    "text", ["P40 S1500 F50", "0.05 MM", "(A+B)=100%", "I1 MW", " ", "  A  ", "#1: X-Y, Z/2"]
)
def test_the_width_of_a_text_is_its_cells_plus_the_gaps_between_them(text):
    height, spacing = 1.5, 0.3
    cells = sum(text_width(ch, height, spacing) for ch in text)
    gaps = (len(text) - 1) * spacing * height

    assert text_width(text, height, spacing) == pytest.approx(cells + gaps)


@pytest.mark.parametrize("text", ["P40 S1500 F50", "KHZ", "0.05", "1"])
def test_width_grows_in_proportion_to_the_height(text):
    assert text_width(text, 3.0) == pytest.approx(2 * text_width(text, 1.5))


@pytest.mark.parametrize(
    ("head", "tail"),
    [("P", "4"), ("P40", " S1500"), ("1", "I"), ("A ", "B"), ("0", ".05"), ("MM", "/S")],
)
def test_each_character_is_drawn_one_gap_to_the_right_of_the_text_before_it(head, tail):
    height, spacing, (left, baseline) = 2.0, 0.4, (5.0, 40.0)
    tail_left = left + text_width(head, height, spacing) + spacing * height

    expected = text_polylines(head, height, (left, baseline), spacing) + text_polylines(
        tail, height, (tail_left, baseline), spacing
    )

    _assert_same_polylines(text_polylines(head + tail, height, (left, baseline), spacing), expected)


_TEXTS = st.text(alphabet=CHARACTERS + string.ascii_lowercase, max_size=30)


@settings(max_examples=200, deadline=None)
@given(
    text=_TEXTS,
    height=st.floats(min_value=0.2, max_value=50.0),
    origin=st.tuples(st.floats(-500.0, 500.0), st.floats(-500.0, 500.0)),
    spacing=st.floats(min_value=0.0, max_value=2.0),
)
def test_no_ink_ever_leaves_the_rectangle_that_text_width_describes(text, height, origin, spacing):
    left, baseline = origin
    right = left + text_width(text, height, spacing)
    top = baseline - height

    for x, y in _points(text_polylines(text, height, origin, spacing)):
        assert left <= x <= right
        assert top <= y <= baseline


# ------------------------------------------------------------------- arguments, types


@pytest.mark.parametrize("text", ["P40", ""])
@pytest.mark.parametrize("height", [0.0, -1.5, math.nan, math.inf, -math.inf])
def test_height_must_be_positive_and_finite(text, height):
    with pytest.raises(ValueError, match="height"):
        text_polylines(text, height)
    with pytest.raises(ValueError, match="height"):
        text_width(text, height)


@pytest.mark.parametrize("text", ["P40", ""])
@pytest.mark.parametrize("spacing", [-0.01, math.nan, math.inf])
def test_spacing_must_be_finite_and_not_negative(text, spacing):
    with pytest.raises(ValueError, match="spacing"):
        text_polylines(text, 1.5, spacing=spacing)
    with pytest.raises(ValueError, match="spacing"):
        text_width(text, 1.5, spacing=spacing)


@pytest.mark.parametrize("text", ["P40", ""])
@pytest.mark.parametrize(
    "origin", [(math.nan, 0.0), (0.0, math.nan), (math.inf, 0.0), (0.0, -math.inf)]
)
def test_origin_must_be_finite(text, origin):
    with pytest.raises(ValueError, match="origin"):
        text_polylines(text, 1.5, origin=origin)


def test_text_too_large_for_finite_coordinates_is_refused():
    # The largest float is about 1.8e308. Four capitals are more than 3 heights wide.
    with pytest.raises(ValueError, match="too large"):
        text_polylines("AAAA", 1e308)
    with pytest.raises(ValueError, match="too large"):
        text_width("AAAA", 1e308)
    # One capital fits in a float, but not once it is moved 1.5e308 to the right ...
    assert math.isfinite(text_width("A", 1e308))
    with pytest.raises(ValueError, match="too large"):
        text_polylines("A", 1e308, origin=(1.5e308, 0.0))
    # ... or when its top is 1e308 above a baseline that is already at -1e308.
    with pytest.raises(ValueError, match="too large"):
        text_polylines("A", 1e308, origin=(0.0, -1e308))


def _assert_plain_floats(polylines):
    assert type(polylines) is tuple
    for polyline in polylines:
        assert type(polyline) is tuple
        for point in polyline:
            assert type(point) is tuple
            assert [type(c) for c in point] == [float, float]


def test_the_result_is_tuples_of_plain_float_pairs_even_from_whole_numbers():
    _assert_plain_floats(text_polylines("A1 .", 6, origin=(0, 0), spacing=1))
    assert type(text_width("A1 .", 6, spacing=1)) is float
    assert type(text_width("", 6)) is float


def test_numpy_numbers_go_in_and_plain_floats_come_out():
    # A numpy float printed with repr() is "np.float64(1.5)"; none may reach a plan digest.
    polylines = text_polylines(
        "A1", np.float64(1.5), origin=(np.float64(2.0), np.float32(3.0)), spacing=np.float64(0.25)
    )

    _assert_plain_floats(polylines)
    assert polylines == text_polylines("A1", 1.5, origin=(2.0, 3.0), spacing=0.25)
    assert type(text_width("A1", np.float64(1.5), spacing=np.float64(0.25))) is float


# ---------------------------------------------------------------- fit for the laser


@pytest.mark.parametrize("ch", INK)
def test_no_part_of_a_character_is_marked_twice(ch):
    # A stroke drawn over another gets twice the energy and shows as a darker line.
    strokes = [LineString(polyline) for polyline in text_polylines(ch, 6.0)]
    drawn = sum(stroke.length for stroke in strokes)

    # The union counts a stretch that two strokes share, or one stroke retraces, only once.
    assert shapely.unary_union(strokes).length == pytest.approx(drawn)


# ------------------------------------------------------------- legibility at 1.5 mm
#
# Two characters can be told apart by the strokes one has where the other has none. The
# measure below adds up that stroke length at the size the contract names, after sliding
# one character sideways to wherever it hides the most (the eye does not know where a
# cell starts). It is a guard against look-alikes, not a model of vision.

CAP_MM = 1.5
"""The capital height at which the contract says the glyphs must stay legible."""

BLUR_MM = 0.11
"""Ink this close to the other character's ink reads as the same ink: about what the eye
resolves at reading distance, and two marks 0.05 mm wide this close run together. It is
not a round 0.1, so that strokes which end up exactly 0.1 mm apart after a slide do not sit
on the limit, where a rounding error would decide."""

MIN_DISTINCT_MM = CAP_MM / 4
"""Two characters must differ by at least this much stroke."""

STEP_MM = 0.025
"""Pitch of the lattice on which the distance to a character's strokes is tabulated, and
the length of the pieces its strokes are cut into."""

_SLIDE = 30
"""How far one character slides past the other, in lattice steps either way: 0.75 mm."""
_SLIDES = np.arange(-_SLIDE, _SLIDE + 1, 2)
"""The slides that are tried: every 0.05 mm."""
_WIDEST = 50
"""Lattice steps across the widest cell the lattice has room for: 1.25 mm."""
_ROWS = round(CAP_MM / STEP_MM) + 2
_COLS = _SLIDE + _WIDEST + _SLIDE + 2
"""One row and one column to spare, so interpolation can look a node past any sample."""


class _Ink(NamedTuple):
    field: np.ndarray
    """(rows, cols): millimetres from each lattice node to the nearest stroke."""
    x: np.ndarray
    """Where the middle of each short piece of stroke is, in lattice steps."""
    y: np.ndarray
    lengths: np.ndarray
    """Millimetres of stroke each piece stands for."""


def _ink(polylines) -> _Ink:
    """Strokes in millimetres, with the capitals' top at y = 0 and the cell's edge at x = 0."""
    segments = np.array([(p, q) for line in polylines for p, q in itertools.pairwise(line)])
    start, along = segments[:, 0], segments[:, 1] - segments[:, 0]

    rows, cols = np.mgrid[0:_ROWS, 0:_COLS]
    nodes = np.stack([(cols - _SLIDE) * STEP_MM, rows * STEP_MM], axis=-1).reshape(-1, 2)
    rel = nodes[:, None, :] - start
    t = np.clip((rel * along).sum(-1) / (along * along).sum(-1), 0.0, 1.0)
    field = np.linalg.norm(rel - t[..., None] * along, axis=-1).min(axis=1)

    middles, lengths = [], []
    for a, d in zip(start, along, strict=True):
        length = float(np.hypot(d[0], d[1]))
        pieces = max(1, math.ceil(length / STEP_MM))
        middles.append(a + (np.arange(pieces)[:, None] + 0.5) / pieces * d)
        lengths.append(np.full(pieces, length / pieces))
    x, y = (np.concatenate(middles) / STEP_MM).T
    assert x.min() >= 0.0
    assert x.max() <= _WIDEST
    assert y.min() >= 0.0
    assert y.max() <= _ROWS - 2

    return _Ink(field.reshape(_ROWS, _COLS), x + _SLIDE, y, np.concatenate(lengths))


def _glyph_ink(ch: str) -> _Ink:
    return _ink(text_polylines(ch, CAP_MM, origin=(0.0, CAP_MM)))


def _distance_mm(ink: _Ink, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Distance from lattice positions to the character's strokes, interpolated between nodes."""
    col, row = np.floor(x).astype(int), np.floor(y).astype(int)
    fx, fy = x - col, y - row
    above = (1 - fx) * ink.field[row, col] + fx * ink.field[row, col + 1]
    below = (1 - fx) * ink.field[row + 1, col] + fx * ink.field[row + 1, col + 1]
    return (1 - fy) * above + fy * below


def _distinct_ink_mm(a: _Ink, b: _Ink) -> float:
    """Millimetres of stroke, in either character, with none of the other's ink nearby.

    The smaller it is, the more alike the two look. Zero means that at some slide every
    stroke of each lies within BLUR_MM of a stroke of the other.
    """
    slide = _SLIDES[:, None]
    a_alone = (_distance_mm(b, a.x - slide, a.y) > BLUR_MM) @ a.lengths
    b_alone = (_distance_mm(a, b.x + slide, b.y) > BLUR_MM) @ b.lengths
    return float((a_alone + b_alone).min())


def test_the_look_alike_measure_agrees_with_cases_worked_by_hand():
    bar = (((0.0, 0.5), (0.8, 0.5)),)
    bar_slid_sideways = (((0.3, 0.5), (1.1, 0.5)),)
    bar_and_a_far_second = (*bar, ((0.0, 1.0), (0.8, 1.0)))  # 0.5 mm apart: plainly two lines
    bar_and_a_near_second = (*bar, ((0.0, 0.55), (0.8, 0.55)))  # 0.05 mm apart: one line
    bar_and_a_short_tick = (*bar, ((0.4, 0.5), (0.4, 0.9)))  # 0.3 mm of it clear the blur

    assert _distinct_ink_mm(_ink(bar), _ink(bar)) == 0.0
    assert _distinct_ink_mm(_ink(bar), _ink(bar_slid_sideways)) == 0.0
    assert _distinct_ink_mm(_ink(bar), _ink(bar_and_a_far_second)) == pytest.approx(0.8, abs=0.01)
    assert _distinct_ink_mm(_ink(bar), _ink(bar_and_a_near_second)) == 0.0
    assert _distinct_ink_mm(_ink(bar), _ink(bar_and_a_short_tick)) == pytest.approx(0.3, abs=0.03)


@functools.cache
def _closest_pairs() -> tuple[tuple[float, str, str], ...]:
    """Every pair of visible characters with its distinct ink in mm, most alike first."""
    inks = {ch: _glyph_ink(ch) for ch in INK}
    return tuple(
        sorted(
            (_distinct_ink_mm(inks[a], inks[b]), a, b) for a, b in itertools.combinations(INK, 2)
        )
    )


def test_no_two_characters_look_alike_at_1_5_mm():
    alike = [
        f"{a} and {b} differ by only {distinct:.2f} mm of stroke"
        for distinct, a, b in _closest_pairs()
        if distinct < MIN_DISTINCT_MM
    ]

    assert alike == []


# -------------------------------------------------------------------- specimen sheet

SAMPLE_LINES = (
    "P40 S1500 F50",
    "0123456789",
    "ABCDEFGHIJKLM",
    "NOPQRSTUVWXYZ",
    ". , : - + / % # = ( )",
    "0O DQ 8B 5S 2Z 1I 6G UV CG",
    "20KHZ 300MM/S 40% 0.05MM 20W",
    "(A+B)=C, #1: X-Y",
    "THE QUICK BROWN FOX JUMPS OVER THE LAZY DOG",
)


THIN, BOLD = 1 / 30, 0.12
"""Stroke width over capital height: one pass of the 0.05 mm spot at 1.5 mm, and the bold
stroke that docs/research/07-geometry-pipeline.md suggests drawing labels with."""


def _draw(
    draw: ImageDraw.ImageDraw,
    text: str,
    cap_px: float,
    left: float,
    baseline: float,
    pen_px: int,
    ink: int = 0,
) -> None:
    """Draw text with the font, one millimetre standing for one pixel."""
    for polyline in text_polylines(text, cap_px, origin=(left, baseline)):
        draw.line(list(polyline), fill=ink, width=pen_px, joint="curve")
        if pen_px > 2:  # round the ends as the laser spot would
            r = pen_px / 2
            for x, y in (polyline[0], polyline[-1]):
                draw.ellipse((x - r, y - r, x + r, y + r), fill=ink)


def _lines_at_reading_size(cap_px: int, pen_per_cap: float) -> Image.Image:
    """The sample lines as small as they are read on the part: drawn large, then shrunk."""
    oversample = 6
    cap = cap_px * oversample
    pitch = cap * 2
    big = Image.new("L", (700 * oversample, pitch * len(SAMPLE_LINES)), 255)
    draw = ImageDraw.Draw(big)
    for index, line in enumerate(SAMPLE_LINES):
        baseline = pitch * index + cap * 1.5
        _draw(draw, line, cap, oversample, baseline, pen_px=max(1, round(cap * pen_per_cap)))
    return big.resize((big.width // oversample, big.height // oversample), Image.LANCZOS)


def write_specimen(path: Path) -> None:
    """Draw every character, sample labels and the closest look-alikes into one PNG.

    From top to bottom: each character large in its cell, with the character it is meant
    to be underneath in an ordinary font; the sample lines; the same lines at reading size
    with a thin and with a bold stroke; and the pairs the look-alike measure rates closest.
    The headings are written with the font itself.
    """
    sheet = Image.new("L", (1500, 2100), 255)
    draw = ImageDraw.Draw(sheet)

    top = 30
    _draw(draw, "EVERY CHARACTER IN ITS CELL", 12, 40, top, pen_px=1, ink=110)
    cap, per_row = 84, 12
    for index, ch in enumerate(CHARACTERS):
        left = 40 + (index % per_row) * 120
        baseline = top + 110 + (index // per_row) * 140
        draw.rectangle((left, baseline - cap, left + text_width(ch, cap), baseline), outline=200)
        _draw(draw, ch, cap, left, baseline, pen_px=4)
        draw.text((left, baseline + 10), "space" if ch == " " else ch, fill=110)
    top += 4 * 140 + 30

    _draw(draw, "SAMPLE LINES", 12, 40, top, pen_px=1, ink=110)
    for index, line in enumerate(SAMPLE_LINES):
        _draw(draw, line, 30, 40, top + 50 + index * 50, pen_px=2)
    top += len(SAMPLE_LINES) * 50 + 40

    heading = "AT READING SIZE: A STROKE 1/30 OF THE HEIGHT (LEFT), 0.12 OF THE HEIGHT (RIGHT)"
    _draw(draw, heading, 12, 40, top, pen_px=1, ink=110)
    top += 15
    for cap_px in (15, 10):
        for column, pen_per_cap in enumerate((THIN, BOLD)):
            sheet.paste(_lines_at_reading_size(cap_px, pen_per_cap), (40 + column * 720, top))
        top += cap_px * 2 * len(SAMPLE_LINES) + 15

    heading = "THE CLOSEST PAIRS, AND THE MM OF STROKE THAT TELL THEM APART AT 1.5 MM"
    _draw(draw, heading, 12, 40, top + 15, pen_px=1, ink=110)
    top += 30
    for index, (distinct, a, b) in enumerate(_closest_pairs()[:18]):
        left = 40 + (index % 6) * 240
        baseline = top + 60 + (index // 6) * 80
        _draw(draw, a, 48, left, baseline, pen_px=3)
        _draw(draw, b, 48, left + 55, baseline, pen_px=3)
        _draw(draw, f"{distinct:.2f}", 18, left + 115, baseline, pen_px=2)
    top += 3 * 80 + 20

    sheet.crop((0, 0, sheet.width, top)).save(path)


def test_a_specimen_sheet_is_drawn_for_a_person_to_judge(tmp_path):
    path = tmp_path / "strokefont_specimen.png"

    write_specimen(path)

    with Image.open(path) as sheet:
        darkest, lightest = sheet.convert("L").getextrema()
    assert darkest < 64  # ink
    assert lightest > 192  # paper
