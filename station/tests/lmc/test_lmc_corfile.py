"""Tests for laserstation.lmc.corfile: the reader of EZCAD2 lens-correction (.cor) files.

Every file here is built by hand, byte for byte, at the exact size its layout implies (the
repo keeps no real .cor file). The two layouts are the ones galvoplotter 0.2.0 and MeerK40t
read (research report 05, section 3.1):

* float: ``LMC1COR_1.0`` in UTF-16LE, the scale at 0x170, the table at 0x210, 68,128 bytes;
* integer: the scale at 0x1C, the table at 0x24, then 4 bytes outside the table, 33,840
  bytes. That is the B4's own ``jcz110.cor`` (A12, 2026-11-18), checked against the lines
  EZCAD2 sent from it.

Where galvoplotter is installed it is used as an oracle for the files it reads correctly.
Everything it reads wrongly without complaint (report 05, section 3.4) must be refused here.
"""

from __future__ import annotations

import dataclasses
import hashlib
import math
import struct
from pathlib import Path

import pytest

from laserstation.errors import ConfigError, StationError
from laserstation.lmc import corfile
from laserstation.lmc.corfile import CorTable, read_cor

ENTRIES = 4225  # 65 x 65
FLOAT_BYTES = 68_128
INT_BYTES = 33_840
# The B4's own file ends with these 4 bytes after its table (A12, 2026-11-18).
B4_TRAILER = struct.pack("<i", 7)

FLOAT_LABEL = "LMC1COR_1.0".encode("utf-16-le")
INT_LABEL = b"JCZ_COR_2_1"

SCALE_125 = 524.288  # 65536 / 125 mm
SCALE_167 = 65536 / 167.5


def pattern(index: int) -> tuple[int, int]:
    """A different, signed pair for every entry, so order and sign mistakes show."""
    return (index % 2001) - 1000, 1500 - (index * 7 % 3001)


PATTERN = [pattern(index) for index in range(ENTRIES)]


def wire(value: int) -> int:
    """The controller's sign-magnitude word, written out the long way."""
    if value < 0:
        return 0x8000 + (-value)
    return value


def float_file(pairs=PATTERN, scale=SCALE_125) -> bytes:
    header_floats = [float(n) for n in range(63)]  # 0x18 .. 0x20F
    header_floats[43] = scale  # lands at 0x18 + 43 * 8 = 0x170
    data = FLOAT_LABEL + b"\xab\xcd" + struct.pack("<63d", *header_floats)
    assert len(data) == 0x210
    data += b"".join(struct.pack("<dd", dx, dy) for dx, dy in pairs)
    return data


def int_file(pairs=PATTERN, scale=SCALE_167, label=INT_LABEL, trailer=B4_TRAILER) -> bytes:
    header = label.ljust(0x1C, b"\x20")  # the label, then filler up to the scale
    data = header + struct.pack("<d", scale)
    assert len(data) == 0x24
    data += b"".join(struct.pack("<ii", dx, dy) for dx, dy in pairs)
    return data + trailer


def with_entry(index: int, pair) -> list:
    pairs = list(PATTERN)
    pairs[index] = pair
    return pairs


@pytest.fixture
def write(tmp_path):
    def make(data: bytes, name: str = "lens.cor") -> Path:
        path = tmp_path / name
        path.write_bytes(data)
        return path

    return make


# ------------------------------------------------------------------ the two layouts


def test_the_synthetic_files_have_the_exact_sizes_the_layouts_imply():
    assert len(float_file()) == FLOAT_BYTES == 0x210 + ENTRIES * 16
    assert len(int_file()) == INT_BYTES == 0x24 + ENTRIES * 8 + 4
    assert len(FLOAT_LABEL) == 22


def test_the_module_states_the_same_sizes_and_offsets():
    assert corfile.ENTRIES == 4225
    assert corfile.FLOAT_FILE_BYTES == 68_128
    assert corfile.INT_FILE_BYTES == 33_840


def test_reads_the_float_layout(write):
    data = float_file()
    table = read_cor(write(data))
    assert isinstance(table, CorTable)
    assert table.layout == "float"
    assert table.units_per_mm == SCALE_125
    assert table.sha256 == hashlib.sha256(data).hexdigest()
    assert isinstance(table.entries, tuple)
    assert len(table.entries) == 4225
    assert list(table.entries) == [(wire(dx), wire(dy)) for dx, dy in PATTERN]


