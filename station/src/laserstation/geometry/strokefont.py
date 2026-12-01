"""A single-stroke font for labelling test grids.

Each glyph is a few polylines, drawn for this project on a grid six units tall. No outside
glyph data is used. The laser marks every polyline as one line, so a glyph has no area,
and no stroke is drawn over another.

The characters are the digits, the capital letters, the space and ``. , : - + / % # = ( )``.
Lowercase letters are drawn as capitals. Anything else is refused.

Layout, in FACE millimetres (y runs down):

- ``origin`` is the left end of the baseline. A capital is ``height_mm`` tall, so its ink
  runs from ``origin`` y minus ``height_mm`` to ``origin`` y. Nothing is drawn above the
  capitals or below the baseline: even the comma sits on the baseline.
- Every character has a cell exactly as wide as its ink. Cells follow one another to the
  right with a gap of ``spacing * height_mm`` between them, so ``text_width`` is the width
  of the ink of a text that neither starts nor ends with a space.
- Every point of a text therefore lies in the rectangle from ``origin`` x to ``origin`` x
  plus ``text_width(...)``, and from ``origin`` y minus ``height_mm`` to ``origin`` y. That
  holds exactly, not just to within rounding.

The glyphs are drawn to be told apart at a capital height of 1.5 mm. The zero has a slash
and squarer corners than the O. The 1 has a flag and the I has serifs. The 8 is pinched to
a point at its waist where the B has a straight stem. The S has a slanted spine where the
5 has a corner, and the 6 and 9 have straight tails.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType

from laserstation.model import Point

_CAP_UNITS = 6.0
"""Glyph units from the baseline to the top of a capital."""

_Stroke = tuple[Point, ...]
_Glyph = tuple[float, tuple[_Stroke, ...]]
"""(width of the cell, strokes) in glyph units, with x to the right and y UP from the
baseline. ``text_polylines`` turns y over for FACE coordinates."""

# Rules the tests hold every glyph to: its ink spans the cell from x = 0 to its width and
# stays between y = 0 and y = 6; capitals and digits reach both; a stroke has no repeated
# point; and no stretch of line is drawn twice.
# fmt: off
_GLYPHS: Mapping[str, _Glyph] = MappingProxyType({
    "0": (4, (
        ((1, 0), (3, 0), (4, 1), (4, 5), (3, 6), (1, 6), (0, 5), (0, 1), (1, 0)),
        ((1, 1.5), (3, 4.5)),
    )),
    "1": (2, (
        ((0, 4), (2, 6), (2, 0)),
    )),
    "2": (4, (
        ((0, 5), (1, 6), (3, 6), (4, 5), (4, 3.5), (0, 0), (4, 0)),
    )),
    "3": (4, (
        ((0, 5), (1, 6), (3, 6), (4, 5), (4, 4), (3, 3), (1.5, 3)),
        ((3, 3), (4, 2), (4, 1), (3, 0), (1, 0), (0, 1)),
    )),
    "4": (4, (
        ((4, 2), (0, 2), (3, 6), (3, 0)),
    )),
    "5": (4, (
        ((4, 6), (0, 6), (0, 3.5), (3, 3.5), (4, 2.5), (4, 1), (3, 0), (1, 0), (0, 1)),
    )),
    "6": (4, (
        ((3, 6), (0, 2.25), (0, 1), (1, 0), (3, 0), (4, 1), (4, 2.5), (3, 3.5), (1, 3.5)),
    )),
    "7": (4, (
        ((0, 6), (4, 6), (1.5, 0)),
    )),
    "8": (4, (
        ((2, 3), (0.5, 4), (0.5, 5), (1.5, 6), (2.5, 6), (3.5, 5), (3.5, 4), (2, 3),
         (0, 2), (0, 1), (1, 0), (3, 0), (4, 1), (4, 2), (2, 3)),
    )),
    "9": (4, (
        ((1, 0), (4, 3.75), (4, 5), (3, 6), (1, 6), (0, 5), (0, 3.5), (1, 2.5), (3, 2.5)),
    )),
    "A": (4, (
        ((0, 0), (2, 6), (4, 0)),
        ((0.75, 2.25), (3.25, 2.25)),
    )),
    "B": (4, (
        ((0, 0), (0, 6), (2.5, 6), (3.5, 5), (3.5, 4), (2.5, 3), (0, 3)),
        ((2.5, 3), (3, 3), (4, 2), (4, 1), (3, 0), (0, 0)),
    )),
    "C": (3.5, (
        ((3.5, 5), (2.5, 6), (1.5, 6), (0, 4.5), (0, 1.5), (1.5, 0), (2.5, 0), (3.5, 1)),
    )),
    "D": (4, (
        ((0, 0), (0, 6), (2.5, 6), (4, 4.5), (4, 1.5), (2.5, 0), (0, 0)),
    )),
    "E": (4, (
        ((4, 6), (0, 6), (0, 0), (4, 0)),
        ((0, 3), (3, 3)),
    )),
    "F": (4, (
        ((4, 6), (0, 6), (0, 0)),
        ((0, 3), (3, 3)),
    )),
    "G": (4, (
        ((3.5, 5), (2.5, 6), (1.5, 6), (0, 4.5), (0, 1.5), (1.5, 0), (2.5, 0), (4, 1.5),
         (4, 3), (2, 3)),
    )),
    "H": (4, (
        ((0, 6), (0, 0)),
        ((4, 6), (4, 0)),
        ((0, 3), (4, 3)),
    )),
    "I": (2, (
        ((0, 6), (2, 6)),
        ((1, 6), (1, 0)),
        ((0, 0), (2, 0)),
    )),
    "J": (3, (
        ((3, 6), (3, 1), (2, 0), (1, 0), (0, 1)),
    )),
    "K": (4, (
        ((0, 6), (0, 0)),
        ((4, 6), (0, 3), (4, 0)),
    )),
    "L": (4, (
        ((0, 6), (0, 0), (4, 0)),
    )),
    "M": (5, (
        ((0, 0), (0, 6), (2.5, 2), (5, 6), (5, 0)),
    )),
    "N": (4, (
        ((0, 0), (0, 6), (4, 0), (4, 6)),
    )),
    "O": (4, (
        ((1.5, 0), (2.5, 0), (4, 1.5), (4, 4.5), (2.5, 6), (1.5, 6), (0, 4.5), (0, 1.5), (1.5, 0)),
    )),
    "P": (4, (
        ((0, 0), (0, 6), (3, 6), (4, 5), (4, 4), (3, 3), (0, 3)),
    )),
    "Q": (4, (
        ((1.5, 0), (2.5, 0), (4, 1.5), (4, 4.5), (2.5, 6), (1.5, 6), (0, 4.5), (0, 1.5), (1.5, 0)),
        ((1.75, 2.25), (4, 0)),
    )),
    "R": (4, (
        ((0, 0), (0, 6), (3, 6), (4, 5), (4, 4), (3, 3), (0, 3)),
        ((2, 3), (4, 0)),
    )),
    "S": (4, (
        ((4, 5), (3, 6), (1, 6), (0, 5), (0, 4), (4, 2), (4, 1), (3, 0), (1, 0), (0, 1)),
    )),
    "T": (4, (
        ((0, 6), (4, 6)),
        ((2, 6), (2, 0)),
    )),
    "U": (4, (
        ((0, 6), (0, 1), (1, 0), (3, 0), (4, 1), (4, 6)),
    )),
    "V": (4, (
        ((0, 6), (2, 0), (4, 6)),
    )),
    "W": (5, (
        ((0, 6), (1.25, 0), (2.5, 4), (3.75, 0), (5, 6)),
    )),
    "X": (4, (
        ((0, 6), (4, 0)),
        ((0, 0), (4, 6)),
    )),
    "Y": (4, (
        ((0, 6), (2, 3), (4, 6)),
        ((2, 3), (2, 0)),
    )),
    "Z": (4, (
        ((0, 6), (4, 6), (0, 0), (4, 0)),
    )),
    " ": (2, ()),
    ".": (0.75, (
        ((0, 0), (0.75, 0), (0.75, 0.75), (0, 0.75), (0, 0)),
    )),
    ",": (1, (
        ((1, 1), (0.25, 1), (0.25, 1.75), (1, 1.75), (1, 1), (0, 0)),
    )),
    ":": (0.75, (
        ((0, 4.25), (0.75, 4.25), (0.75, 5), (0, 5), (0, 4.25)),
        ((0, 1), (0.75, 1), (0.75, 1.75), (0, 1.75), (0, 1)),
    )),
    "-": (3, (
        ((0, 3), (3, 3)),
    )),
    "+": (3, (
        ((0, 3), (3, 3)),
        ((1.5, 4.5), (1.5, 1.5)),
    )),
    "/": (3, (
        ((0, 0), (3, 6)),
    )),
    "%": (4, (
        ((0, 4.5), (1.5, 4.5), (1.5, 6), (0, 6), (0, 4.5)),
        ((0, 0), (4, 6)),
        ((2.5, 0), (4, 0), (4, 1.5), (2.5, 1.5), (2.5, 0)),
    )),
    "#": (4, (
        ((0.75, 0), (1.75, 6)),
        ((2.25, 0), (3.25, 6)),
        ((0, 4), (4, 4)),
        ((0, 2), (4, 2)),
    )),
    "=": (3, (
        ((0, 4), (3, 4)),
        ((0, 2), (3, 2)),
    )),
    "(": (1.5, (
        ((1.5, 6), (0.5, 5), (0, 3.5), (0, 2.5), (0.5, 1), (1.5, 0)),
    )),
    ")": (1.5, (
        ((0, 6), (1, 5), (1.5, 3.5), (1.5, 2.5), (1, 1), (0, 0)),
    )),
})
# fmt: on

SUPPORTED: frozenset[str] = frozenset(_GLYPHS)
"""Every character the font has a glyph for. The lowercase letters a to z are accepted as
well and drawn as their capitals; they are not listed here."""


def text_polylines(
    text: str, height_mm: float, origin: Point = (0.0, 0.0), spacing: float = 0.25
) -> tuple[tuple[Point, ...], ...]:
    """The strokes that write ``text``, as polylines in FACE millimetres.

    ``origin`` is the left end of the baseline and capitals are ``height_mm`` tall.
    ``spacing`` is the gap between neighbouring characters as a fraction of the height.
    The polylines come in reading order, each with two points or more. A space gives none.

    Raises ValueError for a character the font cannot draw, for a height that is not
    above zero, for a negative spacing and for any number that is not finite.
    """
    height = _height(height_mm)
    cells, end = _layout(text, _spacing(spacing))
    left, baseline = origin
    if not (math.isfinite(left) and math.isfinite(baseline)):
        raise ValueError(f"The text origin must be two finite numbers, not {origin!r}.")
    left, baseline = float(left), float(baseline)
    # Every x below is at most `right` and every y at least `top`, because each step of the
    # arithmetic keeps its order when rounded. So these two checks cover every point.
    right = left + height * (end / _CAP_UNITS)
    top = baseline - height
    if not (math.isfinite(right) and math.isfinite(top)):
        raise ValueError("The text is too large: its coordinates would not be finite numbers.")
    return tuple(
        tuple(
            (left + height * ((pen + x) / _CAP_UNITS), baseline - height * (y / _CAP_UNITS))
            for x, y in stroke
        )
        for pen, strokes in cells
        for stroke in strokes
    )


def text_width(text: str, height_mm: float, spacing: float = 0.25) -> float:
    """The width of ``text`` in millimetres, from the left edge of its first cell to the
    right edge of its last. Nothing is added after the last character.

    Takes the same ``height_mm`` and ``spacing`` as ``text_polylines`` and raises
    ValueError for the same reasons.
    """
    height = _height(height_mm)
    _, end = _layout(text, _spacing(spacing))
    width = height * (end / _CAP_UNITS)
    if not math.isfinite(width):
        raise ValueError("The text is too large: its width would not be a finite number.")
    return width


def _layout(text: str, spacing: float) -> tuple[list[tuple[float, tuple[_Stroke, ...]]], float]:
    """Where each character's cell starts, with its strokes, and where the last cell ends.

    Both are in glyph units from the origin. ``text_polylines`` and ``text_width`` share
    this one sum, which is what keeps every point inside the width.
    """
    gap = spacing * _CAP_UNITS
    cells = []
    pen = end = 0.0
    for ch in text:
        width, strokes = _glyph(ch)
        cells.append((pen, strokes))
        end = pen + width
        pen = end + gap
    return cells, end


def _glyph(ch: str) -> _Glyph:
    # Only a to z become capitals. str.upper() would also turn a sharp s into "SS" and a
    # dotless i into "I", and those must be refused like any other unknown character.
    glyph = _GLYPHS.get(ch.upper() if "a" <= ch <= "z" else ch)
    if glyph is None:
        raise ValueError(f"The stroke font cannot draw the character {ch!r}.")
    return glyph


def _height(height_mm: float) -> float:
    if not (math.isfinite(height_mm) and height_mm > 0.0):
        raise ValueError(
            f"The text height must be a finite number of millimetres above zero, not {height_mm!r}."
        )
    return float(height_mm)


def _spacing(spacing: float) -> float:
    if not (math.isfinite(spacing) and spacing >= 0.0):
        raise ValueError(
            f"The spacing between characters must be finite and zero or more, not {spacing!r}."
        )
    return float(spacing)
