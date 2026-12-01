"""The child process that turns an upload into the engraving profile, apart from the server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import laserstation
from laserstation.geometry import ProfileLimits, parse_profile_svg
from laserstation.web.runner import ChildError, ChildRunner
from laserstation.web.stationfile import read_station_settings

svgelements = pytest.importorskip("svgelements", reason="the converter needs svgelements")

PACKAGE = Path(laserstation.__file__).resolve().parent
EXAMPLE = PACKAGE.parents[1] / "config" / "station.example.toml"
SETTINGS = read_station_settings(EXAMPLE)

LOGO = b"""<svg xmlns="http://www.w3.org/2000/svg" width="100px" height="50px" viewBox="0 0 100 50">
<style>.a{fill:#123456}</style>
<rect class="a" x="0" y="0" width="100" height="50"/>
<circle cx="80" cy="25" r="10" fill="white"/>
<line x1="0" y1="0" x2="10" y2="0" stroke="#ff0000"/>
</svg>"""

BLACK = b"""<svg xmlns="http://www.w3.org/2000/svg" width="10mm" height="10mm" viewBox="0 0 10 10">
<path d="M1 1 H9 V9 H1 Z"/>
</svg>"""


@pytest.fixture
def runner(tmp_path: Path) -> ChildRunner:
    return ChildRunner(work_dir=tmp_path, timeout_s=120.0)


def place(cx: float = 40.0, cy: float = 30.5, w: float = 20.0, h: float = 10.0, r: float = 0.0):
    return {"cx_mm": cx, "cy_mm": cy, "width_mm": w, "height_mm": h, "rotation_deg": r}


def test_a_px_file_is_measured_at_96_px_per_inch(runner: ChildRunner) -> None:
    found = runner.inspect(LOGO, SETTINGS)
    assert found["width_mm"] == pytest.approx(26.4583, abs=1e-3)
    assert found["height_mm"] == pytest.approx(13.2292, abs=1e-3)


def test_a_mm_file_without_a_viewbox(runner: ChildRunner) -> None:
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" width="20mm" height="10mm">
    <rect x="0" y="0" width="30" height="20"/></svg>"""
    found = runner.inspect(svg, SETTINGS)
    assert (found["width_mm"], found["height_mm"]) == pytest.approx((20.0, 10.0))


def test_a_file_with_only_a_viewbox_takes_its_size_in_px(runner: ChildRunner) -> None:
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 48">
    <rect x="0" y="0" width="96" height="48"/></svg>"""
    found = runner.inspect(svg, SETTINGS)
    assert (found["width_mm"], found["height_mm"]) == pytest.approx((25.4, 12.7))


def test_a_size_in_percent_is_refused(runner: ChildRunner) -> None:
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%">
    <rect x="0" y="0" width="96" height="48"/></svg>"""
    with pytest.raises(ChildError, match="percent"):
        runner.inspect(svg, SETTINGS)


def test_a_file_without_size_or_viewbox_is_refused(runner: ChildRunner) -> None:
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="9" height="9"/></svg>'
    with pytest.raises(ChildError, match="size"):
        runner.inspect(svg, SETTINGS)


def test_every_paint_colour_is_found_and_white_is_not_engraved_by_default(
    runner: ChildRunner,
) -> None:
    found = runner.inspect(LOGO, SETTINGS)
    assert found["colours"] == ["#123456", "#ff0000", "#ffffff"]
    assert found["default_colours"] == ["#123456", "#ff0000"]


def test_a_black_file_defaults_to_black(runner: ChildRunner) -> None:
    found = runner.inspect(BLACK, SETTINGS)
    assert found["colours"] == ["#000000"]
    assert found["default_colours"] == ["#000000"]


@pytest.mark.parametrize(
    ("rotation", "bounds"),
    [
        (0.0, (30.0, 25.5, 50.0, 35.5)),
        (90.0, (35.0, 20.5, 45.0, 40.5)),
        (30.0, (28.84, 21.17, 51.16, 39.83)),
    ],
)
def test_the_artwork_lands_where_it_was_placed(
    runner: ChildRunner, rotation: float, bounds: tuple[float, float, float, float]
) -> None:
    params = {**place(r=rotation), "colours": ["#123456"], "material": None}
    result, profile = runner.convert(LOGO, params, SETTINGS)
    assert result["refusal"] is None
    assert result["bounds_mm"] == pytest.approx(bounds, abs=0.01)
    assert profile is not None
    limits = ProfileLimits(
        face_width_mm=90.0, face_height_mm=90.0, engrave_window_mm=(1.0, 1.0, 89.0, 89.0)
    )
    artwork = parse_profile_svg(profile, limits)
    assert artwork.sha256 == result["sha256"]
    assert result["paths"]
    assert {"d", "fill_rule"} == set(result["paths"][0])
    assert ["covers engraving: fill #ffffff", 1] in result["ignored"]


def test_artwork_placed_outside_the_window_is_refused_with_the_profiles_sentence(
    runner: ChildRunner,
) -> None:
    params = {**place(cx=5.0), "colours": ["#123456"], "material": None}
    result, profile = runner.convert(LOGO, params, SETTINGS)
    assert result["refusal"] is not None
    assert "window" in result["refusal"]
    assert result["paths"]  # still drawn, so the page shows where it would land
    assert profile is None


def test_an_estimate_comes_with_a_material(runner: ChildRunner) -> None:
    params = {**place(), "colours": ["#123456"], "material": "gold"}
    result, _profile = runner.convert(LOGO, params, SETTINGS)
    assert result["refusal"] is None
    assert result["estimate_s"] > 0


def test_no_colour_chosen_is_refused(runner: ChildRunner) -> None:
    result, profile = runner.convert(LOGO, {**place(), "colours": [], "material": None}, SETTINGS)
    assert "colour" in result["refusal"]
    assert profile is None


def test_text_is_refused_with_the_converters_sentence(runner: ChildRunner) -> None:
    svg = b"""<svg xmlns="http://www.w3.org/2000/svg" width="20mm" height="10mm"
    viewBox="0 0 20 10"><text x="1" y="5">Hi</text></svg>"""
    with pytest.raises(ChildError, match="outlines"):
        runner.inspect(svg, SETTINGS)


def test_a_root_with_a_transform_is_refused(runner: ChildRunner) -> None:
    svg = BLACK.replace(b'viewBox="0 0 10 10"', b'viewBox="0 0 10 10" transform="scale(2)"')
    with pytest.raises(ChildError, match="transform"):
        runner.inspect(svg, SETTINGS)


def test_entities_are_refused(runner: ChildRunner) -> None:
    svg = b'<!DOCTYPE svg [<!ENTITY a "b">]>' + BLACK
    with pytest.raises(ChildError, match="entities"):
        runner.inspect(svg, SETTINGS)


def test_a_child_that_takes_too_long_gives_one_sentence(tmp_path: Path) -> None:
    slow = ChildRunner(work_dir=tmp_path, timeout_s=0.01)
    with pytest.raises(ChildError, match="took too long"):
        slow.inspect(BLACK, SETTINGS)
    assert list(tmp_path.iterdir()) == []  # its folder is gone


CHILD_SCRIPT = """
import json, sys
from pathlib import Path
from laserstation.web import child
from laserstation.web.stationfile import read_station_settings
settings = read_station_settings(Path(sys.argv[1]))
logo = sys.argv[2].encode("ascii")
child.inspect_upload(logo, settings)
params = {"cx_mm": 40.0, "cy_mm": 30.5, "width_mm": 20.0, "height_mm": 10.0,
          "rotation_deg": 0.0, "colours": ["#123456"], "material": "gold"}
child.convert_upload(logo, params, settings)
print(json.dumps(sorted(name for name in sys.modules if name.startswith(("laserstation", "usb")))))
"""

CHILD_MAY_LOAD = {
    "laserstation",
    "laserstation.errors",
    "laserstation.model",
    "laserstation.spool",
    "laserstation.jobs",
    "laserstation.jobs.planner",
    "laserstation.jobs.testgrid",
    "laserstation.web",
    "laserstation.web.child",
    "laserstation.web.stationfile",
}


def test_the_child_loads_geometry_and_the_planner_but_nothing_of_the_laser() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PACKAGE.parent)
    result = subprocess.run(
        [sys.executable, "-c", CHILD_SCRIPT, str(EXAMPLE), LOGO.decode("ascii")],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    loaded = set(json.loads(result.stdout))
    extra = {
        name for name in loaded - CHILD_MAY_LOAD if not name.startswith("laserstation.geometry")
    }
    assert extra == set()
    assert "laserstation.jobs.planner" in loaded