def test_reads_the_integer_layout(write):
    data = int_file()
    table = read_cor(write(data))
    assert table.layout == "int"
    assert table.units_per_mm == SCALE_167
    assert table.sha256 == hashlib.sha256(data).hexdigest()
    assert len(table.entries) == 4225
    assert list(table.entries) == [(wire(dx), wire(dy)) for dx, dy in PATTERN]


@pytest.mark.parametrize("trailer", [bytes(4), b"\xff\x00\xfe\x01", struct.pack("<i", -1)])
def test_the_integer_layouts_last_four_bytes_change_the_hash_never_the_table(write, trailer):
    # The B4's file holds the int32 7 there (A12); its meaning is unknown, so it is not read.
    b4 = read_cor(write(int_file()))
    other = read_cor(write(int_file(trailer=trailer)))
    assert other.entries == b4.entries
    assert other.units_per_mm == b4.units_per_mm
    assert other.sha256 != b4.sha256


def test_entries_keep_file_order_and_are_plain_pairs_of_words(write):
    table = read_cor(write(int_file()))
    assert table.entries[0] == (0x8000 + 1000, 1500)  # pattern(0) = (-1000, 1500)
    assert table.entries[1] == (0x8000 + 999, 1493)  # pattern(1) = (-999, 1493)
    assert table.entries[4224] == (0x8000 + 778, 0x8000 + 1059)  # pattern(4224) = (-778, -1059)
    for dx, dy in table.entries:
        assert type(dx) is int
        assert type(dy) is int
        assert 0 <= dx <= 0xFFFF
        assert 0 <= dy <= 0xFFFF


@pytest.mark.parametrize(
    ("stored", "word"),
    [
        (0, 0x0000),
        (1, 0x0001),
        (-1, 0x8001),
        (102, 0x0066),
        (-102, 0x8066),  # EZCAD2's recorded second line: WriteCorLine(0x0000, 0x8066, 1)
        (1654, 0x0676),
        (-1654, 0x8676),
        (32767, 0x7FFF),
        (-32767, 0xFFFF),
    ],
)
def test_integer_values_become_sign_magnitude_words(write, stored, word):
    table = read_cor(write(int_file(with_entry(7, (stored, -stored)))))
    assert table.entries[7] == (word, wire(-stored))


@pytest.mark.parametrize(
    ("stored", "word"),
    [
        (0.0, 0x0000),
        (-0.0, 0x0000),
        (0.4, 0x0000),
        (-0.4, 0x0000),  # rounds to zero, and zero has no sign
        (0.5, 0x0000),  # Python rounds halves to even, as galvoplotter's reader does
        (1.5, 0x0002),
        (2.5, 0x0002),
        (-1.5, 0x8002),
        (-1.6, 0x8002),
        (982.7, 0x03D7),
        (-982.7, 0x83D7),
        (32767.4, 0x7FFF),
        (-32767.4, 0xFFFF),
    ],
)
def test_float_values_are_rounded_then_become_sign_magnitude_words(write, stored, word):
    table = read_cor(write(float_file(with_entry(4000, (stored, 3.0)))))
    assert table.entries[4000] == (word, 3)


def test_the_bytes_between_label_and_scale_do_not_matter(write):
    plain = read_cor(write(int_file(), "a.cor"))
    odd_filler = bytearray(int_file())
    odd_filler[11:0x1C] = bytes(range(1, 18))
    other = read_cor(write(bytes(odd_filler), "b.cor"))
    assert other.entries == plain.entries
    assert other.units_per_mm == plain.units_per_mm
    assert other.sha256 != plain.sha256  # the hash is of the file as it is


def test_takes_a_path_as_text_or_as_a_path_object(write):
    path = write(int_file())
    assert read_cor(str(path)) == read_cor(path)


def test_reading_leaves_the_file_as_it_was(write):
    data = float_file()
    path = write(data)
    read_cor(path)
    assert path.read_bytes() == data


# ------------------------------------------------------ against galvoplotter's reader


@pytest.mark.parametrize("build", [float_file, int_file])
def test_table_and_scale_equal_what_galvoplotter_reads(write, build):
    controller = pytest.importorskip("galvo.controller")
    path = write(build())
    # The two reading methods use no state, so no controller is set up or connected.
    reader = controller.GalvoController.__new__(controller.GalvoController)
    theirs = reader._read_correction_file(str(path))
    table = read_cor(path)
    assert [list(pair) for pair in table.entries] == theirs
    assert table.units_per_mm == controller.GalvoController.get_scale_from_correction_file(
        str(path)
    )


