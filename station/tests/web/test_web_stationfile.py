"""The station's configuration as the web page reads it: read-only, and never refused whole."""

from __future__ import annotations

from pathlib import Path

import laserstation
from laserstation.web.stationfile import StationSettings, read_station_settings

EXAMPLE = Path(laserstation.__file__).resolve().parents[2] / "config" / "station.example.toml"


def test_the_shipped_example_reads_with_its_four_starting_materials() -> None:
    settings = read_station_settings(EXAMPLE)
    assert settings.error is None
    assert settings.station_id == "garage"
    assert settings.mode == "simulated"
    assert settings.commissioned is False
    assert settings.pedal_known is False
    assert settings.correction == "none"
    assert settings.preview_mode == "two-list"
    assert settings.face_mm == (90.0, 90.0)
    assert settings.engrave_window_mm == (1.0, 1.0, 89.0, 89.0)
    assert [m.name for m in settings.materials] == ["gold", "black", "steel", "brass"]
    gold = settings.material("gold")
    assert gold is not None
    assert gold.display_name == "Gold anodized"
    assert gold.calibrated is True
    assert len(gold.passes) == 1
    fill = gold.passes[0]
    assert (fill.kind, fill.power_pct, fill.speed_mm_s, fill.frequency_khz) == (
        "hatch",
        80.0,
        1200.0,
        60.0,
    )
    assert fill.line_spacing_mm == 0.03
    assert settings.material("silver") is None
    assert settings.plan_limits["max_seconds"] == 900.0
    assert settings.plan_limits["max_dose_j_mm2"] == 25.0
    assert settings.field["window_mm"] == [-45.0, -45.0, 45.0, 45.0]


def test_a_missing_file_gives_a_sentence_and_no_materials(tmp_path: Path) -> None:
    settings = read_station_settings(tmp_path / "station.toml")
    assert settings.error is not None
    assert "station.toml" in settings.error
    assert settings.materials == ()


def test_a_broken_file_gives_a_sentence_and_no_materials(tmp_path: Path) -> None:
    path = tmp_path / "station.toml"
    path.write_text("mode = [unclosed\n", encoding="utf-8")
    settings = read_station_settings(path)
    assert settings.error is not None
    assert settings.materials == ()


def test_unknown_keys_are_ignored_and_bad_materials_skipped(tmp_path: Path) -> None:
    text = 'future_top_key = "x"\n' + EXAMPLE.read_text(encoding="utf-8")
    text += "\n[materials.copper]\ndisplay_name = 7\ncalibrated = true\n"
    path = tmp_path / "station.toml"
    path.write_text(text, encoding="utf-8")
    settings = read_station_settings(path)
    assert settings.error is None
    assert [m.name for m in settings.materials] == ["gold", "black", "steel", "brass"]


def test_it_round_trips_through_json() -> None:
    settings = read_station_settings(EXAMPLE)
    assert StationSettings.from_json(settings.to_json()) == settings
