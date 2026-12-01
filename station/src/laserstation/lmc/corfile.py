"""Reader for EZCAD2 lens-correction (.cor) files.

A .cor file holds a 65 x 65 table of offsets that the controller adds to galvo positions to
undo the lens's distortion, and one scale in its header. The station uploads the table at
every connect, so a wrong table moves every mark. This reader is therefore strict
(contract, docs/superpowers/specs/contracts/lmc.md, "corfile.py"): it accepts exactly two
layouts, each at exactly one file size, and refuses everything else with ``ConfigError``.
It never falls back to "no correction".

The two layouts are the ones galvoplotter 0.2.0 (``galvo/controller.py``, MIT) and MeerK40t
(``balormk/controller.py``, MIT) read; the offsets below were taken from their code. All
numbers are little-endian.

* ``float``: the label ``LMC1COR_1.0`` in UTF-16LE (22 bytes) at offset 0; the scale, a
  float64, at 0x170; the table at 0x210, each entry two float64. 68,128 bytes.
* ``int``: the label ``JCZ_COR_2_1`` in ASCII (11 bytes) at offset 0; the scale, a float64,
  at 0x1C; the table at 0x24, each entry two int32; then 4 bytes that are not part of the
  table. 33,840 bytes.

Each entry is dx then dy, 4,225 of them (65 x 65), row after row.

The ``int`` layout is the B4's own ``jcz110.cor`` (commissioning step A12, 2026-11-18): its
label and its scale (524.28) are where this reader looks, and the 4,225 lines EZCAD2 sent
from it in the recording of 2026-11-17 equal what this reader makes of it. Its last 4 bytes
hold the int32 7; what they mean is unknown, and they are not checked (the configured
SHA-256 pins the whole file). galvoplotter and MeerK40t read the table from 0x24 whatever the
size, which is where the 33,836 bytes this reader once required came from; no file of that
size was ever seen.
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
from dataclasses import dataclass
from typing import Literal

from laserstation.errors import ConfigError

ENTRIES = 4225
"""65 x 65 grid nodes, row after row."""

MAX_OFFSET = 0x7FFF
"""The largest offset, either way, that fits the controller's sign-magnitude word."""

FLOAT_LABEL = "LMC1COR_1.0".encode("utf-16-le")
INT_LABEL = b"JCZ_COR_2_1"

FLOAT_FILE_BYTES = 68_128
"""0x210 bytes of header, then 4,225 pairs of float64."""
INT_FILE_BYTES = 33_840
"""0x24 bytes of header, 4,225 pairs of int32, then 4 bytes outside the table."""

_NEGATIVE = 0x8000
_MAX_WORD = 0xFFFF
_SCALE = struct.Struct("<d")


@dataclass(frozen=True)
class _Layout:
    name: Literal["float", "int"]
    label: bytes
    scale_offset: int
    table_offset: int
    pair: struct.Struct
    """One table entry: dx, then dy."""
    file_bytes: int


_LAYOUTS = (
    _Layout("float", FLOAT_LABEL, 0x170, 0x210, struct.Struct("<dd"), FLOAT_FILE_BYTES),
    _Layout("int", INT_LABEL, 0x1C, 0x24, struct.Struct("<ii"), INT_FILE_BYTES),
)


@dataclass(frozen=True)
class CorTable:
    """A correction table as the controller takes it. Made by :func:`read_cor`."""

    entries: tuple[tuple[int, int], ...]
    """4,225 pairs (dx, dy) in file order, already in wire form: the magnitude, plus 0x8000
    if the offset is negative. One ``WriteCorLine`` each."""
    units_per_mm: float
    """The scale stored in the file's header: galvo units per mm, so the field is
    65536 / units_per_mm wide. Only checked to be a positive, finite number."""
    layout: Literal["float", "int"]
    sha256: str
    """SHA-256 of the whole file, as lower-case hex."""

    def __post_init__(self) -> None:
        if not isinstance(self.entries, tuple) or len(self.entries) != ENTRIES:
            raise ConfigError(f"A correction table is a tuple of exactly {ENTRIES} entries.")
        for entry in self.entries:
            if not (isinstance(entry, tuple) and len(entry) == 2 and all(map(_is_word, entry))):
                raise ConfigError(
                    f"Every entry of a correction table is a pair of words from 0 to 65535, "
                    f"not {entry!r}."
                )


def read_cor(path: str | os.PathLike[str]) -> CorTable:
    """Read a .cor file, or raise ``ConfigError`` saying what was found instead.

    Refused: a file that cannot be read; a label that is not one of the two known ones; a
    size that is not exactly the size of the layout the label names; a scale that is not a
    positive, finite number; an offset that is not finite or, after rounding, is outside
    -32767 to 32767.
    """
    name = os.fspath(path)
    data = _read(name)
    if len(data) > FLOAT_FILE_BYTES:
        size = f"more than {FLOAT_FILE_BYTES} bytes"
    else:
        size = f"{len(data)} bytes"

    layout = _layout_of(data)
    if layout is None:
        raise ConfigError(
            f"The correction file {name} is {size} and starts with {data[:22]!r}, which is "
            f"not the label of a known layout (LMC1COR_1.0 in UTF-16, or JCZ_COR_2_1)."
        )
    if len(data) != layout.file_bytes:
        raise ConfigError(
            f"The correction file {name} is {size}, but its label is that of the "
            f"{layout.name} layout, which is exactly {layout.file_bytes} bytes."
        )

    (scale,) = _SCALE.unpack_from(data, layout.scale_offset)
    if not math.isfinite(scale) or scale <= 0:
        raise ConfigError(
            f"The correction file {name} has a scale of {scale!r} units per mm in its "
            f"header, which is not a usable number."
        )

    table = data[layout.table_offset : layout.table_offset + ENTRIES * layout.pair.size]
    entries = tuple(
        (_wire_word(name, index, dx), _wire_word(name, index, dy))
        for index, (dx, dy) in enumerate(layout.pair.iter_unpack(table))
    )
    return CorTable(
        entries=entries,
        units_per_mm=scale,
        layout=layout.name,
        sha256=hashlib.sha256(data).hexdigest(),
    )


def _read(name: str) -> bytes:
    """The file's bytes, but never more than one byte past the largest known layout."""
    try:
        with open(name, "rb") as handle:
            return handle.read(FLOAT_FILE_BYTES + 1)
    except OSError as exc:
        raise ConfigError(f"The correction file {name} could not be read.") from exc


def _layout_of(data: bytes) -> _Layout | None:
    for layout in _LAYOUTS:
        if data.startswith(layout.label):
            return layout
    return None


def _wire_word(name: str, index: int, value: float) -> int:
    """One stored offset as the controller's word: the magnitude, plus 0x8000 if negative.

    A float is rounded to the nearest whole number first, halves to the even one, as
    galvoplotter and MeerK40t do. Nothing is clamped or masked.
    """
    whole = round(value) if math.isfinite(value) else None
    if whole is None or abs(whole) > MAX_OFFSET:
        raise ConfigError(
            f"The correction file {name} holds the offset {value!r} at entry {index}, and "
            f"the controller takes only whole offsets from -{MAX_OFFSET} to {MAX_OFFSET}."
        )
    if whole < 0:
        return _NEGATIVE + -whole
    return whole


def _is_word(value: object) -> bool:
    """True for a plain integer (not a bool, not a float) from 0 to 0xFFFF."""
    return type(value) is int and 0 <= value <= _MAX_WORD