# ------------------------------------------------------------------------ refusals


def refused(path, match: str) -> ConfigError:
    with pytest.raises(ConfigError, match=match) as caught:
        read_cor(path)
    return caught.value


def test_a_missing_file_is_refused(tmp_path):
    error = refused(tmp_path / "nothing.cor", "could not be read")
    assert "nothing.cor" in str(error)
    assert isinstance(error.__cause__, OSError)


def test_a_folder_is_refused(tmp_path):
    refused(tmp_path, "could not be read")


def test_a_refusal_is_a_station_error_and_not_an_os_error(tmp_path):
    # galvoplotter turned an OSError into "no correction table". Ours must not be one.
    error = refused(tmp_path / "nothing.cor", "could not be read")
    assert isinstance(error, StationError)
    assert not isinstance(error, OSError)


@pytest.mark.parametrize("size", [0, 1, 10, 11, 21, 22, 36, 528])
def test_a_file_too_short_to_be_either_layout_is_refused(write, size):
    for source in (float_file(), int_file()):
        refused(write(source[:size]), rf"\b{size} bytes")


@pytest.mark.parametrize("change", [-16, -8, -1, 1, 8, 16])
def test_a_float_file_of_any_other_size_is_refused(write, change):
    data = float_file()
    data = data[:change] if change < 0 else data + bytes(change)
    error = refused(write(data), "exactly 68128 bytes")
    # Reading stops one byte past the largest layout, so a longer file has no exact size.
    found = f"is {FLOAT_BYTES + change} bytes" if change < 0 else "is more than 68128 bytes"
    assert found in str(error)


# -4 is the 33,836 bytes this reader once required: no such file was ever seen (A12).
@pytest.mark.parametrize("change", [-8, -4, -1, 1, 4, 8])
def test_an_integer_file_of_any_other_size_is_refused(write, change):
    data = int_file()
    data = data[:change] if change < 0 else data + bytes(change)
    error = refused(write(data), "exactly 33840 bytes")
    assert f"is {INT_BYTES + change} bytes" in str(error)


def test_a_huge_file_is_refused_without_being_called_a_layout(write):
    refused(write(int_file() + bytes(1_000_000)), "more than 68128 bytes")
    refused(write(float_file() + bytes(1_000_000)), "more than 68128 bytes")
    refused(write(bytes(1_000_000)), "more than 68128 bytes")


@pytest.mark.parametrize(
    "label",
    [
        bytes(11),
        b" " * 11,
        b"JCZ_COR_2_0",
        b"JCZ_COR_1_1",
        b"jcz_cor_2_1",
        b"XJCZ_COR_2_",
        b"LMC1COR_1.0",  # the float label, but as plain ASCII
        b"\xff\xfe\x00\x01\x02\x03\x04\x05\x06\x07\x08",
    ],
)
def test_an_integer_sized_file_with_an_unknown_label_is_refused(write, label):
    # galvoplotter reads anything that is not the float label as integers from 0x24.
    error = refused(write(int_file(label=label)), "label")
    assert "is 33840 bytes" in str(error)
    assert repr(label)[2:-1] in str(error)  # the message shows the bytes that were found


@pytest.mark.parametrize(
    "label",
    [
        "LMC1COR_1.0".encode("utf-16-be"),
        "LMC1COR_1.1".encode("utf-16-le"),
        "lmc1cor_1.0".encode("utf-16-le"),
        b"\xff\xfe" + "LMC1COR_1.".encode("utf-16-le"),  # with a byte-order mark
        b"LMC1COR_1.0" + bytes(11),
        bytes(22),
    ],
)
def test_a_float_sized_file_with_an_unknown_label_is_refused(write, label):
    assert len(label) == 22
    data = label + float_file()[22:]
    assert len(data) == FLOAT_BYTES
    refused(write(data), "label")


def test_the_float_label_on_an_integer_sized_file_is_refused(write):
    data = FLOAT_LABEL + int_file()[22:]
    assert len(data) == INT_BYTES
    refused(write(data), "68128")


def test_the_integer_label_on_a_float_sized_file_is_refused(write):
    data = INT_LABEL + float_file()[11:]
    assert len(data) == FLOAT_BYTES
    refused(write(data), "33840")


