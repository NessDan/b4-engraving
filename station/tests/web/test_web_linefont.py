"""The page's Line lettering is the station's own stroke font (geometry/strokefont.py), exported
to static/fonts/line.json. This test fails when the two differ, so they never drift apart.

To rewrite the file after a change to the stroke font, run this file from station/:
    PYTHONPATH=src .venv/Scripts/python.exe tests/web/test_web_linefont.py
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import laserstation
from laserstation.geometry import strokefont

LINE_JSON = Path(laserstation.__file__).resolve().parent / "web" / "static" / "fonts" / "line.json"
CAP = 6  # glyph units from the baseline to the top of a capital


def line_font() -> dict:
    """The stroke font as the page reads it: {cap, spacing, glyphs: {char: [width, strokes]}},
    in glyph units with y up from the baseline, from the module's public functions only."""
    spacing = inspect.signature(strokefont.text_polylines).parameters["spacing"].default
    glyphs = {}
    for ch in sorted(strokefont.SUPPORTED):
        width = strokefont.text_width(ch, CAP, spacing=0)
        strokes = strokefont.text_polylines(ch, CAP, (0.0, 0.0), spacing=0)
        glyphs[ch] = [
            _round(width),
            [[[_round(x), _round(-y)] for x, y in stroke] for stroke in strokes],
        ]
    return {"cap": CAP, "spacing": spacing, "glyphs": glyphs}


def _round(value: float) -> float | int:
    v = round(value, 4) + 0.0  # no -0.0
    return int(v) if v == int(v) else v


def write() -> None:
    text = json.dumps(line_font(), separators=(",", ":"), ensure_ascii=True) + "\n"
    LINE_JSON.write_text(text, encoding="utf-8", newline="\n")


def test_line_json_is_the_stations_stroke_font() -> None:
    assert LINE_JSON.is_file(), "Run this file to write line.json."
    assert json.loads(LINE_JSON.read_text(encoding="utf-8")) == line_font()


def test_the_line_font_has_what_the_page_tells_the_person() -> None:
    font = line_font()
    assert set(font["glyphs"]) == set(strokefont.SUPPORTED)
    for ch in "ABCXYZ0189 .,:-+/%#=()":
        assert ch in font["glyphs"], ch
    assert font["glyphs"][" "][1] == []
    for width, strokes in font["glyphs"].values():
        for stroke in strokes:
            assert len(stroke) >= 2
            for x, y in stroke:
                assert 0 <= x <= width
                assert 0 <= y <= CAP


if __name__ == "__main__":
    write()
