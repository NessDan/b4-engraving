"""Read the EZCAD2 files copied from the machine's USB stick, and say what they hold.

Contract: docs/superpowers/specs/contracts/station.md, "tools/ezcad_import.py". Used at
commissioning step B9 (docs/commissioning.md) as ``laserctl ezcad-import <folder>`` or
``python -m laserstation.tools.ezcad_import <folder>``.

Given the folder of one lens (for example the stick's ``110mm`` folder), it reads:

* ``markcfg7``, EZCAD2's machine configuration: plain ``KEY=VALUE`` text;
* the ``.cor`` lens-correction file that ``markcfg7`` names, found by file name anywhere in the
  folder, with :func:`laserstation.lmc.corfile.read_cor`;
* ``MarkParam.lib``, EZCAD2's pen library, if there is one, for the ``Default`` pen.

It returns an :class:`EzcadImport` holding every value with the key it came from and its raw
text, a plain-text report, and a TOML fragment for ``station.toml``. It changes nothing on disk.

Nothing is guessed. A value that is missing, repeated with different values, or not a plain
number is reported and left out of the TOML. Settings that decide what may fire the laser, how
hard, or where (the pedal, the frequency band, the flips, the scale trims) are never set from
these files; their raw values appear as comments for the person doing the commissioning.

NOT VERIFIED: every key name below comes from research report 05
(docs/research/05-ezcad-config-formats.md), which no second agent has checked and which was
written before anyone saw this machine's files. The names are kept as data in the tables
below, each with the report section it came from, so a wrong one is a one-line fix. Every key
in the file that is not in a table is listed in the report, so nothing the file says is
silently dropped.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace

from laserstation.errors import ConfigError
from laserstation.lmc.corfile import read_cor
from laserstation.model import ControllerSettings

# ------------------------------------------------------------ names, as data, from report 05

MARKCFG_NAME = "markcfg7"
"""report 05, section 1.1. ``markcfg0`` sits beside it and is never read."""
OTHER_MARKCFG_NAME = "markcfg0"
PEN_LIBRARY_NAME = "MarkParam.lib"
"""report 05, section 1.3 (a forum thread, and MeerK40t's importer)."""
DEFAULT_PEN = "Default"
"""report 05, section 1.3 and section 5.2 step 12."""
EXPECTED_HEADER = "[LMC_CFG]"
"""report 05, section 1.1: the first line of both samples."""
EXPECTED_CFGSIZE = 12824
"""report 05, section 1.1: both samples. Probably the size of EZCAD2's settings structure."""
EXPECTED_LASERTYPE = 3
"""report 05, section 1.2: 3 is fibre."""

FIELD_SECTION = "field"
CONTROLLER_SECTION = "controller"
"""TOML table names for FieldCalibration and ControllerSettings. config.py did not exist when
this was written; if it chooses other names, change these two lines."""

MAX_TEXT_BYTES = 1_000_000
"""Real files are about 10 KB (report 05, section 1). Anything over this is not one."""
FIELD_RANGE_MM = (50.0, 400.0)
"""report 05, section 5.2 step 7: a field size outside this is not believed."""
FIELD_AGREEMENT = 0.005
"""report 05, section 5.2 step 7: FIELDSIZE and the .cor scale must agree within 0.5 %."""
CONFIRM = "confirm on the machine"


@dataclass(frozen=True)
class KeyName:
    """One key this tool understands."""

    role: str
    """What the code calls it."""
    key: str
    """The key as report 05 spells it. Matched without regard to case."""
    label: str
    unit: str
    source: str
    """Where the name came from."""


_S11 = "report 05, section 1.1"
_S12 = "report 05, section 1.2"
_S13 = "report 05, section 1.3 (MeerK40t materialmanager.py L1746-1805)"

MARKCFG_KEYS: tuple[KeyName, ...] = (
    KeyName("cfg_size", "CFGSIZE", "Settings size (format check)", "", _S11),
    KeyName("laser_type", "LASERTYPE", "Laser type (3 = fibre)", "", _S12),
    KeyName("field_size", "FIELDSIZE", "Field size", "mm", _S12),
    KeyName("field_offset_x", "FIELDOFFSETX", "Field offset X", "mm", _S12),
    KeyName("field_offset_y", "FIELDOFFSETY", "Field offset Y", "mm", _S12),
    KeyName("field_angle", "FIELDANGLE", "Field angle", "degrees", _S12),
    KeyName("galvo_x", "GALVOX", "Which galvo is X (1 = galvo 2, 0 = galvo 1)", "", _S12),
    KeyName("negate_0", "GALVONEGATE0", "Negate galvo 1", "", _S12),
    KeyName("negate_1", "GALVONEGATE1", "Negate galvo 2", "", _S12),
    KeyName("enable_cor", "ENABLECORFILE", "Use the correction file", "", _S12),
    KeyName("cor_file", "CORFILE", "Correction file named", "", _S12),
    KeyName("start_port", "STARTMARKPORT", "Start-mark input port", "", _S12),
    KeyName("start_low", "m_nMarkStartPortLowValid", "Start-mark port active-low flag", "", _S12),
    KeyName("start_pulse", "STARTSIGNALPULSEMODE", "Start-mark pulse mode", "", _S12),
    KeyName("red_port", "REDLIGHTOUTPORT", "Red-light output port", "", _S12),
    KeyName("red_low", "m_nRedLightOutportLowValid", "Red-light port active-low flag", "", _S12),
    KeyName("red_speed", "REDLIGHTSPEED", "Red-light speed", "mm/s", _S12),
    KeyName("red_offset_x", "REDLIGHTOFFSETX", "Red-light offset X", "mm", _S12),
    KeyName("red_offset_y", "REDLIGHTOFFSETY", "Red-light offset Y", "mm", _S12),
    KeyName("red_scale_x", "REDLIGHTSCALE", "Red-light scale X", "", _S12),
    KeyName("red_scale_y", "REDLIGHTSCALEY", "Red-light scale Y", "", _S12),
    KeyName("min_freq", "MINPWMFREQ", "Lowest frequency", "Hz", _S12),
    KeyName("max_freq", "MAXPWMFREQ", "Highest frequency", "Hz", _S12),
    KeyName("open_mo", "m_nIPGOpenMoDelayTimeMs", "Open-MO delay", "ms", _S12),
    KeyName("pulse_width", "m_bEnableIPGSetPulseWidth", "Pulse-width control (MOPA)", "", _S12),
)

PEN_KEYS: tuple[KeyName, ...] = (
    KeyName("loop", "LOOP", "Passes", "", _S13),
    KeyName("mark_speed", "MARKSPEED", "Mark speed", "mm/s", _S13),
    KeyName("power", "POWERRATIO", "Power", "%", _S13),
    KeyName("freq", "FREQ", "Frequency", "Hz", _S13),
    KeyName("q_pulse", "QPULSEWIDTH", "Q pulse width (MOPA)", "", _S13),
    KeyName("jump_speed", "JUMPSPEED", "Jump speed", "mm/s", _S13),
    KeyName("start_tc", "STARTTC", "Start TC (laser-on delay)", "us", _S13),
    KeyName("laser_off_tc", "LASEROFFTC", "Laser Off TC", "us", _S13),
    KeyName("poly_tc", "POLYTC", "Polygon TC", "us", _S13),
)

HIDDEN_KEYS = frozenset({"psw"})
"""report 05, section 1.2: PSW is the password of EZCAD2's settings dialog. Never shown."""

_TEXT_ROLES = frozenset({"cor_file"})
_COMMENT_STARTS = (b";", b"#", b"//")
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\Z")
_MAX_ODD_LINES = 100


# ----------------------------------------------------------------------------- results


@dataclass(frozen=True)
class Reading:
    """One value as a file states it."""

    label: str
    key: str
    """The key as written in the file, or as the table spells it when it was not found."""
    file: str
    raw: str | None
    """The text after ``=``, without surrounding spaces. None when the key was not found."""
    value: float | str | None
    """The number (or, for a path, the text). None when it cannot be used."""
    unit: str = ""
    problem: str = ""
    """Empty when the value can be used; otherwise why not, in a few words."""


@dataclass(frozen=True)
class CorrectionInfo:
    path: str
    layout: str
    size_bytes: int
    units_per_mm: float
    field_mm: float
    """65536 / units_per_mm, the field the scale implies."""
    sha256: str


@dataclass(frozen=True)
class Proposal:
    """One line of the TOML fragment."""

    section: str
    name: str
    value: bool | int | float | str
    comment: str


@dataclass(frozen=True)
class LeftOut:
    """A setting the fragment does not set, and why."""

    section: str
    name: str
    reason: str


@dataclass(frozen=True)
class EzcadImport:
    folder: str
    markcfg_path: str
    markcfg_sha256: str
    sections: tuple[str, ...]
    readings: tuple[Reading, ...]
    unknown_keys: tuple[tuple[str, str], ...]
    """Every ``KEY=VALUE`` line of markcfg7 whose key is not in MARKCFG_KEYS, in file order."""
    repeated_keys: tuple[str, ...]
    odd_lines: tuple[str, ...]
    """Lines of markcfg7 that are neither blank, a comment, a section nor ``KEY=VALUE``."""
    cor_name: str
    correction: CorrectionInfo | None
    correction_problem: str
    other_cor_files: tuple[str, ...]
    pen_path: str | None
    pen_problem: str
    pen_readings: tuple[Reading, ...]
    pen_unknown_keys: tuple[tuple[str, str], ...]
    other_pens: tuple[str, ...]
    proposals: tuple[Proposal, ...]
    left_out: tuple[LeftOut, ...]
    warnings: tuple[str, ...]
    toml: str = ""
    report: str = ""

    def reading(self, key: str) -> Reading:
        return _find(self.readings, key)

    def pen_reading(self, key: str) -> Reading:
        return _find(self.pen_readings, key)


def _find(readings: Sequence[Reading], key: str) -> Reading:
    for reading in readings:
        if reading.key.casefold() == key.casefold():
            return reading
    raise KeyError(key)


# ---------------------------------------------------------------------------- the API


def import_ezcad(folder: str | os.PathLike[str]) -> EzcadImport:
    """Read one lens folder copied from the stick. Changes nothing on disk.

    Raises ``ConfigError`` only when there is nothing to read: the folder is missing, it holds
    no markcfg7 or several, or markcfg7 cannot be read or is far too big. Everything odd inside
    the files is reported in the result instead.
    """
    root = os.fspath(folder)
    if not os.path.isdir(root):
        raise ConfigError(f"{root} is not a folder.")
    files = _all_files(root)

    markcfgs = [p for p in files if _named(p, MARKCFG_NAME)]
    if not markcfgs:
        raise ConfigError(f"No file named {MARKCFG_NAME} was found in {root}.")
    if len(markcfgs) > 1:
        raise ConfigError(
            f"{len(markcfgs)} files named {MARKCFG_NAME} were found in {root} "
            f"({', '.join(markcfgs)}); give the folder of one lens, such as 110mm."
        )
    markcfg_path = markcfgs[0]
    data = _read_text_file(markcfg_path)
    if data is None:
        raise ConfigError(
            f"The file {markcfg_path} is more than {MAX_TEXT_BYTES} bytes, which is too big "
            f"to be a {MARKCFG_NAME}."
        )

    parsed = _parse(data)
    groups = _groups(parsed.entries)
    readings = tuple(_read(groups, spec, MARKCFG_NAME) for spec in MARKCFG_KEYS)
    by_role = {spec.role: r for spec, r in zip(MARKCFG_KEYS, readings, strict=True)}
    known = {spec.key.casefold() for spec in MARKCFG_KEYS}
    unknown = tuple((e.key, _hidden(e)) for e in parsed.entries if e.key.casefold() not in known)
    repeated = _repeats(groups, known, MARKCFG_NAME)

    warnings = _machine_warnings(parsed, by_role)
    if any(_named(p, OTHER_MARKCFG_NAME) for p in files):
        warnings.append(f"A {OTHER_MARKCFG_NAME} is also in the folder; it was not read.")

    cor_name, correction, cor_problem = _find_correction(files, by_role["cor_file"])
    other_cors = tuple(
        p
        for p in files
        if p.casefold().endswith(".cor") and (correction is None or p != correction.path)
    )

    pen = _read_pen(files)
    pen_by_role = {spec.role: r for spec, r in zip(PEN_KEYS, pen.readings, strict=True)}

    proposals, left_out = _propose(by_role, pen_by_role, correction, cor_problem, warnings)

    result = EzcadImport(
        folder=root,
        markcfg_path=markcfg_path,
        markcfg_sha256=hashlib.sha256(data).hexdigest(),
        sections=parsed.sections,
        readings=readings,
        unknown_keys=unknown,
        repeated_keys=repeated + pen.repeated,
        odd_lines=parsed.odd_lines,
        cor_name=cor_name,
        correction=correction,
        correction_problem=cor_problem,
        other_cor_files=other_cors,
        pen_path=pen.path,
        pen_problem=pen.problem,
        pen_readings=pen.readings,
        pen_unknown_keys=pen.unknown,
        other_pens=pen.other_pens,
        proposals=tuple(proposals),
        left_out=tuple(left_out),
        warnings=tuple(warnings),
    )
    result = replace(result, toml=format_toml(result))
    return replace(result, report=format_report(result))


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m laserstation.tools.ezcad_import <folder>``: print the report."""
    parser = argparse.ArgumentParser(
        prog="python -m laserstation.tools.ezcad_import",
        description="Read the EZCAD2 files copied from the laser's USB stick. Changes nothing.",
    )
    parser.add_argument("folder", help="the folder of one lens, for example 110mm")
    args = parser.parse_args(argv)
    try:
        result = import_ezcad(args.folder)
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    try:
        sys.stdout.write(result.report)
    except UnicodeEncodeError:
        sys.stdout.write(result.report.encode("ascii", "backslashreplace").decode("ascii"))
    return 0


# ------------------------------------------------------------------------- the files


def _all_files(root: str) -> list[str]:
    """Every regular file under root, in a stable order, without following links."""
    found = []
    for directory, folders, names in os.walk(root, followlinks=False):
        folders.sort()
        for name in sorted(names):
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                found.append(path)
    return found


def _named(path: str, name: str) -> bool:
    return os.path.basename(path).casefold() == name.casefold()


def _read_text_file(path: str) -> bytes | None:
    """The file's bytes; None if it is bigger than MAX_TEXT_BYTES; ConfigError if unreadable."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_TEXT_BYTES + 1)
    except OSError as exc:
        raise ConfigError(f"The file {path} could not be read.") from exc
    return None if len(data) > MAX_TEXT_BYTES else data


# ------------------------------------------------------------------- KEY=VALUE parsing


@dataclass(frozen=True)
class _Entry:
    section: str
    key: str
    raw: str
    line: int


@dataclass(frozen=True)
class _Parsed:
    entries: tuple[_Entry, ...]
    sections: tuple[str, ...]
    odd_lines: tuple[str, ...]
    first_line: str | None


def _parse(data: bytes) -> _Parsed:
    """Tolerant ``KEY=VALUE`` reading: BOM, CRLF, spaces, sections, any bytes in values."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        data = data.decode("utf-16", errors="replace").encode("utf-8")
    elif data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    entries: list[_Entry] = []
    sections: list[str] = []
    odd: list[str] = []
    first: str | None = None
    section = ""
    for number, line in enumerate(data.splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith(_COMMENT_STARTS):
            continue
        if first is None:
            first = _decode(text)
        if len(text) >= 2 and text.startswith(b"[") and text.endswith(b"]"):
            section = _decode(text[1:-1].strip())
            sections.append(section)
            continue
        key, equals, value = text.partition(b"=")
        key = key.strip()
        if not equals or not key or not all(0x20 <= b < 0x7F for b in key):
            odd.append(f"line {number}: {_clean(_decode(text))[:80]}")
            continue
        entries.append(_Entry(section, key.decode("ascii"), _decode(value.strip()), number))
    if len(odd) > _MAX_ODD_LINES:
        odd = [*odd[:_MAX_ODD_LINES], f"and {len(odd) - _MAX_ODD_LINES} more lines"]
    return _Parsed(tuple(entries), tuple(sections), tuple(odd), first)


def _decode(data: bytes) -> str:
    """ASCII, else UTF-8, else GBK (EZCAD2's Chinese texts), else Latin-1, which never fails."""
    for encoding in ("ascii", "utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _groups(entries: Sequence[_Entry]) -> dict[str, list[_Entry]]:
    groups: dict[str, list[_Entry]] = {}
    for entry in entries:
        groups.setdefault(entry.key.casefold(), []).append(entry)
    return groups


def _hidden(entry: _Entry) -> str:
    return "(value not shown)" if entry.key.casefold() in HIDDEN_KEYS else entry.raw


def _repeats(groups: dict[str, list[_Entry]], known: set[str], where: str) -> tuple[str, ...]:
    found = []
    for name, entries in groups.items():
        if len(entries) < 2:
            continue
        lines = ", ".join(str(e.line) for e in entries)
        values = ", ".join(f'"{_clean(_hidden(e))}"' for e in entries)
        if name not in known:
            verdict = "not used by this tool"
        elif len({e.raw for e in entries}) == 1:
            verdict = "the same value each time, so it is used"
        else:
            verdict = "the values differ, so none is used"
        keys = "/".join(dict.fromkeys(e.key for e in entries))
        found.append(
            f"{where}: {keys} appears {len(entries)} times (lines {lines}): {values}; {verdict}"
        )
    return tuple(found)


def _number(raw: str) -> float | None:
    """A plain decimal number, as C's printf writes them. No nan, inf, hex or underscores."""
    if not raw.isascii() or not _NUMBER.match(raw):
        return None
    value = float(raw)
    return value if math.isfinite(value) else None


def _read(groups: dict[str, list[_Entry]], spec: KeyName, file: str) -> Reading:
    entries = groups.get(spec.key.casefold(), [])
    if not entries:
        return Reading(spec.label, spec.key, file, None, None, spec.unit, "not found")
    raw = entries[0].raw
    key = entries[0].key
    if len({e.raw for e in entries}) > 1:
        return Reading(
            spec.label, key, file, raw, None, spec.unit, "repeated with different values"
        )
    if spec.role in _TEXT_ROLES:
        return Reading(spec.label, key, file, raw, raw, spec.unit)
    value = _number(raw)
    if value is None:
        return Reading(spec.label, key, file, raw, None, spec.unit, "not a plain decimal number")
    return Reading(spec.label, key, file, raw, value, spec.unit)


def _whole(reading: Reading) -> int | None:
    value = reading.value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _number_of(reading: Reading) -> float | None:
    return reading.value if isinstance(reading.value, float) else None


# ----------------------------------------------------------------- correction and pens


def _find_correction(
    files: Sequence[str], cor_file: Reading
) -> tuple[str, CorrectionInfo | None, str]:
    """(the name looked for, the file read, or why none was)."""
    if cor_file.problem:
        return "", None, f"CORFILE is {cor_file.problem}, so no correction file was looked for."
    name = re.split(r"[\\/]", str(cor_file.value))[-1].strip()
    if not name:
        return "", None, "CORFILE names no correction file."
    matches = [p for p in files if _named(p, name)]
    if not matches:
        return name, None, f"No file named {name} was found in the folder."
    if len(matches) > 1:
        return (
            name,
            None,
            f"{len(matches)} files are named {name} ({', '.join(matches)}); none was taken, "
            f"because there must be exactly one.",
        )
    path = matches[0]
    try:
        table = read_cor(path)
        size = os.path.getsize(path)
    except ConfigError as exc:
        return name, None, str(exc)
    except OSError:
        return name, None, f"The correction file {path} could not be read."
    info = CorrectionInfo(
        path=path,
        layout=table.layout,
        size_bytes=size,
        units_per_mm=table.units_per_mm,
        field_mm=65536 / table.units_per_mm,
        sha256=table.sha256,
    )
    return name, info, ""


@dataclass(frozen=True)
class _Pen:
    path: str | None
    problem: str
    readings: tuple[Reading, ...]
    unknown: tuple[tuple[str, str], ...]
    other_pens: tuple[str, ...]
    repeated: tuple[str, ...]


def _read_pen(files: Sequence[str]) -> _Pen:
    where = f"{PEN_LIBRARY_NAME} [{DEFAULT_PEN}]"
    matches = [p for p in files if _named(p, PEN_LIBRARY_NAME)]
    problem = ""
    path: str | None = None
    entries: list[_Entry] = []
    other: tuple[str, ...] = ()
    if not matches:
        problem = f"No file named {PEN_LIBRARY_NAME} was found in the folder."
    elif len(matches) > 1:
        problem = (
            f"{len(matches)} files are named {PEN_LIBRARY_NAME} ({', '.join(matches)}); "
            f"none was used."
        )
    else:
        path = matches[0]
        try:
            data = _read_text_file(path)
        except ConfigError as exc:
            data, problem = None, str(exc)
        if data is None and not problem:
            problem = f"The file {path} is more than {MAX_TEXT_BYTES} bytes, so it was not read."
        if data is not None:
            parsed = _parse(data)
            wanted = DEFAULT_PEN.casefold()
            entries = [e for e in parsed.entries if e.section.casefold() == wanted]
            other = tuple(dict.fromkeys(s for s in parsed.sections if s.casefold() != wanted))
            if not any(s.casefold() == wanted for s in parsed.sections):
                names = ", ".join(other) or "none"
                problem = (
                    f"{PEN_LIBRARY_NAME} has no pen named [{DEFAULT_PEN}]; its pens are: {names}."
                )
    groups = _groups(entries)
    known = {spec.key.casefold() for spec in PEN_KEYS}
    return _Pen(
        path=path,
        problem=problem,
        readings=tuple(_read(groups, spec, where) for spec in PEN_KEYS),
        unknown=tuple((e.key, e.raw) for e in entries if e.key.casefold() not in known),
        other_pens=other,
        repeated=_repeats(groups, known, where),
    )


# ----------------------------------------------------------------------- the checks


def _machine_warnings(parsed: _Parsed, r: dict[str, Reading]) -> list[str]:
    warnings = []
    if parsed.first_line != EXPECTED_HEADER:
        warnings.append(
            f"The file does not start with {EXPECTED_HEADER}, as both known samples do; it may "
            f"not be an EZCAD2 {MARKCFG_NAME}."
        )

    def expect(role: str, expected: float, why: str) -> None:
        reading = r[role]
        if reading.raw is not None and reading.value != expected:
            warnings.append(f"{_shown(reading)}, where {expected:g} was expected: {why}.")

    expect("cfg_size", EXPECTED_CFGSIZE, "the file may be from another version of EZCAD2")
    expect("laser_type", EXPECTED_LASERTYPE, "3 is a fibre laser")
    expect("pulse_width", 0, "pulse-width control is for MOPA sources, and the B4 20W is not one")
    for role in ("field_offset_x", "field_offset_y", "field_angle"):
        expect(role, 0, "it belongs in the jig calibration and is not applied by the station")
    enable = r["enable_cor"]
    if _whole(enable) != 1:
        warnings.append(
            f"{_shown(enable)}: EZCAD2 is not set to use a correction file, so none is proposed."
        )
    elif r["cor_file"].value == "":
        warnings.append("ENABLECORFILE is 1 but CORFILE is empty.")

    defaults = ControllerSettings()
    low, high = _number_of(r["min_freq"]), _number_of(r["max_freq"])
    if low is not None and low / 1000 > defaults.min_frequency_khz:
        warnings.append(
            f"{_shown(r['min_freq'])} Hz is above the station's lowest frequency of "
            f"{defaults.min_frequency_khz:g} kHz; a person must raise the station's limit."
        )
    if high is not None and high / 1000 < defaults.max_frequency_khz:
        warnings.append(
            f"{_shown(r['max_freq'])} Hz is below the station's highest frequency of "
            f"{defaults.max_frequency_khz:g} kHz; a person must lower the station's limit."
        )
    if _whole(r["red_low"]) not in (0, None):
        warnings.append(
            f"{_shown(r['red_low'])}: the red light is active low in EZCAD2, and the station "
            f"drives it high, so red_light_bit is left out."
        )
    return warnings


def _propose(
    r: dict[str, Reading],
    pen: dict[str, Reading],
    correction: CorrectionInfo | None,
    cor_problem: str,
    warnings: list[str],
) -> tuple[list[Proposal], list[LeftOut]]:
    """The TOML lines, and every related setting left out with the reason."""
    proposals: list[Proposal] = []
    left_out: list[LeftOut] = []

    def field(name: str, value: bool | int | float | str, comment: str) -> None:
        proposals.append(Proposal(FIELD_SECTION, name, value, comment))

    def controller(name: str, value: bool | int | float | str, comment: str) -> None:
        proposals.append(Proposal(CONTROLLER_SECTION, name, value, comment))

    def skip(section: str, name: str, reason: str) -> None:
        left_out.append(LeftOut(section, name, reason))

    # Field size: FIELDSIZE, checked against the .cor scale (report 05, section 5.2 step 7).
    lowest, highest = FIELD_RANGE_MM
    size = _number_of(r["field_size"])
    if size is not None and not lowest <= size <= highest:
        warnings.append(
            f"{_shown(r['field_size'])} mm is outside {lowest:g} to {highest:g} mm, so it is "
            f"not used."
        )
        size = None
    cor_size = correction.field_mm if correction else None
    if cor_size is not None and not lowest <= cor_size <= highest:
        warnings.append(
            f"The correction file's scale gives a field of {cor_size:.3f} mm, outside "
            f"{lowest:g} to {highest:g} mm, so it is not used."
        )
        cor_size = None
    shown_size = _shown(r["field_size"])
    if size is not None and cor_size is not None:
        if abs(size - cor_size) <= FIELD_AGREEMENT * cor_size:
            field(
                "field_size_mm",
                size,
                f"{shown_size}; the .cor scale gives {cor_size:.3f} mm, which agrees",
            )
        else:
            warnings.append(
                f"FIELDSIZE says {size:g} mm but the correction file's scale gives "
                f"{cor_size:.3f} mm; a person must find out which is right."
            )
            skip(FIELD_SECTION, "field_size_mm", f"{shown_size} and the .cor scale disagree")
    elif size is not None:
        field("field_size_mm", size, f"{shown_size}; no correction file was read to check it")
    elif cor_size is not None and correction is not None and r["field_size"].raw is None:
        # Only when FIELDSIZE is absent. A FIELDSIZE that is there but unreadable is a sign
        # that the file is not what this tool expects, so nothing is taken in its place.
        field(
            "field_size_mm",
            cor_size,
            f".cor header scale {correction.units_per_mm!r} units per mm; {shown_size}",
        )
    else:
        skip(FIELD_SECTION, "field_size_mm", f"{shown_size}, and no usable .cor scale")
    skip(FIELD_SECTION, "scale_x, scale_y", "measured from a real mark, never from these files")

    galvo = _whole(r["galvo_x"])
    if galvo in (0, 1):
        field("swap_xy", galvo == 1, _shown(r["galvo_x"]))
    else:
        skip(FIELD_SECTION, "swap_xy", f"{_shown(r['galvo_x'])} is neither 0 nor 1")
    skip(
        FIELD_SECTION,
        "flip_x, flip_y",
        f"the arrow test (doctor arrow) decides; {_shown(r['negate_0'])}, {_shown(r['negate_1'])}",
    )

    enabled = _whole(r["enable_cor"]) == 1
    if correction is not None and enabled and not _has_surrogates(correction.path):
        name = os.path.basename(correction.path)
        field("cor_file", correction.path, f"{_shown(r['cor_file'])}; found by its file name")
        field(
            "cor_sha256",
            correction.sha256,
            f"SHA-256 of {name}, layout {correction.layout}, {correction.size_bytes} bytes",
        )
    else:
        why = cor_problem or f"{_shown(r['enable_cor'])}"
        if correction is not None and enabled:
            why = "the path is not valid text"
        skip(FIELD_SECTION, "cor_file, cor_sha256", why)
    skip(
        FIELD_SECTION,
        "red_offset_mm, red_scale",
        f"set at the red-dot step from a real mark; {_shown(r['red_offset_x'])}, "
        f"{_shown(r['red_offset_y'])}, {_shown(r['red_scale_x'])}, {_shown(r['red_scale_y'])}",
    )

    # Controller.
    skip(
        CONTROLLER_SECTION,
        "pedal_bit, pedal_pressed_level",
        f"set only by doctor pedal-learn; {_shown(r['start_port'])}, "
        f"{_shown(r['start_low'])}, {_shown(r['start_pulse'])}",
    )
    port, port_low = _whole(r["red_port"]), _whole(r["red_low"])
    if port is not None and 0 <= port <= 15 and port_low == 0:
        controller("red_light_bit", port, f"{_shown(r['red_port'])}, {_shown(r['red_low'])}")
    else:
        why = f"{_shown(r['red_port'])}, {_shown(r['red_low'])}"
        if port == -1:
            why += "; -1 means none in EZCAD2, so the station keeps its default"
        skip(CONTROLLER_SECTION, "red_light_bit", why)
    defaults = ControllerSettings()
    skip(
        CONTROLLER_SECTION,
        "min_frequency_khz, max_frequency_khz",
        f"the station keeps {defaults.min_frequency_khz:g} to {defaults.max_frequency_khz:g} "
        f"kHz until the source's nameplate is read; {_shown(r['min_freq'])}, "
        f"{_shown(r['max_freq'])}",
    )

    open_mo = _number_of(r["open_mo"])
    if open_mo is not None and open_mo >= 0:
        controller("open_mo_delay_ms", open_mo, _shown(r["open_mo"]))
    else:
        skip(CONTROLLER_SECTION, "open_mo_delay_ms", _shown(r["open_mo"]))
    red_speed = _number_of(r["red_speed"])
    if red_speed is not None and red_speed > 0:
        controller("preview_speed_mm_s", red_speed, _shown(r["red_speed"]))
    else:
        skip(CONTROLLER_SECTION, "preview_speed_mm_s", _shown(r["red_speed"]))

    def pen_delay(name: str, role: str, *, may_be_negative: bool) -> None:
        reading = pen[role]
        whole = _whole(reading)
        shown = f"{PEN_LIBRARY_NAME} [{DEFAULT_PEN}] {_shown(reading)}"
        if whole is not None and (may_be_negative or whole >= 0):
            controller(name, whole, shown)
        else:
            skip(CONTROLLER_SECTION, name, f"{shown}; a whole number of us is needed")

    pen_delay("laser_on_delay_us", "start_tc", may_be_negative=True)
    pen_delay("laser_off_delay_us", "laser_off_tc", may_be_negative=False)
    pen_delay("polygon_delay_us", "poly_tc", may_be_negative=False)
    jump = _number_of(pen["jump_speed"])
    shown_jump = f"{PEN_LIBRARY_NAME} [{DEFAULT_PEN}] {_shown(pen['jump_speed'])}"
    if jump is not None and jump > 0:
        controller("jump_speed_mm_s", jump, shown_jump)
    else:
        skip(CONTROLLER_SECTION, "jump_speed_mm_s", shown_jump)
    skip(
        CONTROLLER_SECTION,
        "end_delay_us, jump_delay",
        f"no key for them is known in {PEN_LIBRARY_NAME} (report 05, section 1.3)",
    )
    return proposals, left_out


def _has_surrogates(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


# ------------------------------------------------------------------------ formatting


def _clean(text: str) -> str:
    """Text safe for one line of the report or a TOML comment."""
    out = []
    for ch in text:
        if ch.isprintable():
            out.append(ch)
        elif ord(ch) <= 0xFF:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(f"\\u{ord(ch):04x}")
    return "".join(out)


def _shown(reading: Reading) -> str:
    """``KEY=raw`` as in the file, or what went wrong."""
    if reading.raw is None:
        return f"{reading.key} not found"
    if reading.problem == "repeated with different values":
        return f"{reading.key} repeated with different values"
    return f"{reading.key}={_clean(reading.raw)}"


def _number_text(value: float) -> str:
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return repr(value)


def _toml_value(value: bool | int | float | str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    out = ['"']
    for ch in value:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def format_toml(result: EzcadImport) -> str:
    """The fragment for station.toml. Every value line names the key it came from."""
    lines = [
        f"# Proposed by laserstation.tools.ezcad_import from {_clean(result.markcfg_path)}",
        f"# (sha256 {result.markcfg_sha256}). Every value: {CONFIRM} before commissioned = true.",
    ]
    for section in (FIELD_SECTION, CONTROLLER_SECTION):
        lines.extend(("", f"[{section}]"))
        for p in result.proposals:
            if p.section == section:
                lines.append(f"{p.name} = {_toml_value(p.value)}  # {_clean(p.comment)}")
        for item in result.left_out:
            if item.section == section:
                lines.append(f"# {item.name}: not set here; {_clean(item.reason)}")
    return "\n".join(lines) + "\n"


def _reading_line(reading: Reading) -> str:
    if reading.raw is None:
        return f"  {reading.label}: not found  [{reading.key}]"
    raw = f'[{reading.key} = "{_clean(reading.raw)}"]'
    if reading.problem:
        return f"  {reading.label}: not used, {reading.problem}  {raw}  {CONFIRM}"
    if isinstance(reading.value, float):
        shown = f"{_number_text(reading.value)} {reading.unit}".rstrip()
    else:
        shown = _clean(str(reading.value))
    return f"  {reading.label}: {shown}  {raw}  {CONFIRM}"


def format_report(result: EzcadImport) -> str:
    """The plain-text report, ending with the TOML fragment."""
    out = [
        f"EZCAD2 files in {_clean(result.folder)}",
        "Nothing on disk was changed. Nothing here has been checked on the machine: every value",
        f'is "{CONFIRM}" until commissioning has done so.',
        "",
        f"{MARKCFG_NAME}: {_clean(result.markcfg_path)}",
        f"  SHA-256 {result.markcfg_sha256}",
        f"  Sections: {', '.join(_clean(s) for s in result.sections) or 'none'}",
        "",
        f"Machine configuration ({MARKCFG_NAME})",
        *(_reading_line(r) for r in result.readings),
        "",
        "Correction file",
    ]
    if result.cor_name:
        out.append(f"  Looked for: {_clean(result.cor_name)}  [from CORFILE]")
    cor = result.correction
    if cor is not None:
        out += [
            f"  File: {_clean(cor.path)}",
            f"  Layout: {cor.layout}  [.cor label, {cor.size_bytes} bytes]  {CONFIRM}",
            f"  Scale: {cor.units_per_mm!r} galvo units per mm, a field of {cor.field_mm:.3f} mm"
            f'  [.cor header = "{cor.units_per_mm!r}"]  {CONFIRM}',
            f"  SHA-256: {cor.sha256}",
        ]
    else:
        out.append(f"  Not used: {result.correction_problem}")
    if result.other_cor_files:
        others = ", ".join(_clean(p) for p in result.other_cor_files)
        out.append(f"  Other .cor files in the folder, not used: {others}")

    out += ["", f"Default pen ({PEN_LIBRARY_NAME} [{DEFAULT_PEN}])"]
    if result.pen_path is not None:
        out.append(f"  File: {_clean(result.pen_path)}")
    if result.pen_problem:
        out.append(f"  Not used: {_clean(result.pen_problem)}")
    out += [_reading_line(r) for r in result.pen_readings]
    out.append("  Speed, power and frequency are never written into a material profile.")
    if result.other_pens:
        out.append(f"  Other pens, not used: {', '.join(_clean(p) for p in result.other_pens)}")
    if result.pen_unknown_keys:
        out.append(f"  Keys in [{DEFAULT_PEN}] this tool does not understand:")
        out += [f'    {key} = "{_clean(raw)}"' for key, raw in result.pen_unknown_keys]

    out += ["", "Warnings", *_bullets(result.warnings)]
    out += ["", "Repeated keys", *_bullets(result.repeated_keys)]
    out += ["", "Lines not understood", *_bullets(result.odd_lines)]
    out += [
        "",
        f"Keys in {MARKCFG_NAME} this tool does not understand ({len(result.unknown_keys)})",
        *(f'  {key} = "{_clean(raw)}"' for key, raw in result.unknown_keys),
        "",
        "Proposed TOML fragment. Paste it into station.toml only after reading it.",
        "",
        result.toml,
    ]
    return "\n".join(out)


def _bullets(items: Sequence[str]) -> list[str]:
    return [f"  - {_clean(item)}" for item in items] or ["  (none)"]


if __name__ == "__main__":
    raise SystemExit(main())