def test_a_float_table_under_the_integer_label_is_refused(write):
    # Report 05, section 3.4: galvoplotter read such a file as junk without an error.
    data = int_file()[:0x24] + float_file()[0x210:]
    refused(write(data), "33840")


@pytest.mark.parametrize("scale", [0.0, -0.0, -524.288, math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("build", [float_file, int_file])
def test_a_scale_that_is_not_a_usable_number_is_refused(write, build, scale):
    refused(write(build(scale=scale)), "scale")


@pytest.mark.parametrize("scale", [1.0, 284.94, 524.288, 595.78, 6553.6, 65536.0])
@pytest.mark.parametrize("build", [float_file, int_file])
def test_the_scale_is_handed_on_as_stored_for_the_caller_to_judge(write, build, scale):
    # A wrong but well-formed scale is known in real float files (report 05, section 3.1).
    # Whether it fits the configured field is the caller's check, not the reader's.
    assert read_cor(write(build(scale=scale))).units_per_mm == scale


@pytest.mark.parametrize("value", [32768, -32768, 65535, 2**31 - 1, -(2**31)])
@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("index", [0, 2112, 4224])
def test_an_integer_offset_the_controller_cannot_take_is_refused(write, value, axis, index):
    pair = (value, 0) if axis == 0 else (0, value)
    error = refused(write(int_file(with_entry(index, pair))), rf"entry {index}\b")
    assert str(value) in str(error)


@pytest.mark.parametrize(
    "value", [32767.5, 32768.0, -32767.6, 1e300, -1e300, math.nan, math.inf, -math.inf]
)
@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("index", [0, 4224])
def test_a_float_offset_the_controller_cannot_take_is_refused(write, value, axis, index):
    pair = (value, 0.0) if axis == 0 else (0.0, value)
    refused(write(float_file(with_entry(index, pair))), rf"entry {index}\b")


def test_nothing_is_returned_for_a_refused_file(write, tmp_path):
    """There is no "no correction" fallback: every refusal is an exception."""
    bad_files = [
        tmp_path / "missing.cor",
        write(b"", "empty.cor"),
        write(int_file()[:-1], "short.cor"),
        write(float_file() + b"\x00", "long.cor"),
        write(int_file(label=b"SOMETHING_"), "label.cor"),
        write(int_file(scale=0.0), "scale.cor"),
        write(int_file(with_entry(5, (40000, 0))), "entry.cor"),
    ]
    for path in bad_files:
        with pytest.raises(ConfigError):
            read_cor(path)


def test_every_message_is_one_sentence_that_names_the_file(write):
    path = write(int_file()[:-1], "jcz11.cor")
    message = str(refused(path, "jcz11.cor"))
    assert message.endswith(".")
    assert "\n" not in message


# ------------------------------------------------------------------------ CorTable


def good_entries() -> tuple[tuple[int, int], ...]:
    return ((0, 0),) * 4225


def test_a_cor_table_cannot_be_changed():
    table = CorTable(entries=good_entries(), units_per_mm=524.288, layout="int", sha256="0" * 64)
    with pytest.raises(dataclasses.FrozenInstanceError):
        table.units_per_mm = 1.0  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        table.entries = ()  # type: ignore[misc]


@pytest.mark.parametrize(
    "entries",
    [
        (),
        ((0, 0),) * 4224,
        ((0, 0),) * 4226,
        ((0, 0),) * 4224 + ((0x10000, 0),),
        ((0, 0),) * 4224 + ((0, -1),),
        ((0, 0),) * 4224 + ((0, 1.0),),
        ((0, 0),) * 4224 + ((True, 0),),
        ((0, 0),) * 4224 + ((0, 0, 0),),
        ((0, 0),) * 4224 + ((0,),),
        [(0, 0)] * 4225,  # a list could be changed after the table was checked
        ((0, 0),) * 4224 + ([0, 0],),
    ],
)
def test_a_cor_table_is_always_4225_pairs_of_words(entries):
    with pytest.raises(ConfigError, match=r"4225|word"):
        CorTable(entries=entries, units_per_mm=524.288, layout="int", sha256="0" * 64)


def test_a_cor_table_accepts_the_largest_words():
    entries = ((0xFFFF, 0x7FFF),) * 4225
    assert CorTable(entries=entries, units_per_mm=1.0, layout="float", sha256="").entries == entries
