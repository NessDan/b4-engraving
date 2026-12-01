"""laserstation.config: strict TOML for the station.

The contract is station.md (config.py) with station-addendum.md sections 1 and 7. Most tests
start from the shipped example, change one thing, and expect a ConfigError that names the key.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import re
import tomllib
from pathlib import Path

import pytest

from laserstation.config import (
    SIMULATED_IDLE_INPUT_WORD,
    SIMULATED_PEDAL_BIT,
    SIMULATED_PEDAL_PRESSED_LEVEL,
    StationConfig,
    commissioning_problem,
    load_station_config,
    station_config_from_dict,
)
from laserstation.errors import ConfigError
from laserstation.interlock import GateConfig, PedalConfig
from laserstation.jobs.planner import PlanLimits
from laserstation.lmc import dialect as dialect_module
from laserstation.lmc import link as link_module
from laserstation.lmc.link import SafeLink
from laserstation.lmc.simlmc import SimClock, SimLmc
from laserstation.lmc.transport import MAX_TIMEOUT_MS
from laserstation.model import (
    ControllerSettings,
    FieldCalibration,
    JigCalibration,
    MarkLimits,
    MaterialProfile,
)

STATION_ROOT = Path(__file__).resolve().parents[2]
STATION_EXAMPLE = STATION_ROOT / "config" / "station.example.toml"


def example() -> dict:
    return tomllib.loads(STATION_EXAMPLE.read_text(encoding="utf-8"))


def load(document: dict) -> StationConfig:
    return station_config_from_dict(document, source="test.toml")


def refused(document: dict) -> str:
    with pytest.raises(ConfigError) as info:
        load(document)
    return str(info.value)


def commissioned(document: dict) -> dict:
    """The example turned into a complete, commissioned hardware configuration."""
    document["mode"] = "hardware"
    document["commissioned"] = True
    document["mark_button"] = "covered"
    document["replays_by_itself"] = "no"
    document["allow_no_correction"] = True
    controller = document["controller"]
    controller["pedal_bit"] = 14
    controller["pedal_pressed_level"] = 0
    controller["idle_input_word"] = 0xFFFA
    controller["board_serial"] = [0, 7, 6, 0]  # the GetSerialNo reply's words, as SafeLink compares
    return document


# ------------------------------------------------------------------ the shipped example


def test_the_station_example_loads_as_shipped() -> None:
    config = load_station_config(STATION_EXAMPLE)

    assert config.mode == "simulated"
    assert config.commissioned is False
    assert config.mark_button == "unknown"
    assert config.replays_by_itself == "unknown"
    assert config.state_dir.as_posix() == "/var/lib/laser-station"
    assert config.spool_dir.as_posix() == "/var/spool/laser-station"
    assert config.run_dir.as_posix() == "/run/laser-station"
    assert config.indicator.kind == "onboard"
    assert config.indicator.onboard.led_dir == "/sys/class/leds/ACT"
    assert isinstance(config.controller, ControllerSettings)
    assert isinstance(config.field, FieldCalibration)
    assert isinstance(config.jig, JigCalibration)
    assert isinstance(config.plan_limits, PlanLimits)
    assert isinstance(config.mark_limits, MarkLimits)
    assert isinstance(config.gate, GateConfig)
    assert isinstance(config.pedal, PedalConfig)


def test_the_station_example_has_the_four_starting_profiles() -> None:
    config = load_station_config(STATION_EXAMPLE)

    assert set(config.materials) == {"gold", "black", "steel", "brass"}
    expected = (
        ("gold", "gold", True, 80.0, 1200.0, 60.0),
        ("black", "black", True, 80.0, 1200.0, 60.0),
        ("steel", "black", False, 80.0, 1000.0, 30.0),
        ("brass", "gold", False, 90.0, 800.0, 30.0),
    )
    for name, lamp, calibrated, power, speed, freq in expected:
        profile = config.materials[name]
        assert isinstance(profile, MaterialProfile)
        assert profile.name == name
        assert profile.lamp == lamp
        assert profile.calibrated is calibrated
        (fill,) = profile.passes
        assert fill.kind == "hatch"
        assert fill.params.power_pct == power
        assert fill.params.speed_mm_s == speed
        assert fill.params.frequency_khz == freq
        assert fill.params.pulse_width_ns is None
        assert fill.line_spacing_mm == 0.03
        assert fill.angle_deg == 45.0


def test_the_station_example_has_sensible_b4_defaults() -> None:
    """The example gives full-field, full-range B4 defaults while keeping safety timing intact."""
    config = load_station_config(STATION_EXAMPLE)
    simulated = {
        "pedal_bit": SIMULATED_PEDAL_BIT,
        "pedal_pressed_level": SIMULATED_PEDAL_PRESSED_LEVEL,
        "idle_input_word": SIMULATED_IDLE_INPUT_WORD,
        "max_job_chunks": 1200,
        "min_frequency_khz": 20.0,
        "max_frequency_khz": 80.0,
        "preview_speed_mm_s": 4000.0,
    }
    assert config.controller == ControllerSettings(**simulated)
    assert config.field == FieldCalibration()
    assert config.jig == JigCalibration(
        face_width_mm=90.0,
        face_height_mm=90.0,
        engrave_window_mm=(1.0, 1.0, 89.0, 89.0),
    )
    assert config.plan_limits == PlanLimits(
        max_seconds=900.0,
        max_mark_length_mm=500000.0,
        max_paths=500000,
        min_power_pct=1.0,
        max_power_pct=100.0,
        min_frequency_khz=20.0,
        max_frequency_khz=80.0,
        max_dose_j_mm2=25.0,
        max_line_energy_j_mm=2.0,
    )
    assert config.mark_limits == MarkLimits(max_seconds=900.0)
    assert config.controller.preview_outline is True
    assert config.gate == GateConfig(warmup_s=15.0, auto_arm=True, auto_preview=True)


def test_a_legacy_strict_pi_station_config_still_loads() -> None:
    """An existing Pi config with tighter limits, smaller jig and no newer keys still loads."""
    document = example()
    document["controller"].pop("preview_mode", None)
    document["controller"].pop("preview_outline", None)
    document["gate"].pop("auto_arm", None)
    document["gate"].pop("auto_preview", None)
    document["controller"].update(
        max_job_chunks=400, min_frequency_khz=30.0, max_frequency_khz=60.0
    )
    document["jig"].update(
        face_width_mm=80.0, face_height_mm=61.0, engrave_window_mm=[2.0, 9.0, 78.0, 52.0]
    )
    document["plan_limits"].update(
        max_seconds=300.0,
        min_power_pct=10.0,
        min_frequency_khz=30.0,
        max_frequency_khz=60.0,
        max_dose_j_mm2=1.0,
        max_line_energy_j_mm=0.04,
    )
    document["mark_limits"]["max_seconds"] = 300.0
    for mat in document["materials"].values():
        mat["passes"][0].update(
            power_pct=50.0, speed_mm_s=1200.0, frequency_khz=45.0, line_spacing_mm=0.04
        )
    config = load(document)
    assert config.controller.preview_mode == "two-list"
    assert config.controller.preview_outline is True
    assert config.gate.auto_arm is False
    assert config.gate.auto_preview is False
    assert config.jig.face_width_mm == 80.0
    assert config.plan_limits.max_dose_j_mm2 == 1.0


def test_every_key_in_the_example_has_a_comment() -> None:
    lines = STATION_EXAMPLE.read_text(encoding="utf-8").splitlines()
    previous = ""
    for line in lines:
        text = line.strip()
        if re.match(r"[A-Za-z0-9_]+\s*=", text):
            assert "#" in text or previous.startswith("#"), f"no comment for: {text}"
        if text:
            previous = text


def test_the_example_is_ascii_with_lf_line_endings() -> None:
    data = STATION_EXAMPLE.read_bytes()
    data.decode("ascii")
    assert b"\r" not in data


# ---------------------------------------------------------------- unknown, missing, types


@pytest.mark.parametrize(
    ("where", "key"),
    [
        ((), "colour"),
        (("controller",), "pedal_bitt"),
        (("field",), "flip_z"),
        (("gate",), "hold_s"),
        (("pedal",), "bit"),
        (("indicator",), "pins"),
        (("indicator", "four_lamps"), "white_pin"),
        (("display",), "size"),
        (("materials", "gold"), "colour"),
    ],
)
def test_an_unknown_key_is_refused_by_name(where: tuple[str, ...], key: str) -> None:
    document = example()
    table = document
    for name in where:
        table = table[name]
    table[key] = 1

    message = refused(document)

    assert key in message
    assert "test.toml" in message


def test_an_unknown_key_in_a_pass_is_refused_by_name() -> None:
    document = example()
    document["materials"]["gold"]["passes"][0]["pulse_width_ns"] = 200

    assert "pulse_width_ns" in refused(document)


def test_an_unknown_table_is_refused_by_name() -> None:
    document = example()
    document["lasers"] = {"power": 1}

    assert "lasers" in refused(document)


@pytest.mark.parametrize(
    ("where", "key"),
    [
        ((), "station_id"),
        ((), "run_dir"),
        ((), "mark_button"),
        ((), "replays_by_itself"),
        ((), "controller"),
        (("controller",), "max_chunk_s"),
        (("controller",), "pedal_bit"),
        (("field",), "window_mm"),
        (("jig",), "engrave_window_mm"),
        (("plan_limits",), "max_dose_j_mm2"),
        (("mark_limits",), "max_seconds"),
        (("gate",), "warmup_s"),
        (("pedal",), "hold_s"),
        (("indicator",), "rgb"),
        (("display",), "png_path"),
        (("materials", "black"), "calibrated"),
    ],
)
def test_a_missing_key_is_refused_by_name(where: tuple[str, ...], key: str) -> None:
    document = example()
    table = document
    for name in where:
        table = table[name]
    del table[key]

    message = refused(document)

    assert key in message
    assert "missing" in message


@pytest.mark.parametrize(
    ("where", "key", "value"),
    [
        ((), "commissioned", "yes"),
        ((), "station_id", 5),
        ((), "state_dir", 3),
        (("controller",), "max_chunk_s", "1.0"),
        (("controller",), "jump_delay", 8.0),
        (("controller",), "standby", [2000]),
        (("controller",), "pedal_bit", "fourteen"),
        (("field",), "swap_xy", 1),
        (("field",), "window_mm", [-45, -45, 45]),
        (("pedal",), "hold_s", True),
        (("gate",), "warmup_s", "60"),
        (("indicator",), "kind", 4),
        (("materials", "gold"), "led_rgb", "amber"),
    ],
)
def test_a_wrong_type_is_refused_by_name(where: tuple[str, ...], key: str, value: object) -> None:
    document = example()
    table = document
    for name in where:
        table = table[name]
    table[key] = value

    assert key in refused(document)


def test_a_whole_number_is_accepted_where_a_decimal_belongs() -> None:
    document = example()
    document["controller"]["max_chunk_s"] = 1
    document["field"]["window_mm"] = [-45, -45, 45, 45]

    config = load(document)

    assert config.controller.max_chunk_s == 1.0
    assert config.field.window_mm == (-45.0, -45.0, 45.0, 45.0)


@pytest.mark.parametrize(
    ("where", "key", "value"),
    [
        ((), "mode", "real"),
        ((), "station_id", "the garage"),
        ((), "state_dir", "var/lib/laser-station"),
        ((), "mark_button", "taped"),
        ((), "replays_by_itself", "maybe"),
        (("controller",), "dialect", "meerk40t"),
        (("controller",), "pedal_bit", 16),
        (("controller",), "pedal_pressed_level", 2),
        (("controller",), "idle_input_word", 0x10000),
        (("controller",), "red_light_bit", 0),
        (("controller",), "board_serial", [7, 6, 0, 70000]),
        (("controller",), "max_chunk_s", 2.5),
        (("controller",), "max_chunk_s", 0.0),
        (("controller",), "min_frequency_khz", 0.5),
        (("controller",), "max_frequency_khz", 4001.0),
        (("controller",), "laser_on_delay_us", 70000),
        (("field",), "field_size_mm", 0.0),
        (("field",), "window_mm", [-45.0, -45.0, 70.0, 45.0]),
        (("field",), "window_mm", [10.0, -45.0, 5.0, 45.0]),
        (("field",), "scale_x", -1.0),
        (("jig",), "engrave_window_mm", [1.0, 1.0, 91.0, 89.0]),
        (("plan_limits",), "max_power_pct", 150.0),
        (("plan_limits",), "min_power_pct", 0.5),
        (("plan_limits",), "max_frequency_khz", 4001.0),
        (("plan_limits",), "max_dose_j_mm2", 101.0),
        (("plan_limits",), "max_line_energy_j_mm", 5.1),
        (("plan_limits",), "max_seconds", 3601.0),
        (("plan_limits",), "rated_power_w", 0.5),
        (("mark_limits",), "max_power_pct", 100.5),
        (("mark_limits",), "max_seconds", 3601.0),
        (("indicator",), "kind", "neon"),
        (("indicator", "four_lamps"), "ok_pin", 40),
        (("display",), "kind", "hdmi"),
        (("materials", "gold"), "lamp", "red"),
        (("materials", "gold"), "led_rgb", [1.0, 0.5, 2.0]),
    ],
)
def test_a_value_out_of_range_is_refused_by_name(
    where: tuple[str, ...], key: str, value: object
) -> None:
    document = example()
    table = document
    for name in where:
        table = table[name]
    table[key] = value

    assert key in refused(document)


def test_the_usb_timeout_stays_inside_what_the_usb_transport_accepts() -> None:
    document = example()
    document["controller"]["usb_timeout_ms"] = MAX_TIMEOUT_MS
    assert load(document).controller.usb_timeout_ms == MAX_TIMEOUT_MS

    document["controller"]["usb_timeout_ms"] = MAX_TIMEOUT_MS + 1

    assert "usb_timeout_ms" in refused(document)


def test_a_material_name_outside_the_device_api_pattern_is_refused() -> None:
    document = example()
    document["materials"]["Gold Anodized"] = document["materials"].pop("gold")

    assert "Gold Anodized" in refused(document)


def test_a_configuration_without_materials_is_refused() -> None:
    document = example()
    document["materials"] = {}

    assert "materials" in refused(document)


def test_a_pass_outside_the_plan_limits_is_refused_naming_the_material() -> None:
    document = example()
    document["plan_limits"]["min_power_pct"] = 10.0
    document["materials"]["black"]["passes"][0]["power_pct"] = 5.0

    message = refused(document)

    assert "black" in message
    assert "min_power_pct" in message


def test_passes_that_together_put_too_much_into_the_part_are_refused() -> None:
    document = example()
    document["plan_limits"]["max_dose_j_mm2"] = 1.0
    passes = document["materials"]["gold"]["passes"]
    for name in ("second", "third", "fourth"):
        passes.append({**passes[0], "name": name})

    message = refused(document)

    assert "gold" in message
    assert "max_dose_j_mm2" in message


def test_a_contour_pass_takes_no_hatch_settings() -> None:
    document = example()
    outline = {
        "name": "outline",
        "kind": "contour",
        "power_pct": 20.0,
        "speed_mm_s": 1000.0,
        "frequency_khz": 45.0,
    }
    document["materials"]["gold"]["passes"] = [outline]
    assert load(document).materials["gold"].passes[0].kind == "contour"

    document["materials"]["gold"]["passes"] = [{**outline, "line_spacing_mm": 0.04}]
    assert "line_spacing_mm" in refused(document)


# ---------------------------------------------------------------------------- floors


@pytest.mark.parametrize(
    ("table", "key", "value"),
    [
        ("gate", "min_preview_s", 0.9),
        ("gate", "preview_timeout_s", 301.0),
        ("gate", "permit_ttl_s", 3.1),
        ("gate", "arm_window_s", 121.0),
        ("gate", "arm_timeout_s", 3601.0),
        ("pedal", "hold_s", 0.9),
        ("pedal", "tap_max_s", 1.6),
        ("pedal", "tap_min_s", 0.02),
        ("pedal", "debounce_s", 0.01),
        ("pedal", "up_before_s", 0.1),
        ("pedal", "stuck_s", 3.9),
        ("pedal", "max_sample_gap_s", 0.3),
        # Ceilings added after review (interlock D8), in every mode:
        ("pedal", "debounce_s", 0.07),  # longer than tap_min_s
        ("pedal", "stuck_s", 31.0),
        ("pedal", "check_mask", 0),
        ("controller", "max_chunk_s", 2.01),
        ("plan_limits", "max_power_pct", 100.01),
        ("mark_limits", "max_power_pct", 100.01),
    ],
)
def test_each_floor_is_enforced(table: str, key: str, value: float) -> None:
    document = example()
    document[table][key] = value

    message = refused(document)

    assert key in message
    assert table in message


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("local_rearm_s", 4.0),
        ("max_tick_gap_s", 0.6),
        ("preview_status_max_age_s", 0.6),
    ],
)
@pytest.mark.parametrize("is_commissioned", [False, True])
def test_hardware_mode_refuses_gate_settings_that_switch_a_safety_rule_off(
    key: str, value: float, is_commissioned: bool
) -> None:
    """Added after review (interlock D8): with the real laser no file may shorten the
    lockout between jobs, or lengthen the stall or the fresh-outline limits."""
    document = commissioned(example()) if is_commissioned else example()
    document["mode"] = "hardware"
    document["gate"][key] = value

    message = refused(document)

    assert key in message
    assert "gate" in message


def test_hardware_mode_allows_configurable_warmup_s() -> None:
    """Owner decision of 2026-11-30: warm-up is configurable (0 to 300 s, default 15 s)."""
    for value in (0.0, 15.0, 60.0):
        document = commissioned(example())
        document["mode"] = "hardware"
        document["gate"]["warmup_s"] = value
        assert load(document).gate.warmup_s == value
    over = commissioned(example())
    over["mode"] = "hardware"
    over["gate"]["warmup_s"] = 301.0
    assert "warmup_s" in refused(over)


def test_simulated_mode_allows_short_gate_times_for_the_simulator() -> None:
    document = example()
    document["gate"]["warmup_s"] = 1.0
    document["gate"]["local_rearm_s"] = 0.5

    assert load(document).gate.warmup_s == 1.0


def test_the_pedal_floors_apply_in_hardware_mode_before_the_pedal_is_learned() -> None:
    document = example()
    document["mode"] = "hardware"
    document["pedal"]["hold_s"] = 0.5

    assert "hold_s" in refused(document)


def test_a_pedal_whose_resting_word_reads_pressed_is_refused() -> None:
    document = commissioned(example())
    document["controller"]["pedal_pressed_level"] = 1  # 0xFFFA has bit 14 at 1: polarity wrong

    assert "polarity" in refused(document)


# ------------------------------------------------------------------- hardware mode


def test_a_commissioned_hardware_configuration_loads() -> None:
    config = load(commissioned(example()))

    assert config.mode == "hardware"
    assert config.commissioned is True
    assert config.controller.pedal_bit == 14
    assert config.controller.pedal_pressed_level == 0
    assert config.controller.idle_input_word == 0xFFFA
    assert config.controller.board_serial == (0, 7, 6, 0)
    assert config.pedal is not None
    assert (config.pedal.bit, config.pedal.pressed_level, config.pedal.idle_word) == (14, 0, 0xFFFA)
    assert config.pedal.hold_s == 2.0


@pytest.mark.parametrize(
    "key", ["pedal_bit", "pedal_pressed_level", "idle_input_word", "board_serial"]
)
def test_commissioned_hardware_needs_each_value_from_commissioning(key: str) -> None:
    document = commissioned(example())
    document["controller"][key] = "unknown"

    message = refused(document)

    assert key in message
    assert "commissioned" in message


def test_commissioned_hardware_needs_a_correction_file_or_an_explicit_waiver() -> None:
    document = commissioned(example())
    document["allow_no_correction"] = False

    message = refused(document)

    assert "cor_file" in message
    assert "allow_no_correction" in message


def test_commissioned_hardware_accepts_a_correction_file_with_its_hash(tmp_path: Path) -> None:
    cor = tmp_path / "jcz11.cor"
    cor.write_bytes(b"not a real table, only bytes to hash")
    document = commissioned(example())
    document["allow_no_correction"] = False
    document["field"]["cor_file"] = str(cor)
    document["field"]["cor_sha256"] = hashlib.sha256(cor.read_bytes()).hexdigest()

    config = load(document)

    assert config.field.cor_file == str(cor)
    assert config.field.cor_sha256 == hashlib.sha256(cor.read_bytes()).hexdigest()


def test_a_correction_file_with_another_hash_is_refused(tmp_path: Path) -> None:
    cor = tmp_path / "jcz11.cor"
    cor.write_bytes(b"one table")
    document = example()
    document["field"]["cor_file"] = str(cor)
    document["field"]["cor_sha256"] = hashlib.sha256(b"another table").hexdigest()

    assert "cor_sha256" in refused(document)


def test_a_correction_file_needs_its_hash_and_a_hash_needs_its_file(tmp_path: Path) -> None:
    cor = tmp_path / "jcz11.cor"
    cor.write_bytes(b"one table")
    document = example()
    document["field"]["cor_file"] = str(cor)
    assert "cor_sha256" in refused(document)

    document = example()
    document["field"]["cor_sha256"] = hashlib.sha256(b"one table").hexdigest()
    assert "cor_file" in refused(document)


def test_a_missing_correction_file_is_refused(tmp_path: Path) -> None:
    document = example()
    document["field"]["cor_file"] = str(tmp_path / "gone.cor")
    document["field"]["cor_sha256"] = "0" * 64

    assert "cor_file" in refused(document)


def test_a_correction_file_and_the_waiver_together_are_refused(tmp_path: Path) -> None:
    cor = tmp_path / "jcz11.cor"
    cor.write_bytes(b"one table")
    document = commissioned(example())
    document["field"]["cor_file"] = str(cor)
    document["field"]["cor_sha256"] = hashlib.sha256(b"one table").hexdigest()

    assert "allow_no_correction" in refused(document)


def test_commissioned_hardware_refuses_an_undecided_mark_button() -> None:
    document = commissioned(example())
    document["mark_button"] = "unknown"

    assert "mark_button" in refused(document)


@pytest.mark.parametrize("value", ["unknown", "yes"])
def test_commissioned_hardware_needs_a_controller_that_does_not_replay_by_itself(
    value: str,
) -> None:
    document = commissioned(example())
    document["replays_by_itself"] = value

    assert "replays_by_itself" in refused(document)


@pytest.mark.parametrize(
    "change",
    [
        {"commissioned": False},
        {"replays_by_itself": "yes"},
        {"replays_by_itself": "unknown"},
        {"mark_button": "unknown"},
        {"pedal": None},
        {"allow_no_correction": False},
    ],
    ids=lambda change: "-".join(f"{key}={value}" for key, value in change.items()),
)
def test_the_commissioning_rules_are_checked_on_a_configuration_made_any_way(
    change: dict[str, object],
) -> None:
    """``commissioning_problem`` holds a StationConfig to the loader's rules however it was
    made, so the service never trusts that it came through the file loader."""
    config = load(commissioned(example()))
    assert commissioning_problem(config) is None

    problem = commissioning_problem(dataclasses.replace(config, **change))  # type: ignore[arg-type]

    assert problem
    assert "\n" not in problem


@pytest.mark.parametrize("button", ["covered", "disconnected", "not_present"])
def test_each_decision_about_the_mark_button_is_accepted(button: str) -> None:
    document = commissioned(example())
    document["mark_button"] = button

    assert load(document).mark_button == button


def test_hardware_mode_before_commissioning_loads_without_the_pedal() -> None:
    document = example()
    document["mode"] = "hardware"

    config = load(document)

    assert config.commissioned is False
    assert config.controller.pedal_bit is None
    assert config.controller.pedal_pressed_level is None
    assert config.controller.idle_input_word is None
    assert config.controller.board_serial is None
    assert config.pedal is None


def test_hardware_mode_with_a_learned_pedal_has_a_pedal_before_commissioning() -> None:
    document = commissioned(example())
    document["commissioned"] = False
    document["mark_button"] = "unknown"
    document["replays_by_itself"] = "unknown"

    config = load(document)

    assert config.pedal is not None
    assert config.pedal.bit == 14


def test_red_light_bit_none_is_refused_as_not_supported_yet() -> None:
    document = example()
    document["controller"]["red_light_bit"] = "none"

    message = refused(document)

    assert "red_light_bit" in message
    assert "not supported yet" in message


# ------------------------------------------------------------------- simulated mode


def test_simulated_mode_uses_the_simulated_pedal_where_commissioning_has_not_said() -> None:
    config = load(example())

    assert config.controller.pedal_bit == SIMULATED_PEDAL_BIT
    assert config.controller.pedal_pressed_level == SIMULATED_PEDAL_PRESSED_LEVEL
    assert config.controller.idle_input_word == SIMULATED_IDLE_INPUT_WORD
    assert config.controller.board_serial is None
    assert config.pedal is not None
    assert config.pedal.bit == SIMULATED_PEDAL_BIT


def test_simulated_mode_keeps_learned_pedal_values() -> None:
    document = commissioned(example())
    document["mode"] = "simulated"

    config = load(document)

    assert config.controller.pedal_bit == 14
    assert config.controller.board_serial == (0, 7, 6, 0)


# ------------------------------------------------------------------ indicator, display


def test_four_lamps_carry_their_pins_with_the_constructor_names() -> None:
    document = example()
    document["indicator"]["kind"] = "four_lamps"

    lamps = load(document).indicator

    assert lamps.kind == "four_lamps"
    assert lamps.four_lamps.ok_pin == 16
    assert lamps.four_lamps.laser_pin == 20
    assert lamps.four_lamps.gold_pin == 21
    assert lamps.four_lamps.black_pin == 26
    assert lamps.four_lamps.buzzer_pin == 19
    assert lamps.four_lamps.active_high is True


def test_buzzer_pin_none_means_no_buzzer() -> None:
    document = example()
    document["indicator"]["four_lamps"]["buzzer_pin"] = "none"

    assert load(document).indicator.four_lamps.buzzer_pin is None


def test_a_pin_used_twice_is_refused() -> None:
    document = example()
    document["indicator"]["four_lamps"]["gold_pin"] = 16

    message = refused(document)

    assert "gold_pin" in message
    assert "ok_pin" in message


def test_the_display_settings_are_plain() -> None:
    document = example()
    document["display"]["kind"] = "framebuffer"

    display = load(document).display

    assert display.kind == "framebuffer"
    assert display.framebuffer_device == "/dev/fb0"


# ------------------------------------------------------- the Mini PiTFT: screen and buttons


def pitft() -> dict:
    document = example()
    document["display"]["kind"] = "st7789"
    document["buttons"]["kind"] = "two"
    return document


def test_the_shipped_example_keeps_the_png_screen_and_no_buttons() -> None:
    config = load(example())

    assert config.display.kind == "png"
    assert config.buttons.kind == "none"


def test_the_st7789_settings_carry_the_constructor_names() -> None:
    from laserstation.ui.display import St7789Display  # noqa: PLC0415

    config = load(pitft())
    screen = config.display.st7789

    assert config.display.kind == "st7789"
    assert dataclasses.asdict(screen) == {
        "spi_bus": 0,
        "spi_device": 0,
        "dc_pin": 25,
        "backlight_pin": 22,
        "reset_pin": None,
        "rotation": 90,
        "speed_hz": 16_000_000,
        "backlight_timeout_s": 300.0,
        "backlight_idle": 0.2,
    }
    names = set(St7789Display.__init__.__code__.co_varnames)
    assert set(dataclasses.asdict(screen)) <= names


def test_the_rotations_are_the_drivers() -> None:
    from laserstation.config import ST7789_ROTATIONS  # noqa: PLC0415
    from laserstation.ui import display  # noqa: PLC0415

    assert tuple(display.ST7789_ROTATIONS) == ST7789_ROTATIONS


def test_the_buttons_carry_the_constructor_names() -> None:
    from laserstation.ui.buttons import TwoButtons  # noqa: PLC0415

    buttons = load(pitft()).buttons

    assert buttons.kind == "two"
    assert (buttons.a_pin, buttons.b_pin) == (23, 24)
    names = set(TwoButtons.__init__.__code__.co_varnames)
    assert {"a_pin", "b_pin"} <= names


@pytest.mark.parametrize(
    ("where", "key"),
    [
        (("display",), "st7789"),
        (("display", "st7789"), "rotation"),
        (("display", "st7789"), "backlight_timeout_s"),
        (("display", "st7789"), "dc_pin"),
        ((), "buttons"),
        (("buttons",), "kind"),
        (("buttons",), "b_pin"),
    ],
)
def test_a_missing_screen_or_button_key_is_refused_by_name(
    where: tuple[str, ...], key: str
) -> None:
    document = pitft()
    table = document
    for name in where:
        table = table[name]
    del table[key]

    message = refused(document)

    assert key in message
    assert "missing" in message


@pytest.mark.parametrize(
    ("where", "key", "value"),
    [
        (("display",), "kind", "ili9341"),
        (("display", "st7789"), "rotation", 45),
        (("display", "st7789"), "rotation", "90"),
        (("display", "st7789"), "spi_bus", 7),
        (("display", "st7789"), "spi_device", 3),
        (("display", "st7789"), "dc_pin", 28),
        (("display", "st7789"), "backlight_pin", "off"),
        (("display", "st7789"), "reset_pin", -1),
        (("display", "st7789"), "speed_hz", 500_000),
        (("display", "st7789"), "speed_hz", 100_000_000),
        (("display", "st7789"), "speed_hz", 16e6),
        (("display", "st7789"), "backlight_timeout_s", -1),
        (("display", "st7789"), "backlight_idle", 1.5),
        (("buttons",), "kind", "three"),
        (("buttons",), "a_pin", "23"),
        (("buttons",), "b_pin", 40),
    ],
)
def test_a_bad_screen_or_button_value_is_refused_by_name(
    where: tuple[str, ...], key: str, value: object
) -> None:
    document = pitft()
    table = document
    for name in where:
        table = table[name]
    table[key] = value

    assert key in refused(document)


def test_an_unknown_screen_key_is_refused() -> None:
    document = pitft()
    document["display"]["st7789"]["width"] = 240

    assert "width" in refused(document)


def test_none_means_no_backlight_pin_and_a_reset_pin_may_be_given() -> None:
    document = pitft()
    document["display"]["st7789"]["backlight_pin"] = "none"
    document["display"]["st7789"]["reset_pin"] = 27

    screen = load(document).display.st7789

    assert screen.backlight_pin is None
    assert screen.reset_pin == 27


def test_the_screens_own_pins_must_differ() -> None:
    document = pitft()
    document["display"]["st7789"]["backlight_pin"] = 25

    message = refused(document)

    assert "dc_pin" in message
    assert "backlight_pin" in message


def test_the_screen_may_not_use_the_spi_buses_own_pins() -> None:
    document = pitft()
    document["display"]["st7789"]["dc_pin"] = 10

    assert "dc_pin" in refused(document)


@pytest.mark.parametrize("pin", [7, 8, 9, 10, 11])
def test_the_buttons_and_lamps_may_not_use_the_screens_spi_pins(pin: int) -> None:
    """gpiozero would turn CE0 (GPIO8) into an input, and the panel would stop listening."""
    document = pitft()
    document["buttons"]["a_pin"] = pin

    message = refused(document)

    assert "a_pin" in message
    assert "SPI0" in message

    document = pitft()
    document["indicator"]["kind"] = "four_lamps"
    document["indicator"]["four_lamps"]["ok_pin"] = pin

    assert "ok_pin" in refused(document)


def test_the_spi_pins_are_free_for_buttons_without_the_screen() -> None:
    document = pitft()
    document["display"]["kind"] = "png"
    document["buttons"]["a_pin"] = 8

    assert load(document).buttons.a_pin == 8


def test_two_buttons_on_one_pin_are_refused() -> None:
    document = pitft()
    document["buttons"]["b_pin"] = 23

    message = refused(document)

    assert "a_pin" in message
    assert "b_pin" in message


def test_a_pin_shared_between_the_screen_the_buttons_and_the_lamps_is_refused() -> None:
    document = pitft()
    document["indicator"]["kind"] = "rgb"  # its blue channel is on GPIO22, the backlight's

    message = refused(document)

    assert "blue_pin" in message
    assert "backlight_pin" in message

    document = pitft()
    document["buttons"]["a_pin"] = 25

    message = refused(document)

    assert "a_pin" in message
    assert "dc_pin" in message


def test_pins_of_a_kind_not_chosen_may_overlap() -> None:
    document = example()  # png screen, no buttons, the Pi's own lamp
    document["indicator"]["rgb"]["blue_pin"] = 22
    document["buttons"]["a_pin"] = 25

    config = load(document)

    assert config.buttons.kind == "none"


# ------------------------------------------------------------------------ the file


def test_a_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="does not exist"):
        load_station_config(tmp_path / "station.toml")


def test_a_file_that_is_not_toml_is_a_config_error(tmp_path: Path) -> None:
    path = tmp_path / "station.toml"
    path.write_text("mode = \n", encoding="utf-8")

    with pytest.raises(ConfigError, match="TOML"):
        load_station_config(path)


def test_the_configuration_names_its_files() -> None:
    config = load_station_config(STATION_EXAMPLE)

    assert config.source == str(STATION_EXAMPLE)
    assert config.journal_path.as_posix() == "/var/lib/laser-station/station.db"
    assert config.journal_marker_path.as_posix() == "/var/lib/laser-station/journal-created"
    assert config.status_path.as_posix() == "/run/laser-station/status.json"


def test_the_configuration_cannot_be_changed_after_loading() -> None:
    config = load_station_config(STATION_EXAMPLE)

    with pytest.raises(TypeError):
        config.materials["green"] = config.materials["gold"]  # type: ignore[index]


def test_the_document_given_is_not_changed() -> None:
    document = example()
    before = copy.deepcopy(document)

    load(document)

    assert document == before


# ------------------------------------------------- the laser link's own limits (lmc D4, D5, D7)

LINK_FLOORS = [
    ("open_mo_delay_ms", 2.0),
    ("open_mo_delay_ms", 3.99),
    ("speed_tick_ms", 0.99),
    ("speed_tick_ms", 1.51),
    ("speed_tick_ms", 2.0),
    ("jump_speed_mm_s", 450.0),
    ("jump_speed_mm_s", 300.0),
]
"""Values SafeLink refuses when it is made: an open-oscillator wait under 4 ms, a speed tick
outside 1.0 to 1.5 ms, and a jump speed whose harmless list would take over 125 ms. The
confirmation of 2026-11-16 found the file loader took them in both modes (c_config.py)."""


def made_link(config: StationConfig) -> SafeLink:
    clock = SimClock()
    return SafeLink(
        SimLmc(clock), config.controller, config.field, cor=None, redeem=lambda *args: False
    )


@pytest.mark.parametrize(("key", "value"), LINK_FLOORS)
@pytest.mark.parametrize("mode", ["simulated", "hardware", "commissioned"])
def test_settings_the_laser_link_refuses_are_refused_when_the_file_is_loaded(
    mode: str, key: str, value: float
) -> None:
    document = commissioned(example()) if mode == "commissioned" else example()
    document["mode"] = "simulated" if mode == "simulated" else "hardware"
    accepted = load(copy.deepcopy(document))
    document["controller"][key] = value

    message = refused(document)

    assert f"controller.{key}" in message
    assert "test.toml" in message
    assert ". " not in message  # one sentence
    assert message.endswith(".")
    # The very settings the file would have given: SafeLink refuses them too.
    with pytest.raises(ConfigError):
        made_link(dataclasses.replace(accepted, controller=dataclasses.replace(
            accepted.controller, **{key: value}
        )))  # fmt: skip


@pytest.mark.parametrize(
    ("key", "value"),
    [("open_mo_delay_ms", 4.0), ("speed_tick_ms", 1.0), ("speed_tick_ms", 1.5)],
)
@pytest.mark.parametrize("mode", ["simulated", "commissioned"])
def test_the_edges_of_the_laser_links_limits_are_accepted(
    mode: str, key: str, value: float
) -> None:
    document = commissioned(example()) if mode == "commissioned" else example()
    document["controller"][key] = value

    config = load(document)

    assert getattr(config.controller, key) == value
    made_link(config)


@pytest.mark.parametrize("mode", ["simulated", "commissioned"])
def test_the_shipped_example_passes_the_laser_links_limits(mode: str) -> None:
    config = load(commissioned(example()) if mode == "commissioned" else example())

    made_link(config)
    assert config.stall_limit_s == link_module.STALL_LIMIT_S


@pytest.mark.parametrize(
    ("constant", "value", "key"),
    [
        ("MIN_OPEN_MO_DELAY_MS", 9.0, "open_mo_delay_ms"),
        ("SPEED_TICK_BAND_MS", (1.0, 1.2), "speed_tick_ms"),
        ("HARMLESS_LIST_MAX_S", 0.001, "jump_speed_mm_s"),
    ],
)
def test_the_file_is_held_to_the_laser_links_own_numbers(
    monkeypatch: pytest.MonkeyPatch, constant: str, value: object, key: str
) -> None:
    """The loader copies none of the three numbers: it asks the lmc package's own checks.
    Made stricter there, the shipped example (8 ms, 1.28 ms, 2000 mm/s) is refused here."""
    module = link_module if constant == "HARMLESS_LIST_MAX_S" else dialect_module
    monkeypatch.setattr(module, constant, value)

    assert f"controller.{key}" in refused(example())


# ------------------------------------------------------------- the stall limit (interlock D1)


@pytest.mark.parametrize("value", [0.05, 0.25, 0.5])
@pytest.mark.parametrize("mode", ["simulated", "commissioned"])
def test_a_stall_limit_inside_its_band_is_taken(mode: str, value: float) -> None:
    document = commissioned(example()) if mode == "commissioned" else example()
    document["controller"]["stall_limit_s"] = value

    assert load(document).stall_limit_s == value


@pytest.mark.parametrize("value", [0.04, 0.51, 0.0, -0.25, 2, "0.25", True, "none"])
@pytest.mark.parametrize("mode", ["simulated", "hardware", "commissioned"])
def test_a_stall_limit_outside_its_band_is_refused_by_name(mode: str, value: object) -> None:
    document = commissioned(example()) if mode == "commissioned" else example()
    document["mode"] = "simulated" if mode == "simulated" else "hardware"
    document["controller"]["stall_limit_s"] = value

    message = refused(document)

    assert "controller.stall_limit_s" in message
    assert "test.toml" in message


def test_a_missing_stall_limit_is_refused_by_name() -> None:
    document = example()
    del document["controller"]["stall_limit_s"]

    message = refused(document)

    assert "controller.stall_limit_s" in message
    assert "missing" in message


@pytest.mark.parametrize("mode", ["simulated", "hardware", "commissioned"])
def test_a_stall_limit_not_above_the_pedals_debounce_is_refused(mode: str) -> None:
    """Such a limit calls an ordinary gap between two pedal readings a stall (station.md,
    "Not as built", now built). Checked in every mode, the pedal learned or not."""
    document = commissioned(example()) if mode == "commissioned" else example()
    document["mode"] = "simulated" if mode == "simulated" else "hardware"
    document["pedal"]["debounce_s"] = 0.06
    document["controller"]["stall_limit_s"] = 0.06

    message = refused(document)

    assert "controller.stall_limit_s" in message
    assert "pedal.debounce_s" in message
    document["controller"]["stall_limit_s"] = 0.07
    assert load(document).stall_limit_s == 0.07


# ---------------------------------- the release window (the owner's decision of 2026-11-16)


def test_the_release_window_is_read_into_the_gate() -> None:
    document = example()
    document["gate"]["release_window_s"] = 2.5

    assert load(document).gate.release_window_s == 2.5
    assert load(example()).gate.release_window_s == 3.0  # the example ships the default


def test_a_missing_release_window_is_refused_by_name() -> None:
    document = example()
    del document["gate"]["release_window_s"]

    message = refused(document)

    assert "gate.release_window_s" in message
    assert "missing" in message


@pytest.mark.parametrize("value", [0.49, 5.01, 0.0, -1.0, "3", True])
@pytest.mark.parametrize("mode", ["simulated", "hardware"])
def test_a_release_window_outside_half_a_second_to_five_is_refused(
    mode: str, value: object
) -> None:
    document = example()
    document["mode"] = mode
    document["gate"]["release_window_s"] = value

    message = refused(document)

    assert "release_window_s" in message
    assert "test.toml" in message


@pytest.mark.parametrize("mode", ["simulated", "hardware", "commissioned"])
def test_a_release_window_that_reaches_the_stuck_pedal_time_is_refused(mode: str) -> None:
    """The window must end before a foot kept down reads as stuck: less than stuck_s - hold_s.
    Checked in every mode, also before the pedal is learned (hardware mode, no pedal yet)."""
    document = commissioned(example()) if mode == "commissioned" else example()
    document["mode"] = "simulated" if mode == "simulated" else "hardware"
    document["pedal"]["hold_s"] = 2.0
    document["pedal"]["stuck_s"] = 4.5
    document["gate"]["release_window_s"] = 2.5

    message = refused(document)

    assert "release_window_s" in message
    assert "[gate] and [pedal]" in message
    document["gate"]["release_window_s"] = 2.4
    assert load(document).gate.release_window_s == 2.4


# ------------------------------------------------- controller.preview_mode (2026-11-20)


def test_the_preview_mode_is_two_list_in_the_example_and_may_be_stream() -> None:
    assert load(example()).controller.preview_mode == "two-list"
    document = example()
    document["controller"]["preview_mode"] = "stream"
    assert load(document).controller.preview_mode == "stream"


@pytest.mark.parametrize("value", ["fast", "", "Stream", 1, True])
def test_a_preview_mode_that_is_neither_is_refused_by_name(value: object) -> None:
    document = example()
    document["controller"]["preview_mode"] = value
    assert "controller.preview_mode" in refused(document)


def test_a_station_config_without_the_preview_mode_loads_as_two_list() -> None:
    # The Pi's station.toml is from before 2026-11-20 and has no such key: the station must
    # start with it, and draw the red box as the two lists it always did.
    document = example()
    del document["controller"]["preview_mode"]
    config = load(document)
    assert config.controller.preview_mode == "two-list"
    assert config.controller == load(example()).controller


def test_the_streamed_preview_is_never_the_default_with_either_dialect() -> None:
    for dialect in ("ezcad", "galvoplotter"):
        document = example()
        del document["controller"]["preview_mode"]
        document["controller"]["dialect"] = dialect
        assert load(document).controller.preview_mode == "two-list"


def test_a_wrong_preview_mode_is_refused_in_one_plain_sentence() -> None:
    document = example()
    document["controller"]["preview_mode"] = "fast"
    message = refused(document)
    assert "The setting controller.preview_mode in " in message
    assert message.endswith('must be one of "two-list" or "stream".')
    assert message.count(". ") == 0


def test_the_streamed_preview_is_refused_with_the_galvoplotter_dialect() -> None:
    document = example()
    document["controller"]["dialect"] = "galvoplotter"
    document["controller"]["preview_mode"] = "stream"
    message = refused(document)
    assert "controller.preview_mode" in message
    assert "ezcad" in message
