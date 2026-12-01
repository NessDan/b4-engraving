"""Tests for laserstation.tools.ezcad_import: reading the files from the machine's USB stick.

Nobody in this project has seen the B4's own files yet. Every input here is synthetic (see
fixtures/README.md), built from research report 05, which no second agent has checked. So the
tests pin down behaviour that is safe whatever the real files say: values are labelled with
their key and raw text, nothing missing is guessed, nothing unknown is dropped, nothing on disk
changes, and only values a person may take from the file reach the TOML fragment.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import struct
import tomllib
from pathlib import Path

import pytest

from laserstation.errors import ConfigError
from laserstation.model import ControllerSettings, FieldCalibration
from laserstation.tools import ezcad_import
from laserstation.tools.ezcad_import import EzcadImport, import_ezcad, main

FIXTURES = Path(__file__).parent / "fixtures"

INT_LABEL = b"JCZ_COR_2_1"
SCALE_125 = 524.288  # 65536 / 125 mm


def markcfg_text() -> str:
    return (FIXTURES / "markcfg7.synthetic.txt").read_text(encoding="ascii")


def pen_bytes() -> bytes:
    return (FIXTURES / "MarkParam.synthetic.lib").read_bytes()


def int_cor(scale: float = SCALE_125) -> bytes:
    """An integer-layout .cor file, 33,840 bytes, as tests/lmc/test_lmc_corfile.py builds it."""
    data = INT_LABEL.ljust(0x1C, b"\x20") + struct.pack("<d", scale)
    pairs = (((i % 2001) - 1000, 1500 - (i * 7 % 3001)) for i in range(4225))
    return data + b"".join(struct.pack("<ii", dx, dy) for dx, dy in pairs) + struct.pack("<i", 7)


def cfg(changes: dict[str, str | None] | None = None, extra: tuple[str, ...] = ()) -> bytes:
    """The fixture markcfg7 with some keys changed (a value) or removed (None)."""
    changes = changes or {}
    out = []
    for line in markcfg_text().splitlines():
        key = line.split("=", 1)[0]
        if key not in changes:
            out.append(line)
        elif changes[key] is not None:
            out.append(f"{key}={changes[key]}")
    out.extend(extra)
    return ("\n".join(out) + "\n").encode("utf-8")


def make_stick(
    tmp_path: Path,
    markcfg: bytes | None = None,
    *,
    pen: bytes | None = b"fixture",
    cor: bytes | None = b"fixture",
    cor_name: str = "jcz11.cor",
) -> Path:
    """A copy of one lens folder as it would come off the stick."""
    root = tmp_path / "stick" / "110mm"
    (root / "plug").mkdir(parents=True)
    (root / "plug" / "markcfg7").write_bytes(cfg() if markcfg is None else markcfg)
    if pen is not None:
        (root / "PARAM").mkdir()
        (root / "PARAM" / "MarkParam.lib").write_bytes(pen_bytes() if pen == b"fixture" else pen)
    if cor is not None:
        (root / cor_name).write_bytes(int_cor() if cor == b"fixture" else cor)
    return root


def toml_of(result: EzcadImport) -> dict:
    return tomllib.loads(result.toml)


def active_toml_lines(result: EzcadImport) -> list[str]:
    return [
        line
        for line in result.toml.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", "["))
    ]


# ------------------------------------------------------------------ the whole import


def test_reads_a_complete_lens_folder(tmp_path):
    root = make_stick(tmp_path)
    result = import_ezcad(root)
    assert isinstance(result, EzcadImport)
    assert result.markcfg_path == str(root / "plug" / "markcfg7")
    assert result.markcfg_sha256 == hashlib.sha256(cfg()).hexdigest()

    assert result.reading("FIELDSIZE").value == 125.0
    assert result.reading("FIELDSIZE").raw == "1.250000e+002"
    assert result.reading("GALVOX").value == 1.0
    assert result.reading("GALVONEGATE0").value == 0.0
    assert result.reading("GALVONEGATE1").value == 0.0
    assert result.reading("STARTMARKPORT").value == 14.0
    assert result.reading("m_nMarkStartPortLowValid").value == 0.0
    assert result.reading("REDLIGHTOUTPORT").value == 8.0
    assert result.reading("MINPWMFREQ").value == 20000.0
    assert result.reading("MAXPWMFREQ").value == 200000.0
    assert result.reading("m_nIPGOpenMoDelayTimeMs").value == 8.0
    assert result.reading("CORFILE").value == r"F:\jczEZCAD for ComMarker B4\110mm\jcz11.cor"

    cor = result.correction
    assert cor is not None
    assert cor.path == str(root / "jcz11.cor")
    assert cor.layout == "int"
    assert cor.size_bytes == 33_840
    assert cor.units_per_mm == SCALE_125
    assert cor.field_mm == pytest.approx(125.0)
    assert cor.sha256 == hashlib.sha256(int_cor()).hexdigest()
    assert result.correction_problem == ""

    assert result.pen_path == str(root / "PARAM" / "MarkParam.lib")
    assert result.pen_reading("STARTTC").value == -300.0
    assert result.pen_reading("LASEROFFTC").value == 150.0
    assert result.pen_reading("POLYTC").value == 100.0
    assert result.pen_reading("JUMPSPEED").value == 4000.0
    assert result.pen_reading("MARKSPEED").value == 1000.0
    assert result.pen_reading("POWERRATIO").value == 75.0
    assert result.pen_reading("FREQ").value == 20000.0


def test_the_toml_fragment_for_a_complete_folder(tmp_path):
    root = make_stick(tmp_path)
    result = import_ezcad(root)
    data = toml_of(result)
    assert data == {
        "field": {
            "field_size_mm": 125.0,
            "swap_xy": True,
            "cor_file": str(root / "jcz11.cor"),
            "cor_sha256": hashlib.sha256(int_cor()).hexdigest(),
        },
        "controller": {
            "red_light_bit": 8,
            "open_mo_delay_ms": 8.0,
            "preview_speed_mm_s": 3000.0,
            "laser_on_delay_us": -300,
            "laser_off_delay_us": 150,
            "polygon_delay_us": 100,
            "jump_speed_mm_s": 4000.0,
        },
    }


def test_toml_names_and_types_are_those_of_the_station_settings(tmp_path):
    data = toml_of(import_ezcad(make_stick(tmp_path)))
    for section, settings in (("field", FieldCalibration()), ("controller", ControllerSettings())):
        names = {f.name for f in dataclasses.fields(settings)}
        for name, value in data[section].items():
            assert name in names
            default = getattr(settings, name)
            if default is not None:
                assert type(value) is type(default), name
    assert isinstance(data["field"]["cor_file"], str)
    assert isinstance(data["field"]["cor_sha256"], str)


def test_every_toml_value_line_says_which_key_it_came_from(tmp_path):
    result = import_ezcad(make_stick(tmp_path))
    lines = active_toml_lines(result)
    assert lines
    expected = {
        "field_size_mm": "FIELDSIZE=1.250000e+002",
        "swap_xy": "GALVOX=1",
        "cor_file": "CORFILE=",
        "cor_sha256": "jcz11.cor",
        "red_light_bit": "REDLIGHTOUTPORT=8",
        "open_mo_delay_ms": "m_nIPGOpenMoDelayTimeMs=8",
        "preview_speed_mm_s": "REDLIGHTSPEED=3000",
        "laser_on_delay_us": "STARTTC=-300",
        "laser_off_delay_us": "LASEROFFTC=150",
        "polygon_delay_us": "POLYTC=100",
        "jump_speed_mm_s": "JUMPSPEED=4000.000000",
    }
    for line in lines:
        name = line.split("=", 1)[0].strip()
        assert "#" in line, line
        assert expected[name] in line.split("#", 1)[1], line


def test_the_toml_never_sets_the_pedal_the_frequency_band_or_the_flips(tmp_path):
    # These decide what may fire the laser, how hard, and where. They come from the doctor
    # steps and the source's nameplate, never from a file (commissioning step B9).
    result = import_ezcad(make_stick(tmp_path))
    data = toml_of(result)
    forbidden = {
        "pedal_bit",
        "pedal_pressed_level",
        "idle_input_word",
        "board_serial",
        "min_frequency_khz",
        "max_frequency_khz",
        "flip_x",
        "flip_y",
        "scale_x",
        "scale_y",
        "window_mm",
        "red_offset_mm",
        "red_scale",
    }
    for section in data.values():
        assert not forbidden & set(section)
    # but the report and the fragment say what the file holds for them
    assert "STARTMARKPORT=14" in result.toml
    assert "MINPWMFREQ=20000" in result.toml
    assert "GALVONEGATE0=0" in result.toml


def test_the_pens_speed_power_and_frequency_are_reported_but_never_proposed(tmp_path):
    result = import_ezcad(make_stick(tmp_path))
    assert "MARKSPEED" in result.report
    assert "POWERRATIO" in result.report
    for line in active_toml_lines(result):
        assert "MARKSPEED" not in line
        assert "POWERRATIO" not in line
        assert "FREQ=" not in line


# ------------------------------------------------------------------------ the report


def test_the_report_names_every_item_with_its_key_and_raw_text(tmp_path):
    report = import_ezcad(make_stick(tmp_path)).report
    for key, raw in [
        ("FIELDSIZE", "1.250000e+002"),
        ("GALVOX", "1"),
        ("GALVONEGATE0", "0"),
        ("GALVONEGATE1", "0"),
        ("STARTMARKPORT", "14"),
        ("m_nMarkStartPortLowValid", "0"),
        ("REDLIGHTOUTPORT", "8"),
        ("MINPWMFREQ", "20000"),
        ("MAXPWMFREQ", "200000"),
        ("m_nIPGOpenMoDelayTimeMs", "8"),
        ("STARTTC", "-300"),
        ("LASEROFFTC", "150"),
        ("POLYTC", "100"),
        ("JUMPSPEED", "4000.000000"),
    ]:
        assert f'{key} = "{raw}"' in report, key
    assert "Layout: int" in report
    assert "524.288" in report
    assert hashlib.sha256(int_cor()).hexdigest() in report
    assert "[field]" in report  # the fragment is part of the report


def test_every_value_in_the_report_is_marked_confirm_on_the_machine(tmp_path):
    report = import_ezcad(make_stick(tmp_path)).report
    value_lines = [line for line in report.splitlines() if ' = "' in line and "[" in line]
    assert value_lines
    for line in value_lines:
        if line.lstrip().startswith(("-", "#")):
            continue
        assert "confirm on the machine" in line, line


def test_every_key_the_tool_does_not_understand_is_listed(tmp_path):
    result = import_ezcad(make_stick(tmp_path))
    known = {k.key.casefold() for k in ezcad_import.MARKCFG_KEYS}
    file_keys = [line.split("=", 1)[0] for line in markcfg_text().splitlines() if "=" in line]
    unknown = [k for k in file_keys if k.casefold() not in known]
    assert "FPK" in unknown
    assert "GALVOASPECT0" in unknown
    listed = {key for key, _raw in result.unknown_keys}
    assert listed == set(unknown)
    for key in unknown:
        assert f"  {key} = " in result.report, key


def test_unknown_keys_in_the_default_pen_are_listed(tmp_path):
    result = import_ezcad(make_stick(tmp_path))
    assert ("ENDTC", "300") in result.pen_unknown_keys
    assert "ENDTC" in result.report
    assert "Steel black" in result.report  # other pens are named, not dropped


def test_the_dialog_password_is_never_shown(tmp_path):
    result = import_ezcad(make_stick(tmp_path))
    assert "not-a-real-password" not in result.report
    assert "not-a-real-password" not in result.toml
    assert "PSW" in result.report


def test_a_value_that_is_not_found_is_said_and_left_out(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg({"GALVOX": None, "REDLIGHTSPEED": None})))
    assert result.reading("GALVOX").raw is None
    assert result.reading("GALVOX").value is None
    assert "not found" in result.reading("GALVOX").problem
    assert "GALVOX" in result.report
    data = toml_of(result)
    assert "swap_xy" not in data["field"]
    assert "preview_speed_mm_s" not in data["controller"]
    assert "field_size_mm" in data["field"]


# ---------------------------------------------------------------- tolerant reading


def test_a_byte_order_mark_crlf_and_odd_spacing_are_tolerated(tmp_path):
    lines = cfg().decode("ascii").splitlines()
    spaced = []
    for line in lines:
        key, equals, value = line.partition("=")
        spaced.append(f"  {key}\t =  {value}  " if equals else line)
    data = b"\xef\xbb\xbf" + "\r\n".join(spaced).encode("ascii") + b"\r\n"
    result = import_ezcad(make_stick(tmp_path, data))
    plain = toml_of(import_ezcad(make_stick(tmp_path / "plain")))
    odd = toml_of(result)
    plain["field"].pop("cor_file")  # the two copies sit in different folders
    odd["field"].pop("cor_file")
    assert odd == plain
    assert result.reading("FIELDSIZE").raw == "1.250000e+002"
    assert result.unknown_keys == import_ezcad(tmp_path / "plain" / "stick").unknown_keys


def test_gbk_and_latin1_bytes_in_unknown_values_and_comments_are_tolerated(tmp_path):
    data = cfg().replace(
        b"STOPIOMSG0=\n",
        "STOPIOMSG0=急停\n".encode("gbk")
        + b"; caf\xe9 comment in Latin-1\n"
        + b"STOPIOMSG1=\xff\xfe\x80 not text\n",
    )
    result = import_ezcad(make_stick(tmp_path, data))
    listed = dict(result.unknown_keys)
    assert listed["STOPIOMSG0"] == "急停"
    assert "STOPIOMSG1" in listed
    assert toml_of(result)["field"]["field_size_mm"] == 125.0


def test_a_utf16_file_is_read(tmp_path):
    data = cfg().decode("ascii").encode("utf-16")
    result = import_ezcad(make_stick(tmp_path, data))
    assert result.reading("FIELDSIZE").value == 125.0


def test_a_repeated_key_with_the_same_value_is_reported_and_used(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg(extra=("GALVOX=1",))))
    assert any("GALVOX" in item for item in result.repeated_keys)
    assert "GALVOX" in result.report.split("Repeated keys", 1)[1]
    assert toml_of(result)["field"]["swap_xy"] is True


def test_a_repeated_key_with_different_values_is_reported_and_not_used(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg(extra=("GALVOX=0",))))
    assert any("GALVOX" in item for item in result.repeated_keys)
    reading = result.reading("GALVOX")
    assert reading.value is None
    assert "different values" in reading.problem
    assert "swap_xy" not in toml_of(result)["field"]


def test_keys_are_matched_without_regard_to_case_and_a_case_twin_is_a_repeat(tmp_path):
    data = cfg({"FIELDSIZE": None}, extra=("fieldsize=125", "FieldSize=110"))
    result = import_ezcad(make_stick(tmp_path, data))
    assert any("fieldsize" in item.casefold() for item in result.repeated_keys)
    assert result.reading("FIELDSIZE").value is None


def test_sections_are_tolerated_and_listed(tmp_path):
    data = cfg(extra=("[EXTRA]", "SOMETHING=1"))
    result = import_ezcad(make_stick(tmp_path, data))
    assert result.sections == ("LMC_CFG", "EXTRA")
    assert ("SOMETHING", "1") in result.unknown_keys
    assert result.reading("FIELDSIZE").value == 125.0


def test_a_missing_header_is_a_warning_not_a_failure(tmp_path):
    data = cfg().replace(b"[LMC_CFG]\n", b"")
    result = import_ezcad(make_stick(tmp_path, data))
    assert any("[LMC_CFG]" in w for w in result.warnings)
    assert result.reading("FIELDSIZE").value == 125.0


def test_lines_without_an_equals_sign_are_listed(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg(extra=("THIS LINE HAS NO EQUALS",))))
    assert any("THIS LINE HAS NO EQUALS" in item for item in result.odd_lines)
    assert "THIS LINE HAS NO EQUALS" in result.report


@pytest.mark.parametrize(
    "raw", ["nan", "inf", "-inf", "1_25", "0x7d", "125 ; comment", "125mm", "", "1e", "١٢٥"]
)
def test_a_number_that_is_not_plain_decimal_is_not_used(tmp_path, raw):
    result = import_ezcad(make_stick(tmp_path, cfg({"FIELDSIZE": raw})))
    reading = result.reading("FIELDSIZE")
    assert reading.value is None
    assert reading.problem
    assert "field_size_mm" not in toml_of(result)["field"]


@pytest.mark.parametrize(
    "garbage",
    [
        b"",
        b"\x00" * 100,
        bytes(range(256)) * 4,
        b"=\n==\n[\n]\n[]\n=x\n\xff=\xff\n",
        b"\xef\xbb\xbf",
        b"\xff\xfe",
        b"\xff\xfe\x00",
        b"[LMC_CFG\nFIELDSIZE",
    ],
)
def test_a_strange_markcfg7_never_raises_anything_but_a_report(tmp_path, garbage):
    result = import_ezcad(make_stick(tmp_path, garbage))
    assert isinstance(result.report, str)
    assert isinstance(result.toml, str)
    tomllib.loads(result.toml)
    assert result.reading("FIELDSIZE").value is None


# ------------------------------------------------------------- the correction file


def test_the_cor_file_is_found_by_name_anywhere_ignoring_case(tmp_path):
    root = make_stick(tmp_path, cor=None)
    (root / "deep" / "er").mkdir(parents=True)
    (root / "deep" / "er" / "JCZ11.COR").write_bytes(int_cor())
    result = import_ezcad(root)
    assert result.correction is not None
    assert result.correction.path == str(root / "deep" / "er" / "JCZ11.COR")


def test_a_cor_path_with_forward_slashes_is_resolved_by_its_last_part(tmp_path):
    root = make_stick(tmp_path, cfg({"CORFILE": "F:/some where/jcz11.cor"}))
    assert import_ezcad(root).correction is not None


def test_a_missing_cor_file_is_reported_and_left_out(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cor=None))
    assert result.correction is None
    assert "jcz11.cor" in result.correction_problem
    assert "no file" in result.correction_problem.casefold()
    data = toml_of(result)
    assert "cor_file" not in data["field"]
    assert "cor_sha256" not in data["field"]
    assert data["field"]["field_size_mm"] == 125.0


def test_several_matching_cor_files_are_reported_and_none_is_taken(tmp_path):
    root = make_stick(tmp_path)
    (root / "backup").mkdir()
    (root / "backup" / "Jcz11.cor").write_bytes(int_cor())
    result = import_ezcad(root)
    assert result.correction is None
    assert "2" in result.correction_problem or "several" in result.correction_problem
    assert "cor_file" not in toml_of(result)["field"]


def test_other_cor_files_are_mentioned_but_never_taken(tmp_path):
    root = make_stick(tmp_path, cfg({"CORFILE": ""}), cor_name="jcz20.cor")
    result = import_ezcad(root)
    assert result.correction is None
    assert "jcz20.cor" in result.report
    assert "cor_file" not in toml_of(result)["field"]


def test_a_cor_file_the_reader_refuses_is_reported_not_raised(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cor=int_cor()[:-1]))
    assert result.correction is None
    assert "33840" in result.correction_problem
    assert "cor_file" not in toml_of(result)["field"]
    assert result.correction_problem in result.report


def test_correction_switched_off_in_ezcad_keeps_the_cor_out_of_the_toml(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg({"ENABLECORFILE": "0"})))
    assert any("ENABLECORFILE" in w for w in result.warnings)
    assert "cor_file" not in toml_of(result)["field"]


def test_field_size_from_file_and_cor_must_agree(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cor=int_cor(scale=65536 / 110)))
    assert "field_size_mm" not in toml_of(result)["field"]
    assert any("125" in w and "110" in w for w in result.warnings)


def test_field_size_agreeing_within_half_a_percent_is_proposed(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cor=int_cor(scale=65536 / 125.5)))
    assert toml_of(result)["field"]["field_size_mm"] == 125.0


def test_without_fieldsize_the_cor_scale_gives_the_field_size(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg({"FIELDSIZE": None})))
    assert toml_of(result)["field"]["field_size_mm"] == pytest.approx(125.0)
    line = next(x for x in active_toml_lines(result) if x.startswith("field_size_mm"))
    assert ".cor header scale" in line
    assert "FIELDSIZE not found" in line


def test_without_fieldsize_or_cor_the_field_size_is_left_out(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg({"FIELDSIZE": None}), cor=None))
    assert "field_size_mm" not in toml_of(result)["field"]
    assert "# field_size_mm: not set here" in result.toml


@pytest.mark.parametrize("size", ["10", "1000", "0", "-125"])
def test_a_field_size_outside_50_to_400_mm_is_left_out(tmp_path, size):
    result = import_ezcad(make_stick(tmp_path, cfg({"FIELDSIZE": size}), cor=None))
    assert "field_size_mm" not in toml_of(result)["field"]


# --------------------------------------------------------------- particular values


@pytest.mark.parametrize("value", ["2", "-1", "0.5"])
def test_a_galvo_x_value_that_is_not_0_or_1_is_left_out(tmp_path, value):
    result = import_ezcad(make_stick(tmp_path, cfg({"GALVOX": value})))
    assert "swap_xy" not in toml_of(result)["field"]


def test_galvo_x_0_proposes_no_swap(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg({"GALVOX": "0"})))
    assert toml_of(result)["field"]["swap_xy"] is False


@pytest.mark.parametrize("value", ["-1", "16", "8.5"])
def test_a_red_light_port_that_is_not_a_bit_is_left_out(tmp_path, value):
    result = import_ezcad(make_stick(tmp_path, cfg({"REDLIGHTOUTPORT": value})))
    assert "red_light_bit" not in toml_of(result)["controller"]
    assert f'REDLIGHTOUTPORT = "{value}"' in result.report


def test_an_active_low_red_light_is_left_out_with_a_warning(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg({"m_nRedLightOutportLowValid": "1"})))
    assert "red_light_bit" not in toml_of(result)["controller"]
    assert any("m_nRedLightOutportLowValid" in w for w in result.warnings)


def test_a_frequency_band_narrower_than_the_stations_is_a_warning(tmp_path):
    result = import_ezcad(make_stick(tmp_path, cfg({"MINPWMFREQ": "40000"})))
    assert any("MINPWMFREQ" in w for w in result.warnings)
    assert "min_frequency_khz" not in toml_of(result)["controller"]


def test_the_stock_frequency_band_raises_no_warning(tmp_path):
    result = import_ezcad(make_stick(tmp_path))
    assert not any("FREQ" in w for w in result.warnings)


@pytest.mark.parametrize(
    ("key", "value"),
    [("FIELDOFFSETX", "1.5"), ("FIELDANGLE", "2"), ("LASERTYPE", "4"), ("CFGSIZE", "999")],
)
def test_unexpected_machine_values_are_warnings(tmp_path, key, value):
    result = import_ezcad(make_stick(tmp_path, cfg({key: value})))
    assert any(key in w for w in result.warnings)


def test_the_stock_fixture_raises_no_warnings(tmp_path):
    assert import_ezcad(make_stick(tmp_path)).warnings == ()


def test_a_negative_laser_off_delay_is_left_out(tmp_path):
    pen = pen_bytes().replace(b"LASEROFFTC=150", b"LASEROFFTC=-150")
    result = import_ezcad(make_stick(tmp_path, pen=pen))
    assert "laser_off_delay_us" not in toml_of(result)["controller"]


def test_a_delay_that_is_not_whole_microseconds_is_left_out(tmp_path):
    pen = pen_bytes().replace(b"STARTTC=-300", b"STARTTC=-300.5")
    result = import_ezcad(make_stick(tmp_path, pen=pen))
    assert "laser_on_delay_us" not in toml_of(result)["controller"]


def test_a_delay_written_as_a_float_with_no_fraction_is_taken(tmp_path):
    pen = pen_bytes().replace(b"STARTTC=-300", b"STARTTC=-3.000000e+002")
    result = import_ezcad(make_stick(tmp_path, pen=pen))
    assert toml_of(result)["controller"]["laser_on_delay_us"] == -300


# --------------------------------------------------------------------- the pen file


def test_no_pen_library_is_reported_and_the_pen_lines_are_left_out(tmp_path):
    result = import_ezcad(make_stick(tmp_path, pen=None))
    assert result.pen_path is None
    assert "MarkParam.lib" in result.pen_problem
    controller = toml_of(result)["controller"]
    for name in ("laser_on_delay_us", "laser_off_delay_us", "polygon_delay_us", "jump_speed_mm_s"):
        assert name not in controller
    assert controller["open_mo_delay_ms"] == 8.0


def test_a_pen_library_without_a_default_pen_is_reported(tmp_path):
    pen = pen_bytes().replace(b"[Default]", b"[Mine]")
    result = import_ezcad(make_stick(tmp_path, pen=pen))
    assert "Default" in result.pen_problem
    assert "Mine" in result.report
    assert "laser_on_delay_us" not in toml_of(result)["controller"]


def test_several_pen_libraries_are_reported_and_none_is_used(tmp_path):
    root = make_stick(tmp_path)
    (root / "markparam.LIB").write_bytes(pen_bytes())
    result = import_ezcad(root)
    assert result.pen_path is None
    assert "laser_on_delay_us" not in toml_of(result)["controller"]


def test_a_pen_library_of_garbage_is_reported_not_raised(tmp_path):
    result = import_ezcad(make_stick(tmp_path, pen=bytes(range(256)) * 10))
    assert "Default" in result.pen_problem
    assert "laser_on_delay_us" not in toml_of(result)["controller"]


# -------------------------------------------------------------------------- refusals


def refused(folder, match: str) -> str:
    with pytest.raises(ConfigError, match=match) as caught:
        import_ezcad(folder)
    message = str(caught.value)
    assert message.endswith(".")
    assert "\n" not in message
    return message


def test_a_folder_that_does_not_exist_is_refused(tmp_path):
    refused(tmp_path / "nothing", "not a folder")


def test_a_folder_without_markcfg7_is_refused(tmp_path):
    (tmp_path / "plug").mkdir()
    (tmp_path / "plug" / "markcfg0").write_bytes(cfg())
    refused(tmp_path, "markcfg7")


def test_two_lens_folders_are_refused_rather_than_one_being_picked(tmp_path):
    make_stick(tmp_path)
    other = tmp_path / "stick" / "200mm" / "plug"
    other.mkdir(parents=True)
    (other / "MARKCFG7").write_bytes(cfg())
    message = refused(tmp_path / "stick", "markcfg7")
    assert "2" in message


def test_a_huge_markcfg7_is_refused(tmp_path):
    root = make_stick(tmp_path, cfg() + b"X=1\n" * 300_000)
    refused(root, "1000000 bytes")


# ------------------------------------------------------------------- side effects


def snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_nothing_on_disk_changes(tmp_path):
    root = make_stick(tmp_path)
    before = snapshot(tmp_path)
    names_before = sorted(str(p) for p in tmp_path.rglob("*"))
    import_ezcad(root)
    assert snapshot(tmp_path) == before
    assert sorted(str(p) for p in tmp_path.rglob("*")) == names_before


def test_a_linked_folder_is_not_followed(tmp_path):
    root = make_stick(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "jcz11.cor").write_bytes(int_cor())
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not allow symbolic links here")
    assert import_ezcad(root).correction is not None  # only the one inside counts


# ------------------------------------------------------------------- module shape


def test_the_key_table_is_data_with_a_source_for_every_name():
    keys = [k.key.casefold() for k in ezcad_import.MARKCFG_KEYS]
    assert len(keys) == len(set(keys))
    pen = [k.key.casefold() for k in ezcad_import.PEN_KEYS]
    assert len(pen) == len(set(pen))
    for entry in (*ezcad_import.MARKCFG_KEYS, *ezcad_import.PEN_KEYS):
        assert entry.source.startswith("report 05")
        assert entry.label


# --------------------------------------------------------------------------- main


def test_main_prints_the_report_and_succeeds(tmp_path, capsys):
    root = make_stick(tmp_path)
    assert main([str(root)]) == 0
    out = capsys.readouterr().out
    assert "FIELDSIZE" in out
    assert "[field]" in out


def test_main_fails_with_one_sentence_on_a_bad_folder(tmp_path, capsys):
    assert main([str(tmp_path / "nothing")]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not a folder" in captured.err
