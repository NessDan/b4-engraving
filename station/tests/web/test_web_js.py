"""The page's scripts, run in Node: they parse, the font reader agrees with FreeType, the stamps
stay in their boxes, and what the editor composes goes through the real converter where the
design put it. Skipped where Node is not installed (as on the Pi)."""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

import laserstation
from laserstation.web.runner import ChildRunner
from laserstation.web.stationfile import read_station_settings

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed here.")

STATIC = Path(laserstation.__file__).resolve().parent / "web" / "static"
FONTS = STATIC / "fonts"
SCRIPTS = Path(__file__).resolve().parent / "js"
EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"
CHARACTERS = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
    "ÀÁÄÅÇÉÊÏÑÓÖØÜßàáäåçéêïñóöøüÿ¿¡€"  # accented letters are composite glyphs in most fonts
)


def node(script: str, *args: str) -> str:
    assert NODE is not None
    done = subprocess.run(
        [NODE, str(SCRIPTS / script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("name", sorted(p.name for p in STATIC.glob("*.js")))
def test_every_script_parses(name: str) -> None:
    assert NODE is not None
    done = subprocess.run(
        [NODE, "--check", str(STATIC / name)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("file", ["IBMPlexMono-Regular.ttf", "IBMPlexMono-Bold.ttf"])
def test_the_font_reader_agrees_with_freetype(file: str) -> None:
    path = FONTS / file
    found = json.loads(node("font_metrics.cjs", str(path), CHARACTERS))
    assert found["unitsPerEm"] == 1000
    font = ImageFont.truetype(str(path), 1000, layout_engine=ImageFont.Layout.BASIC)
    ascent, descent = font.getmetrics()
    assert (found["ascender"], -found["descender"]) == (ascent, descent)
    assert found["lacking"] == [], found["lacking"]  # all of printable ASCII and Latin-1
    for ch in CHARACTERS:
        glyph = found["glyphs"][ch]
        assert abs(glyph["advance"] - font.getlength(ch)) <= 2, ch
        image = Image.new("L", (1600, 1700))
        ImageDraw.Draw(image).text((300, 1250), ch, font=font, fill=255, anchor="ls")
        ink = image.point(lambda v: 255 if v >= 128 else 0).getbbox()
        assert ink is not None, ch
        expected = [ink[0] - 300, ink[1] - 1250, ink[2] - 300, ink[3] - 1250]
        assert glyph["box"] is not None, ch
        for mine, theirs in zip(glyph["box"], expected, strict=True):
            assert abs(mine - theirs) <= 2, (ch, glyph["box"], expected)


# ---------------------------------------------------------------------- the bundled families

MANIFEST = json.loads((FONTS / "fonts.json").read_text(encoding="utf-8"))
FACE_FILES = sorted({f for e in MANIFEST for f in (e["file"], e.get("bold")) if f})
PLAIN = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
# what the station had before the families were added: Plex Mono, its licence, the manifest, the
# Line letters; everything else in fonts/ counts toward the cap
FIRST = {"IBMPlexMono-Regular.ttf", "IBMPlexMono-Bold.ttf", "OFL.txt", "fonts.json", "line.json"}
ADDED_CAP = 2_500_000


def test_every_family_in_the_manifest_has_its_files_and_licence() -> None:
    ids = [e["id"] for e in MANIFEST]
    assert len(ids) == len(set(ids))
    assert "plex" in ids
    assert "line" not in ids
    for entry in MANIFEST:
        assert re.fullmatch(r"[a-z0-9]{1,30}", entry["id"]), entry
        assert entry["name"], entry
        assert entry["category"], entry
        for key in ("file", "bold", "licence"):
            if key in entry:
                assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*\.(ttf|txt)", entry[key]), entry
                assert (FONTS / entry[key]).is_file(), entry[key]
        assert "Open Font License" in (FONTS / entry["licence"]).read_text(encoding="utf-8")


def test_the_added_font_files_stay_under_the_cap() -> None:
    added = [f for f in FONTS.iterdir() if f.is_file() and f.name not in FIRST]
    assert sum(f.stat().st_size for f in added) <= ADDED_CAP


def test_every_added_file_is_listed_in_sources_with_its_hash() -> None:
    sources = (FONTS / "SOURCES.txt").read_text(encoding="utf-8")
    for f in FONTS.iterdir():
        if f.suffix in (".ttf", ".txt") and f.name not in FIRST | {"SOURCES.txt"}:
            digest = hashlib.sha256(f.read_bytes()).hexdigest()
            line = next((x for x in sources.splitlines() if f"  {f.name}  " in x), "")
            assert digest in line, f.name
            assert f"  {f.stat().st_size}  " in line, f.name
            assert "https://raw.githubusercontent.com/google/fonts/main/ofl/" in line, f.name


@pytest.mark.parametrize("file", FACE_FILES)
def test_every_bundled_face_agrees_with_freetype(file: str) -> None:
    """Advances and ink boxes of A-Z, a-z and 0-9, within 2 units at 1000 units per em."""
    path = FONTS / file
    found = json.loads(node("font_metrics.cjs", str(path), PLAIN))
    k = 1000 / found["unitsPerEm"]
    font = ImageFont.truetype(str(path), 1000, layout_engine=ImageFont.Layout.BASIC)
    for ch in PLAIN:
        glyph = found["glyphs"][ch]
        assert abs(glyph["advance"] * k - font.getlength(ch)) <= 2, (file, ch)
        image = Image.new("L", (3200, 3200))  # roomy: script swashes reach far
        ImageDraw.Draw(image).text((1100, 2100), ch, font=font, fill=255, anchor="ls")
        ink = image.point(lambda v: 255 if v >= 128 else 0).getbbox()
        assert ink is not None, (file, ch)
        assert glyph["box"] is not None, (file, ch)
        expected = [ink[0] - 1100, ink[1] - 2100, ink[2] - 1100, ink[3] - 2100]
        for mine, theirs in zip(glyph["box"], expected, strict=True):
            assert abs(mine * k - theirs) <= 2, (file, ch, glyph["box"], expected)


def test_the_font_samples_are_fresh() -> None:
    """fonts/samples.json is what tests/web/js/samples.cjs makes from the fonts now."""
    assert (FONTS / "samples.json").read_text(encoding="utf-8") == node("samples.cjs")
    samples = json.loads(node("samples.cjs"))
    assert set(samples) == {e["id"] for e in MANIFEST} | {"line"}


def test_text_in_three_families_composes_and_converts(tmp_path: Path) -> None:
    objects = [
        {"type": "text", "x": 40, "y": 17, "rot": 0, "text": "Crimson", "font": "crimson-bold",
         "size": 8},
        {"type": "text", "x": 40, "y": 30, "rot": 0, "text": "Pinyon", "font": "pinyon",
         "size": 10},
        {"type": "text", "x": 40, "y": 43, "rot": 0, "text": "STENCIL", "font": "stardos",
         "size": 7},
    ]  # fmt: skip
    out = _compose(objects, tmp_path)
    assert out["outside"] == [False, False, False]
    # each family draws its own letters: the same words in Plex Mono come out another size
    plex = _compose([dict(o, font="plex") for o in objects], tmp_path)
    assert all(abs(a["w"] - b["w"]) > 0.5 for a, b in zip(out["boxes"], plex["boxes"], strict=True))
    result = _convert(out["svg"], out["colours"], tmp_path)
    assert result["ignored"] == []
    x0, y0, x1, y1 = result["bounds_mm"]
    lefts = [40 - b["w"] / 2 for b in out["boxes"]]
    rights = [40 + b["w"] / 2 for b in out["boxes"]]
    assert abs(x0 - min(lefts)) <= 0.3, (x0, lefts)
    assert abs(x1 - max(rights)) <= 0.3, (x1, rights)
    assert y0 >= 9 - 0.3
    assert y1 <= 52 + 0.3


def test_a_design_naming_a_missing_font_falls_back_to_plex_mono(tmp_path: Path) -> None:
    objects = [
        {"type": "text", "text": "A", "font": "no-such-font"},
        {"type": "text", "text": "B", "font": "no-such-font-bold"},
        {"type": "text", "text": "C", "font": "line"},
    ]
    result = _check([{"version": 1, "objects": objects}], [], tmp_path)["designs"][0]
    assert [o["font"] for o in result["objects"]] == ["plex", "plex-bold", "line"]
    assert result["fonts"] == 2
    assert result["dropped"] == 0


BASICS = [
    "star", "heart", "diamond", "spade", "club", "crown",
    "bolt", "arrow", "check", "crosshair", "smiley", "note",
]  # fmt: skip
NATURE = [
    "sun", "moon", "flame", "flower", "paw", "cat",
    "leaf", "tree", "mountain", "snowflake", "wave",
]  # fmt: skip
OBJECTS = ["trophy", "dice", "rocket", "sword", "shield", "skull", "ghost", "anchor", "key"]
STAMP_IDS = BASICS + NATURE + OBJECTS


def test_every_stamp_stays_inside_its_box() -> None:
    stamps = json.loads(node("stamps.cjs"))
    assert [s["id"] for s in stamps] == STAMP_IDS
    assert len(stamps) == 32
    groups = {"basics": BASICS, "nature": NATURE, "objects": OBJECTS}
    assert [s["id"] for s in stamps if s["group"] in groups and s["id"] in groups[s["group"]]] == (
        STAMP_IDS
    )
    for stamp in stamps:
        assert stamp["name"]
        assert isinstance(stamp["evenodd"], bool)
        d = stamp["d"]
        assert re.fullmatch(r"[MLCZ0-9. -]+", d), stamp["id"]
        assert d.startswith("M"), stamp["id"]
        assert d.endswith("Z"), stamp["id"]
        numbers = [float(v) for v in re.findall(r"-?[0-9.]+", d)]
        assert len(numbers) % 2 == 0, stamp["id"]
        # every point and control point: a cubic lies inside the hull of its control points
        assert all(1.0 <= v <= 23.0 for v in numbers), (stamp["id"], min(numbers), max(numbers))
        xs, ys = numbers[0::2], numbers[1::2]
        assert max(xs) - min(xs) >= 12 or max(ys) - min(ys) >= 12, stamp["id"]  # bold, not tiny


# --------------------------------------------------------------------------------- the pattern

WINDOW = [2.0, 9.0, 78.0, 52.0]


def pattern(size: float, spacing: float, stamps: list[str]) -> list[dict[str, object]]:
    asked = {"window": WINDOW, "size": size, "spacing": spacing, "stamps": stamps}
    return json.loads(node("pattern.cjs", json.dumps(asked)))


@pytest.mark.parametrize(("size", "spacing"), [(8, 2), (6, 0), (12, 4), (5, 1.5), (30, 3)])
def test_a_pattern_fills_the_window_without_overlap(size: float, spacing: float) -> None:
    tiles = pattern(size, spacing, ["star", "heart", "bolt"])
    assert tiles
    half = size / 2
    for tile in tiles:
        x, y = float(tile["x"]), float(tile["y"])  # type: ignore[arg-type]
        assert WINDOW[0] <= x - half, tile
        assert x + half <= WINDOW[2], tile
        assert WINDOW[1] <= y - half, tile
        assert y + half <= WINDOW[3], tile
    for i, a in enumerate(tiles):
        for b in tiles[i + 1 :]:
            dx = abs(float(a["x"]) - float(b["x"]))  # type: ignore[arg-type]
            dy = abs(float(a["y"]) - float(b["y"]))  # type: ignore[arg-type]
            assert dx >= size + spacing - 1e-6 or dy >= size + spacing - 1e-6, (a, b)


def test_a_pattern_is_staggered_centred_and_takes_the_stamps_in_turn() -> None:
    tiles = pattern(8, 2, ["star", "heart"])
    rows: dict[float, list[float]] = {}
    for tile in tiles:
        rows.setdefault(round(float(tile["y"]), 6), []).append(float(tile["x"]))  # type: ignore[arg-type]
    ys = sorted(rows)
    assert len(ys) >= 3
    assert all(abs(b - a - 10) < 1e-6 for a, b in itertools.pairwise(ys))
    assert abs(min(rows[ys[1]]) - min(rows[ys[0]]) - 5) < 1e-6  # the second row is shifted
    xs = [float(t["x"]) for t in tiles]  # type: ignore[arg-type]
    left, right = min(xs) - 4 - WINDOW[0], WINDOW[2] - (max(xs) + 4)
    assert abs(left - right) < 1e-6
    top, bottom = ys[0] - 4 - WINDOW[1], WINDOW[3] - (ys[-1] + 4)
    assert abs(top - bottom) < 1e-6
    first_row = [t["stamp"] for t in tiles if abs(float(t["y"]) - ys[0]) < 1e-6]  # type: ignore[arg-type]
    assert first_row[:4] == ["star", "heart", "star", "heart"]
    second_row = [t["stamp"] for t in tiles if abs(float(t["y"]) - ys[1]) < 1e-6]  # type: ignore[arg-type]
    assert second_row[0] == "heart"


def test_a_pattern_takes_at_most_five_stamps_and_150_tiles() -> None:
    six = ["star", "heart", "bolt", "crown", "moon", "sun"]
    assert "sun" not in {t["stamp"] for t in pattern(8, 2, six)}
    assert len(pattern(1, 0, ["star"])) == 150
    assert pattern(8, 2, []) == []
    assert pattern(60, 2, ["star"]) == []  # bigger than the window: nothing


# ----------------------------------------------------------------- compose, through the converter

SQUARE = (
    '<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="10mm" height="10mm" '
    'viewBox="0 0 10 10"><g transform="translate(1 1)"><rect x="-1" y="-1" width="10" '
    'height="10" fill="#000000"/></g></svg>'
)
STAR = {"x": 16, "y": 21, "rot": 30, "w": 16, "h": 15.2, "stroke": 1}
DESIGN = [
    {"type": "text", "x": 40, "y": 30.5, "rot": 0, "text": "OK", "font": "plex-bold", "size": 10},
    {"type": "shape", "kind": "star", "filled": False, **STAR},
    {
        "type": "shape",
        "x": 62,
        "y": 18,
        "rot": 0,
        "kind": "round",
        "w": 20,
        "h": 10,
        "filled": True,
    },
    {
        "type": "draw",
        "x": 55,
        "y": 44,
        "rot": 0,
        "scale": 1,
        "pen": 1,
        "points": [[-10, -3], [-3, -1], [3, 1], [10, 3]],
    },
    {
        "type": "import",
        "x": 20,
        "y": 44,
        "rot": 0,
        "w": 8,
        "h": 8,
        "upload_id": "u0123456789abcdef",
        "name": "square.svg",
        "colours": ["#000000"],
        "natural_mm": [10, 10],
        "text": SQUARE,
    },
]


def _text_box() -> list[float]:
    """Where "OK" in Plex Mono Bold at 10 mm, centred on (40, 30.5), puts ink: from FreeType."""
    font = ImageFont.truetype(str(FONTS / "IBMPlexMono-Bold.ttf"), 1000)
    image = Image.new("L", (1800, 1400))
    ImageDraw.Draw(image).text((200, 1100), "OK", font=font, fill=255, anchor="ls")
    ink = image.point(lambda v: 255 if v >= 128 else 0).getbbox()
    assert ink is not None
    w, h = (ink[2] - ink[0]) / 100, (ink[3] - ink[1]) / 100
    return [40 - w / 2, 30.5 - h / 2, 40 + w / 2, 30.5 + h / 2]


def _star_box() -> list[float]:
    """The outlined star: its points fitted to the box less the stroke, turned, plus half the
    stroke all round (round joins)."""
    points = []
    for i in range(10):
        a = math.radians(-90 + i * 36)
        r = 0.381966 if i % 2 else 1.0
        points.append((r * math.cos(a), r * math.sin(a)))
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    gw, gh = STAR["w"] - STAR["stroke"], STAR["h"] - STAR["stroke"]
    fitted = [
        (
            (x - min(xs)) / (max(xs) - min(xs)) * gw - gw / 2,
            (y - min(ys)) / (max(ys) - min(ys)) * gh - gh / 2,
        )
        for x, y in points
    ]
    t = math.radians(STAR["rot"])
    turned = [
        (
            STAR["x"] + x * math.cos(t) - y * math.sin(t),
            STAR["y"] + x * math.sin(t) + y * math.cos(t),
        )
        for x, y in fitted
    ]
    half = STAR["stroke"] / 2
    return [
        min(p[0] for p in turned) - half,
        min(p[1] for p in turned) - half,
        max(p[0] for p in turned) + half,
        max(p[1] for p in turned) + half,
    ]


EXPECTED = {
    "text": _text_box,
    "star": _star_box,
    "round": lambda: [52.0, 13.0, 72.0, 23.0],
    "draw": lambda: [44.5, 40.5, 65.5, 47.5],
    "import": lambda: [16.0, 40.0, 24.0, 48.0],
}
NAMES = ["text", "star", "round", "draw", "import"]


def _compose(objects: list[dict], tmp_path: Path) -> dict:
    source = tmp_path / "design.json"
    source.write_text(json.dumps({"objects": objects}), encoding="utf-8")
    return json.loads(node("compose.cjs", str(source)))


def _convert(svg: str, colours: list[str], tmp_path: Path) -> dict:
    pytest.importorskip("svgelements")
    params = {
        "cx_mm": 40,
        "cy_mm": 30.5,
        "width_mm": 80,
        "height_mm": 61,
        "rotation_deg": 0,
        "colours": colours,
        "material": None,
    }
    runner = ChildRunner(work_dir=tmp_path, timeout_s=120.0)
    result, profile = runner.convert(svg.encode("utf-8"), params, read_station_settings(EXAMPLE))
    assert result["refusal"] is None, result["refusal"]
    assert profile is not None
    return result


def _close(found: list[float], expected: list[float]) -> bool:
    return all(abs(a - b) <= 0.3 for a, b in zip(found, expected, strict=True))


def test_the_composed_file_uses_only_what_the_converter_accepts(tmp_path: Path) -> None:
    out = _compose(DESIGN, tmp_path)
    svg = out["svg"]
    assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm"')
    tags = set(re.findall(r"<([a-z]+)", svg))
    assert tags <= {"svg", "g", "path", "rect", "ellipse", "circle", "line", "polygon"}, tags
    for word in ("<text", "style", "opacity", "__W__", "__H__", "<?xml"):
        assert word not in svg, word
    for number in re.findall(r"-?\d+\.\d+", svg):
        assert len(number.split(".")[1]) <= 3, number
    assert not re.search(r"\d[eE][+-]?\d", svg)
    assert set(re.findall(r'(?:fill|stroke)="(#[0-9a-f]{6})"', svg)) == {"#000000"}
    assert out["colours"] == ["#000000"]
    assert out["outside"] == [False] * len(DESIGN)


@pytest.mark.parametrize("name", NAMES)
def test_each_object_lands_where_the_design_put_it(name: str, tmp_path: Path) -> None:
    out = _compose([DESIGN[NAMES.index(name)]], tmp_path)
    result = _convert(out["svg"], out["colours"], tmp_path)
    expected = EXPECTED[name]()
    assert _close(result["bounds_mm"], expected), (result["bounds_mm"], expected)


def test_the_whole_design_converts_without_a_refusal(tmp_path: Path) -> None:
    out = _compose(DESIGN, tmp_path)
    result = _convert(out["svg"], out["colours"], tmp_path)
    boxes = [EXPECTED[name]() for name in NAMES]
    expected = [
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    ]
    assert _close(result["bounds_mm"], expected), (result["bounds_mm"], expected)
    assert result["ignored"] == []
    assert result["engraved_shapes"] >= 5


# -------------------------------------------------------------------------------- the starters

FACES = [
    {"width_mm": 80, "height_mm": 61, "window_mm": [2, 9, 78, 52]},
    {"width_mm": 60, "height_mm": 40, "window_mm": [4, 4, 56, 36]},
]


def _starters(face: dict) -> list[dict]:
    return json.loads(node("starters.cjs", json.dumps(face)))


@pytest.mark.parametrize("face", FACES)
def test_every_starter_composes_inside_the_engrave_window(face: dict) -> None:
    starters = _starters(face)
    assert [s["id"] for s in starters] == ["text", "title", "monogram", "border"]
    for starter in starters:
        assert starter["objects"], starter["id"]
        assert not any(starter["outside"]), (starter["id"], starter["outside"])
        svg = starter["svg"]
        assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg"'), starter["id"]
        assert "<text" not in svg, starter["id"]
        assert "style" not in svg, starter["id"]
        main = starter["main"]
        assert starter["objects"][main]["type"] == "text"
        words = "AB" if starter["id"] == "monogram" else "Your text"
        assert starter["objects"][main]["text"] == words


@pytest.mark.parametrize("index", range(4))
def test_every_starter_converts_without_a_refusal(index: int, tmp_path: Path) -> None:
    starter = _starters(FACES[0])[index]
    result = _convert(starter["svg"], ["#000000"], tmp_path)
    x0, y0, x1, y1 = result["bounds_mm"]
    found = (starter["id"], result["bounds_mm"])
    assert x0 >= 2 - 0.3, found
    assert x1 <= 78 + 0.3, found
    assert y0 >= 9 - 0.3, found
    assert y1 <= 52 + 0.3, found


# ------------------------------------------------------------------------------- curved text

ROW = "HHHHH"  # an H fills its ink box, so its four corners are the glyph's extremes


def _h_metrics(size: float) -> tuple[float, float, float, float]:
    """The H of Plex Mono Bold at `size` mm, from FreeType: advance, ink left, ink right and
    capital height, in mm from the glyph's origin on the baseline."""
    font = ImageFont.truetype(str(FONTS / "IBMPlexMono-Bold.ttf"), 1000)
    image = Image.new("L", (1600, 1400))
    ImageDraw.Draw(image).text((300, 1100), "H", font=font, fill=255, anchor="ls")
    ink = image.point(lambda v: 255 if v >= 128 else 0).getbbox()
    assert ink is not None
    k = size / 1000
    return font.getlength("H") * k, (ink[0] - 300) * k, (ink[2] - 300) * k, (1100 - ink[1]) * k


def _bent_box(size: float, arc: float, x: float, y: float) -> list[float]:
    """Where a bent row of H lands: each glyph upright along the tangent of a circle whose arc
    length is the line's width, the ink box centred on (x, y)."""
    advance, left, right, cap = _h_metrics(size)
    width = advance * len(ROW)
    theta = math.radians(arc)
    sign = 1 if theta > 0 else -1
    radius = width / abs(theta)
    points = []
    for i in range(len(ROW)):
        phi = ((i + 0.5) * advance - width / 2) / radius
        px = width / 2 + radius * math.sin(phi)
        py = sign * radius - sign * radius * math.cos(phi)  # the baseline at y = 0
        c, s = math.cos(sign * phi), math.sin(sign * phi)
        for gx in (left - advance / 2, right - advance / 2):
            for gy in (-cap, 0.0):
                points.append((px + gx * c - gy * s, py + gx * s + gy * c))
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    return [x - w / 2, y - h / 2, x + w / 2, y + h / 2]


def _bent(arc: float, **extra: object) -> dict:
    return {"type": "text", "x": 40, "y": 30, "rot": 0, "text": ROW, "font": "plex-bold",
            "size": 9, "arc": arc, **extra}  # fmt: skip


@pytest.mark.parametrize("arc", [90, -120, 200])
def test_bent_text_converts_where_the_arc_puts_it(arc: float, tmp_path: Path) -> None:
    out = _compose([_bent(arc)], tmp_path)
    assert out["svg"].count("<path") == 1
    expected = _bent_box(9, arc, 40, 30)
    result = _convert(out["svg"], out["colours"], tmp_path)
    assert _close(result["bounds_mm"], expected), (result["bounds_mm"], expected)
    box = out["boxes"][0]  # the selection wraps the bent ink
    assert abs(box["w"] - (expected[2] - expected[0])) <= 0.05
    assert abs(box["h"] - (expected[3] - expected[1])) <= 0.05


def _path_points(svg: str) -> list[tuple[float, float]]:
    d = re.search(r' d="([^"]+)"', svg)
    assert d is not None
    numbers = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", d.group(1))]
    return list(zip(numbers[0::2], numbers[1::2], strict=True))


@pytest.mark.parametrize("arc", [120, -120])
def test_a_positive_arc_arches_up_and_a_negative_one_hangs(arc: float, tmp_path: Path) -> None:
    points = _path_points(_compose([_bent(arc)], tmp_path)["svg"])
    xs = [p[0] for p in points]
    middle = (min(xs) + max(xs)) / 2
    centre = [p[1] for p in points if abs(p[0] - middle) < 2]
    ends = [p[1] for p in points if abs(p[0] - middle) > (max(xs) - min(xs)) * 0.4]
    if arc > 0:  # y runs down: the middle is higher, so smaller
        assert min(centre) < min(ends) - 1
    else:
        assert max(centre) > max(ends) + 1


def test_straight_text_is_unchanged_by_the_new_fields(tmp_path: Path) -> None:
    plain = _compose([DESIGN[0]], tmp_path)["svg"]
    assert _compose([dict(DESIGN[0], arc=0, spacing=0, align="center")], tmp_path)["svg"] == plain


def test_bent_lines_spacing_and_alignment_convert(tmp_path: Path) -> None:
    text = "HELLO\nWORLD 42"
    objects = [
        _bent(150, text=text, align="left", spacing=0.1, size=5, y=22),
        _bent(-90, text=text, align="right", size=6, y=42),
    ]
    out = _compose(objects, tmp_path)
    assert out["outside"] == [False, False]
    result = _convert(out["svg"], out["colours"], tmp_path)
    assert result["ignored"] == []
    wide = _compose([dict(objects[0], arc=0, spacing=0.3)], tmp_path)["boxes"][0]
    narrow = _compose([dict(objects[0], arc=0, spacing=0)], tmp_path)["boxes"][0]
    assert wide["w"] > narrow["w"] + 5  # spacing is a share of the em, between letters


# ----------------------------------------------------------------------------- Line lettering

LINE = {"type": "text", "x": 40, "y": 30.5, "rot": 0, "text": "HO 42", "font": "line", "size": 10}


def test_line_text_composes_as_round_strokes_and_converts(tmp_path: Path) -> None:
    out = _compose([dict(LINE, pen=0.6)], tmp_path)
    svg = out["svg"]
    assert svg.count("<path") == 1
    for attr in ('fill="none"', 'stroke="#000000"', 'stroke-width="0.6"',
                 'stroke-linecap="round"', 'stroke-linejoin="round"'):  # fmt: skip
        assert attr in svg, attr
    assert "Z" not in re.search(r' d="([^"]+)"', svg).group(1)  # open strokes, no outlines
    # capitals 0.698 em tall, from the station's own glyphs: "HO 42" is 4 + 4 + 2 + 4 + 4 units
    # of ink and four gaps of 1.5, on a 6-unit capital, plus the pen's round ends all round
    cap = 10 * 0.698
    width = cap * (18 + 4 * 1.5) / 6 + 0.6
    height = cap + 0.6
    box = out["boxes"][0]
    assert abs(box["w"] - width) < 0.01, box
    assert abs(box["h"] - height) < 0.01, box
    result = _convert(svg, out["colours"], tmp_path)
    expected = [40 - width / 2, 30.5 - height / 2, 40 + width / 2, 30.5 + height / 2]
    assert _close(result["bounds_mm"], expected), (result["bounds_mm"], expected)


def test_line_text_bends_and_draws_small_letters_as_capitals(tmp_path: Path) -> None:
    lower = _compose([dict(LINE, text="ho")], tmp_path)["svg"]
    assert lower == _compose([dict(LINE, text="HO")], tmp_path)["svg"]
    bent = _compose([dict(LINE, arc=120, text="ENGRAVED")], tmp_path)
    assert bent["outside"] == [False]
    result = _convert(bent["svg"], bent["colours"], tmp_path)
    box = bent["boxes"][0]
    found = result["bounds_mm"]
    assert abs((found[2] - found[0]) - box["w"]) <= 0.3
    assert abs((found[3] - found[1]) - box["h"]) <= 0.3


# ---------------------------------------------------------------------------------- snapping


def _snap(boxes: list[list[float]], tmp_path: Path) -> dict:
    source = tmp_path / "snap.json"
    face = {"width_mm": 80, "height_mm": 61, "window_mm": [2, 9, 78, 52]}
    objects = [
        {"id": "a", "type": "shape", "kind": "rect", "x": 20, "y": 20, "rot": 0, "w": 10,
         "h": 6, "filled": True, "stroke": 1},
        {"id": "b", "type": "shape", "kind": "rect", "x": 60, "y": 40, "rot": 90, "w": 10,
         "h": 4, "filled": True, "stroke": 1},
        {"id": "m", "type": "stamp", "x": 40, "y": 30, "rot": 0, "stamp": "star", "size": 8},
    ]  # fmt: skip
    data = {"face": face, "objects": objects, "moving": "m", "boxes": boxes}
    source.write_text(json.dumps(data), encoding="utf-8")
    return json.loads(node("snap.cjs", str(source)))


def test_snap_candidates_are_the_centre_the_inset_window_and_the_other_objects(
    tmp_path: Path,
) -> None:
    found = _snap([], tmp_path)["candidates"]
    xs = sorted((round(c["v"], 3), c["to"]) for c in found["x"])
    ys = sorted((round(c["v"], 3), c["to"]) for c in found["y"])
    # the face's centre; the window [2, 9, 78, 52] inset 1.5 mm; a (15..25, 17..23) and b,
    # turned a quarter, (58..62, 35..45); never the moving object itself
    assert xs == sorted([(40, "centre"), (3.5, "edge"), (76.5, "edge"), (15, "any"), (20, "any"),
                         (25, "any"), (58, "any"), (60, "any"), (62, "any")])  # fmt: skip
    assert ys == sorted([(30.5, "centre"), (10.5, "edge"), (50.5, "edge"), (17, "any"), (20, "any"),
                         (23, "any"), (35, "any"), (40, "any"), (45, "any")])  # fmt: skip


def test_snap_moves_to_the_nearest_line_within_a_millimetre(tmp_path: Path) -> None:
    boxes = [
        [35.6, 26.2, 43.6, 34.2],  # centre (39.6, 30.2): to the face's centre lines
        [4.1, 46.5, 12.1, 50.0],  # left edge 0.6 from the inset window, bottom 0.5 from it
        [25.8, 60.0, 33.8, 61.0],  # left edge 0.8 right of a's right edge; nothing in y
        [44.0, 13.0, 52.0, 15.0],  # nothing near: free
        [39.3, 2.0, 40.3, 3.0],  # a centre may snap to the face's centre, an edge may not
    ]
    snaps = _snap(boxes, tmp_path)["snaps"]
    rounded = [{k: (round(v, 3) if v is not None else None) for k, v in s.items()} for s in snaps]
    assert rounded[0] == {"dx": 0.4, "dy": 0.3, "gx": 40, "gy": 30.5}
    assert rounded[1] == {"dx": -0.6, "dy": 0.5, "gx": 3.5, "gy": 50.5}
    assert rounded[2] == {"dx": -0.8, "dy": 0, "gx": 25, "gy": None}
    assert rounded[3] == {"dx": 0, "dy": 0, "gx": None, "gy": None}
    assert rounded[4]["gx"] == 40
    assert rounded[4]["dx"] == 0.2


def test_the_nature_and_objects_stamps_convert_at_8_mm(tmp_path: Path) -> None:
    objects = [
        {"type": "stamp", "stamp": s, "x": 9 + (i % 8) * 9, "y": 18 + (i // 8) * 12, "rot": 0,
         "size": 8}
        for i, s in enumerate(NATURE + OBJECTS)
    ]  # fmt: skip
    out = _compose(objects, tmp_path)
    assert out["outside"] == [False] * 20
    result = _convert(out["svg"], out["colours"], tmp_path)
    assert result["ignored"] == []
    x0, y0, x1, y1 = result["bounds_mm"]  # the 8 mm boxes span x 5 to 76, y 14 to 46
    assert x0 >= 5 - 0.3
    assert x1 <= 76 + 0.3
    assert y0 >= 14 - 0.3
    assert y1 <= 46 + 0.3


# ------------------------------------------------- loaded designs are untrusted, and the label

UPLOAD = "u0123456789abcdef"
GOOD_IMPORT = {
    "type": "import", "x": 40, "y": 30, "rot": 0, "w": 20, "h": 10, "upload_id": UPLOAD,
    "name": "logo.svg", "svg": "<svg/>", "colours": ["#ff0000"],
}  # fmt: skip


def _check(designs: list, labels: list, tmp_path: Path) -> dict:
    d = tmp_path / "designs.json"
    d.write_text(json.dumps(designs), encoding="utf-8")
    t = tmp_path / "labels.json"
    t.write_text(json.dumps(labels), encoding="utf-8")
    return json.loads(node("design_check.cjs", str(d), str(t)))


def test_a_damaged_design_loads_nothing_and_says_so(tmp_path: Path) -> None:
    out = _check([None, "text", 7, [], {"objects": "abc"}, {"objects": {"0": {}}}], [], tmp_path)
    for result in out["designs"]:
        assert result["objects"] == []
        assert result["damaged"] is True


def test_a_design_keeps_what_fits_and_counts_what_it_drops(tmp_path: Path) -> None:
    objects = [
        {"type": "text", "text": "HI", "x": 40, "y": 30},
        None,
        "a string",
        {"type": "script"},
        {"type": "shape", "kind": "pentagram"},
        {"type": "stamp", "stamp": "no-such-stamp"},
        {"type": "stamp", "stamp": 7},
        {"type": "text", "text": 42},
        dict(GOOD_IMPORT, upload_id="../../jobs/x/cancel"),
        dict(GOOD_IMPORT, upload_id="u0123456789ABCDEF"),
        dict(GOOD_IMPORT, svg=None),
        GOOD_IMPORT,
        {"type": "stamp", "stamp": "star", "size": 12},
    ]
    out = _check([{"version": 1, "objects": objects}], [], tmp_path)
    result = out["designs"][0]
    assert [o["type"] for o in result["objects"]] == ["text", "import", "stamp"]
    assert result["dropped"] == 9
    assert result["stamps"] == 1  # a stamp this page no longer offers is said apart
    assert result["fonts"] == 0
    assert result["damaged"] is False
    assert result["objects"][1]["upload_id"] == UPLOAD


def test_loaded_numbers_and_strings_are_bounded(tmp_path: Path) -> None:
    huge = 1e300
    objects = [
        {"type": "text", "text": "A" * 5000, "x": huge, "y": -huge, "rot": huge, "font": "evil",
         "size": huge, "arc": huge, "spacing": huge, "pen": huge},
        {"type": "shape", "kind": "rect", "x": 1, "y": 1, "w": huge, "h": huge, "stroke": huge},
        {"type": "stamp", "stamp": "star", "x": 1, "y": 1, "size": huge},
        {"type": "draw", "x": 1, "y": 1, "pen": 1, "scale": huge,
         "points": [[huge, -huge]] * 30000},
        dict(GOOD_IMPORT, w=huge, h=huge, name="N" * 5000),
    ]  # fmt: skip
    out = _check([{"objects": objects}], [], tmp_path)
    text, shape, stamp, draw, imp = out["designs"][0]["objects"]
    for o in (text, shape, stamp, draw, imp):
        assert -1000 <= o["x"] <= 1000
        assert -1000 <= o["y"] <= 1000
        assert -180 < o["rot"] <= 180
    assert len(text["text"]) <= 200
    assert text["font"] in ("plex", "plex-bold", "line")
    assert text["size"] <= 80
    assert shape["w"] <= 1000
    assert shape["h"] <= 1000
    assert stamp["size"] <= 1000
    assert len(draw["points"]) <= 10000
    assert draw["scale"] <= 100
    assert all(abs(v) <= 1000 for p in draw["points"] for v in p)
    assert imp["w"] <= 1000
    assert imp["h"] <= 1000
    assert len(imp["name"]) <= 200


def test_loaded_ids_are_unique_and_plain(tmp_path: Path) -> None:
    objects = [
        {"type": "stamp", "stamp": "star", "id": "o1"},
        {"type": "stamp", "stamp": "star", "id": "o1"},
        {"type": "stamp", "stamp": "star", "id": '"><img src=x onerror=alert(1)>'},
        {"type": "stamp", "stamp": "star", "id": "x" * 500},
        {"type": "stamp", "stamp": "star"},
    ]
    out = _check([{"objects": objects}], [], tmp_path)
    ids = [o["id"] for o in out["designs"][0]["objects"]]
    assert len(ids) == 5
    assert len(set(ids)) == 5
    assert ids[0] == "o1"
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{1,40}", i) for i in ids)


def test_a_design_holds_at_most_max_objects(tmp_path: Path) -> None:
    objects = [{"type": "stamp", "stamp": "star", "x": 40, "y": 30}] * 1000
    out = _check([{"objects": objects}], [], tmp_path)
    assert 150 <= out["max_objects"] < 1000
    assert len(out["designs"][0]["objects"]) == out["max_objects"]
    assert out["designs"][0]["dropped"] == 1000 - out["max_objects"]


def test_the_label_is_plain_ascii_without_the_person_fixing_it(tmp_path: Path) -> None:
    texts = [
        "José ★",
        "★★",
        "",
        "\n\n",
        "Straße Øl Æble Œuvre Łódź",
        "Ça va?\nOui",
        "W" * 100,
        "A" * 79 + " B",
        "naïve café",
    ]
    out = _check([], texts, tmp_path)["labels"]
    assert out[0] == "Jose"
    assert out[1:4] == ["", "", ""]
    assert out[4] == "Strasse Ol AEble OEuvre Lodz"
    assert out[5] == "Ca va? Oui"
    assert out[6] == "W" * 80
    assert out[7] == "A" * 79
    assert out[8] == "naive cafe"
    for label in out:
        assert len(label) <= 80
        assert all(" " <= c <= "~" for c in label)
        assert label == label.strip()


# ------------------------------------------------------------- the selection box and the turn


def _selection(
    frames: list, turns: list, tmp_path: Path, hits: list | None = None, knobs: list | None = None
) -> dict:
    source = tmp_path / "selection.json"
    data = {"frames": frames, "turns": turns, "hits": hits or [], "knobs": knobs or []}
    source.write_text(json.dumps(data), encoding="utf-8")
    return json.loads(node("selection.cjs", str(source)))


@pytest.mark.parametrize("px", [0.27, 0.12, 0.05])  # mm per pixel: phone, desktop, zoomed
@pytest.mark.parametrize(("w", "h"), [(0, 0), (2, 1.2), (5, 3), (40, 1), (60, 30)])
def test_handles_are_never_closer_than_56_px_and_the_knob_keeps_off_them(
    w: float, h: float, px: float, tmp_path: Path
) -> None:
    f = _selection([[w, h, px]], [], tmp_path)["frames"][0]
    # the box is padded outwards, never drawn inside the object
    assert f["hw"] >= w / 2
    assert f["hh"] >= h / 2
    # neighbouring corner handles, on screen
    assert 2 * f["hw"] / px >= 56 - 1e-6
    assert 2 * f["hh"] / px >= 56 - 1e-6
    # the knob stands gap off the middle of an edge: from a corner of that edge it is
    assert math.hypot(f["hw"], f["gap"]) / px >= 56
    # and a hit circle of 22 px round each never reaches another
    assert f["gap"] / px >= 44


@pytest.mark.parametrize("px", [0.27, 0.12, 0.05, 0.02])  # phone, desktop, zoomed, 6x
@pytest.mark.parametrize(("w", "h"), [(0, 0), (2, 1.2), (5, 3), (40, 1), (60, 30)])
def test_a_handle_is_hit_outwards_from_the_box_never_over_the_object(
    w: float, h: float, px: float, tmp_path: Path
) -> None:
    """A drag that starts on the object moves it: a corner's hit area reaches outwards, and back
    into the box only as far as the visible handle (6 px), which is the box's padding."""
    corners = [[-1, -1], [1, -1], [1, 1], [-1, 1]]
    out = _selection([[w, h, px]], [], tmp_path, hits=[[*c, px] for c in corners])
    f = out["frames"][0]
    for (sx, sy), hit in zip(corners, out["hits"], strict=True):
        assert hit["width"] / px >= 44 - 1e-6
        assert hit["height"] / px >= 44 - 1e-6
        xs = sorted(sx * f["hw"] + v for v in (hit["x"], hit["x"] + hit["width"]))
        ys = sorted(sy * f["hh"] + v for v in (hit["y"], hit["y"] + hit["height"]))
        inner_x = xs[0] if sx > 0 else xs[1]
        inner_y = ys[0] if sy > 0 else ys[1]
        # no nearer the centre than the object's own edge, or 22 px when it is tiny
        assert abs(inner_x) >= max(w / 2, 22 * px) - 1e-9
        assert abs(inner_y) >= max(h / 2, 22 * px) - 1e-9
        # the visible handle, 12 px round the corner, is inside it
        assert xs[0] <= sx * f["hw"] - 6 * px + 1e-9
        assert xs[1] >= sx * f["hw"] + 6 * px - 1e-9
        assert ys[0] <= sy * f["hh"] - 6 * px + 1e-9
        assert ys[1] >= sy * f["hh"] + 6 * px - 1e-9
        # and it keeps off the knob's hit circle of 22 px, above or below the box
        for side in (-1, 1):
            kx, ky = 0.0, side * (f["hh"] + f["gap"])
            nx, ny = min(max(kx, xs[0]), xs[1]), min(max(ky, ys[0]), ys[1])
            assert math.hypot(nx - kx, ny - ky) / px >= 22 - 1e-6


def test_the_knob_turns_by_the_pointer_s_change_of_angle_on_either_side(tmp_path: Path) -> None:
    """Below the box (near the work area's top) the knob must not jump the object by 180 degrees."""
    knobs = [
        [0, [0, 10], [0, 10]],  # pressed below the box, not moved yet: no turn
        [0, [0, 10], [-10, 10]],  # below, a quarter turn of the pointer clockwise
        [30, [0, -10], [10, -10]],  # above
        [170, [0, -10], [10, -10]],  # past 180 comes round to -175
    ]
    out = _selection([], [], tmp_path, knobs=knobs)["knobs"]
    assert out == pytest.approx([0, 45, 75, -145])


def test_the_turn_steps_go_to_the_next_whole_15_degrees(tmp_path: Path) -> None:
    cases = [[0, 1], [0, -1], [7, 1], [7, -1], [15, -1], [-7, 1], [165, 1], [180, 1], [-165, -1]]
    out = _selection([], cases, tmp_path)["turns"]
    assert out == [15, -15, 15, 0, 0, 0, 180, -165, 180]


# ------------------------------------------------------------------------------ the rough time

HATCH = {
    "kind": "hatch",
    "power_pct": 50.0,
    "speed_mm_s": 1200.0,
    "frequency_khz": 45.0,
    "line_spacing_mm": 0.04,
    "angle_deg": 45.0,
    "bidirectional": True,
}
LIMITS = {"max_seconds": 300.0, "jump_speed_mm_s": 2000.0}
RECT_MASK = {"width": 300, "height": 200, "mm": 0.05, "rects": [[40, 40, 240, 140]]}  # 10 x 5 mm


def _rough(cases: list[dict], tmp_path: Path) -> list[dict]:
    source = tmp_path / "rough.json"
    source.write_text(json.dumps(cases), encoding="utf-8")
    return json.loads(node("rough.cjs", str(source)))


def test_coverage_counts_the_area_and_what_the_lines_cross(tmp_path: Path) -> None:
    two = {"width": 80, "height": 30, "mm": 0.1, "rects": [[0, 0, 20, 20], [40, 0, 60, 20]]}
    out = _rough([{"mask": two, "angle": 0, "passes": [], "limits": LIMITS}], tmp_path)[0]
    cov = out["coverage"]
    assert cov["area"] == pytest.approx(8.0)  # two squares of 2 x 2 mm
    assert cov["span"] == pytest.approx(12.0)  # each line runs 6 mm, the gap between included
    assert cov["across"] == pytest.approx(2.0)
    assert cov["ends"] == pytest.approx(0.0)
    assert out["seconds"] is None  # no passes: nothing to judge


def test_the_rough_time_is_the_hatch_length_over_the_speed_plus_the_moves(tmp_path: Path) -> None:
    both = {"mask": RECT_MASK, "angle": 45, "passes": [HATCH], "limits": LIMITS}
    one_way = {**both, "passes": [{**HATCH, "bidirectional": False}]}
    two = {**both, "passes": [HATCH, {**HATCH, "speed_mm_s": 600.0}]}
    out = _rough([both, one_way, two], tmp_path)
    mark = 50 / 0.04 / 1200  # 50 mm² of hatch at 0.04 mm is 1250 mm of line
    assert out[0]["coverage"]["area"] == pytest.approx(50.0)
    assert mark < out[0]["seconds"] < mark + 0.1  # the moves are a small allowance
    # one way, every line runs back to its start with the laser off
    back = out[0]["coverage"]["span"] / 0.04 / 2000
    assert out[1]["seconds"] - out[0]["seconds"] == pytest.approx(back)
    # each pass adds its own
    assert out[2]["seconds"] == pytest.approx(2 * out[0]["seconds"] + mark, rel=0.01)


@pytest.mark.parametrize(
    "passes",
    [
        [],
        [{**HATCH, "kind": "contour"}],
        [HATCH, {**HATCH, "kind": "contour"}],
        [{**HATCH, "kind": "spiral"}],
        [{**HATCH, "line_spacing_mm": 0}],
        [{**HATCH, "speed_mm_s": None}],
        [{**HATCH, "angle_deg": "45"}],
    ],
)
def test_the_rough_time_shows_nothing_rather_than_a_wrong_number(
    passes: list, tmp_path: Path
) -> None:
    cases = [{"mask": RECT_MASK, "passes": passes, "limits": LIMITS}]
    cases.append({"mask": RECT_MASK, "passes": [HATCH], "limits": {"max_seconds": 300}})
    out = _rough(cases, tmp_path)
    assert out[0]["seconds"] is None
    assert out[1]["seconds"] is None  # no jump speed


def test_an_empty_design_takes_no_time(tmp_path: Path) -> None:
    empty = {**RECT_MASK, "rects": []}
    out = _rough([{"mask": empty, "passes": [HATCH], "limits": LIMITS}], tmp_path)
    assert out[0]["seconds"] == 0


# ------------------------------------------------------------------------------------ mirrors

TRIANGLE = {"type": "shape", "kind": "triangle", "x": 30, "y": 30, "rot": 30, "w": 20, "h": 16}
TRIANGLE.update({"filled": True, "stroke": 0.8})
STROKE = {"type": "draw", "x": 50, "y": 30, "rot": 30, "scale": 1, "pen": 1}
STROKE["points"] = [[-10, -4], [10, 5]]


def _placed(points: list, o: dict, sx: float, sy: float) -> list[tuple[float, float]]:
    """Points of an object's own frame, mirrored, turned and moved as the design says."""
    t = math.radians(o["rot"])
    out = []
    for px, py in points:
        x, y = px * sx, py * sy
        out.append(
            (o["x"] + x * math.cos(t) - y * math.sin(t), o["y"] + x * math.sin(t) + y * math.cos(t))
        )
    return out


def _bounds(points: list[tuple[float, float]], pad: float = 0.0) -> list[float]:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]


def _triangle_bounds(sx: float, sy: float) -> list[float]:
    w, h = TRIANGLE["w"], TRIANGLE["h"]
    local = [(0, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]
    return _bounds(_placed(local, TRIANGLE, sx, sy))


def _stroke_bounds(sx: float, sy: float) -> list[float]:
    # the box is centred on the points' middle, half a millimetre down here
    local = [(-10, -4.5), (10, 4.5)]
    return _bounds(_placed(local, STROKE, sx, sy), STROKE["pen"] / 2)


MIRRORS = [
    # the triangle is the same left and right, so only its upside-down mirrors move its ink
    ("shape-y", TRIANGLE, _triangle_bounds, False, True),
    ("shape-xy", TRIANGLE, _triangle_bounds, True, True),
    ("draw-x", STROKE, _stroke_bounds, True, False),
    ("draw-y", STROKE, _stroke_bounds, False, True),
]


@pytest.mark.parametrize(
    ("obj", "expected", "flip_x", "flip_y"), [m[1:] for m in MIRRORS], ids=[m[0] for m in MIRRORS]
)
def test_a_mirrored_object_converts_where_the_mirror_puts_it(
    obj: dict, expected: Callable, flip_x: bool, flip_y: bool, tmp_path: Path
) -> None:
    flipped = {**obj, "flipX": flip_x, "flipY": flip_y}
    out = _compose([flipped], tmp_path)
    assert "scale(" in out["svg"]
    result = _convert(out["svg"], out["colours"], tmp_path)
    want = expected(-1 if flip_x else 1, -1 if flip_y else 1)
    assert _close(result["bounds_mm"], want), (result["bounds_mm"], want)
    # the mirror moves the ink: without it the bounds are elsewhere
    assert not _close(want, expected(1, 1))
    # the box the editor draws, checks and snaps with is the same either way
    assert out["boxes"][0] == _compose([obj], tmp_path)["boxes"][0]


def test_a_mirror_is_kept_only_when_set(tmp_path: Path) -> None:
    designs = [
        {"objects": [{**TRIANGLE, "id": "a", "flipX": True, "flipY": False}]},
        {"objects": [{**TRIANGLE, "id": "b", "flipX": "yes", "flipY": 1}]},
    ]
    out = _check(designs, [], tmp_path)["designs"]
    assert out[0]["objects"][0]["flipX"] is True
    assert "flipY" not in out[0]["objects"][0]
    assert "flipX" not in out[1]["objects"][0]
    assert "flipY" not in out[1]["objects"][0]


# ------------------------------------------------------------------- align to the engrave area

# a face whose engrave window is off its centre, so the window's middle is not the face's
ALIGN_FACE = {"width_mm": 80, "height_mm": 61, "window_mm": [2, 12, 70, 52]}


def test_align_puts_edges_on_the_inset_window_and_centres_on_the_faces_lines(
    tmp_path: Path,
) -> None:
    square = {"type": "shape", "kind": "rect", "x": 30, "y": 20, "rot": 0, "w": 10, "h": 6}
    turned = {**square, "rot": 90}  # its box on the face is 6 wide and 10 tall
    source = tmp_path / "align.json"
    source.write_text(json.dumps({"face": ALIGN_FACE, "objects": [square, turned]}), "utf-8")
    flat, upright = json.loads(node("align.cjs", str(source)))
    # the edges: the window inset by 1.5 mm; the other way, the object stays put
    assert flat["left"] == {"x": 2 + 1.5 + 5, "y": 20}
    assert flat["right"] == {"x": 70 - 1.5 - 5, "y": 20}
    assert flat["top"] == {"x": 30, "y": 12 + 1.5 + 3}
    assert flat["bottom"] == {"x": 30, "y": 52 - 1.5 - 3}
    # centre and middle: the face's centre lines, not the window's (36 and 32)
    assert flat["centre"] == {"x": 40, "y": 20}
    assert flat["middle"] == {"x": 30, "y": 30.5}
    # a turned object lines up by the box it has on the face
    assert upright["left"]["x"] == pytest.approx(2 + 1.5 + 3)
    assert upright["top"]["y"] == pytest.approx(12 + 1.5 + 5)
    assert upright["bottom"]["y"] == pytest.approx(52 - 1.5 - 5)


def test_fit_inside_face_recovers_off_canvas_and_oversized_objects(tmp_path: Path) -> None:
    """Objects placed on a 200x200 mm lens (or larger than a 90x90 mm lens) move cleanly inside,
    while objects already inside stay untouched even if moved objects overlap them."""
    face = {"width_mm": 90, "height_mm": 90, "window_mm": [1, 1, 89, 89]}
    objects = [
        {"id": "o0", "type": "stamp", "x": 45, "y": 45, "rot": 0, "stamp": "heart", "size": 12},
        {
            "id": "o1",
            "type": "text",
            "x": 100,
            "y": 100,
            "rot": 0,
            "text": "HELLO",
            "font": "plex-bold",
            "size": 10,
        },
        {"id": "o2", "type": "stamp", "x": 140, "y": 120, "rot": 30, "stamp": "star", "size": 16},
        {
            "id": "o3",
            "type": "shape",
            "kind": "rect",
            "x": 100,
            "y": 100,
            "rot": 45,
            "w": 160,
            "h": 40,
            "filled": True,
            "stroke": 1,
        },
        {
            "id": "o4",
            "type": "shape",
            "kind": "rect",
            "x": -30,
            "y": 45,
            "rot": 0,
            "w": 20,
            "h": 10,
            "filled": True,
            "stroke": 1,
        },
    ]
    source = tmp_path / "fit_inside.json"
    source.write_text(json.dumps({"face": face, "objects": objects}), encoding="utf-8")
    out = json.loads(node("fit_inside.cjs", str(source)))
    items = out["items"]
    assert len(items) == len(objects)
    assert items[0]["before"] is False
    for original, res in zip(objects[1:], items[1:], strict=True):
        assert res["before"] is True, original["id"]
        assert res["after"] is False, (original["id"], res["moved"])
        assert res["moved"]["id"] == original["id"]
    # Oversized 160x40 rotated rectangle was scaled down so its rotated box fits inside 88x88 mm.
    assert items[3]["moved"]["w"] < 160

    fitted = out["fitted"]
    assert fitted["moved"] == 4
    assert fitted["outside"] == [False] * len(objects)
    assert [o["id"] for o in fitted["objects"]] == [o["id"] for o in objects]
    # Object already inside [1, 1, 89, 89] keeps its exact coordinates untouched.
    assert (fitted["objects"][0]["x"], fitted["objects"][0]["y"]) == (45, 45)


# --------------------------------------------------------------------------------------- grid


def test_with_the_grid_a_drag_goes_to_whole_millimetres_unless_a_guide_snaps(
    tmp_path: Path,
) -> None:
    face = {"width_mm": 80, "height_mm": 61, "window_mm": [2, 9, 78, 52]}
    moves = [
        {"x": 21.3, "y": 25.6, "w": 4, "h": 4},  # nowhere near a guide: whole millimetres
        {"x": 40.4, "y": 30.2, "w": 4, "h": 4},  # the face's centre lines: 40 and 30.5
        {"x": 6.1, "y": 17.8, "w": 4, "h": 4},  # its left edge near the inset window (3.5)
    ]
    source = tmp_path / "grid.json"
    source.write_text(json.dumps({"face": face, "moves": moves}), "utf-8")
    out = json.loads(node("grid.cjs", str(source)))
    assert out["step"] == 5
    assert out["moves"][0] == {"x": 21, "y": 26}
    assert out["moves"][1] == pytest.approx({"x": 40, "y": 30.5})
    assert out["moves"][2] == pytest.approx({"x": 5.5, "y": 18})


HALF = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="10mm" height="10mm" viewBox="0 0 10 10">'
    '<rect x="0" y="0" width="5" height="10" fill="#000000"/></svg>'
)


def test_a_mirrored_import_converts_where_the_mirror_puts_it(tmp_path: Path) -> None:
    half = {"type": "import", "x": 20, "y": 30, "rot": 0, "w": 8, "h": 8}
    half.update({"upload_id": "u0123456789abcdef", "name": "half.svg", "colours": ["#000000"]})
    half.update({"natural_mm": [10, 10], "text": HALF})
    plain = _convert(_compose([dict(half)], tmp_path)["svg"], ["#000000"], tmp_path)
    assert _close(plain["bounds_mm"], [16, 26, 20, 34])  # the ink is the left half
    out = _compose([{**half, "flipX": True}], tmp_path)
    mirrored = _convert(out["svg"], out["colours"], tmp_path)
    assert _close(mirrored["bounds_mm"], [20, 26, 24, 34]), mirrored["bounds_mm"]


def test_mirrored_text_converts_where_the_mirror_puts_it(tmp_path: Path) -> None:
    text = {"type": "text", "x": 40, "y": 30, "text": "L", "font": "plex-bold", "size": 12}
    plain = _convert(_compose([{**text, "rot": 0}], tmp_path)["svg"], ["#000000"], tmp_path)
    points = [
        (float(a), float(b))
        for p in plain["paths"]
        for a, b in re.findall(r"(-?\d+(?:\.\d+)?)[ ,](-?\d+(?:\.\d+)?)", p["d"])
    ]
    # the box is centred on (40, 30): mirror the plain ink about it, then turn it 30 degrees
    box = plain["bounds_mm"]
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    assert abs(cx - 40) < 0.05
    assert abs(cy - 30) < 0.05
    t = math.radians(30)
    want = _bounds(
        [
            (
                40 + -(x - 40) * math.cos(t) - (y - 30) * math.sin(t),
                30 + -(x - 40) * math.sin(t) + (y - 30) * math.cos(t),
            )
            for x, y in points
        ]
    )
    out = _compose([{**text, "rot": 30, "flipX": True}], tmp_path)
    mirrored = _convert(out["svg"], out["colours"], tmp_path)
    assert _close(mirrored["bounds_mm"], want), (mirrored["bounds_mm"], want)
    unmirrored = _convert(_compose([{**text, "rot": 30}], tmp_path)["svg"], ["#000000"], tmp_path)
    assert not _close(unmirrored["bounds_mm"], want)
