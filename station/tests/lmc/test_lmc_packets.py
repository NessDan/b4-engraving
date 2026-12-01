"""Tests for laserstation.lmc.packets: the 12-byte command, the 8-byte reply and the
3,072-byte list packet.

The byte strings below are written out by hand. Several are what EZCAD2 itself sent or
received in Balor's recording of its USB traffic (the same ones research reports 01 and 03
quote), so a passing test means our bytes equal bytes a real controller has accepted.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from laserstation.errors import ControllerProtocolError
from laserstation.lmc import packets

PAD = bytes.fromhex("0280") + bytes(10)  # listEndOfList and five zero words

words = st.integers(min_value=0, max_value=0xFFFF)
list_opcodes = st.integers(min_value=0x8000, max_value=0xFFFF)
list_commands = st.tuples(list_opcodes, words, words, words, words, words)


# ----------------------------------------------------------------------------- sizes


def test_sizes_are_the_wire_format():
    # Behaviour that depends on them is tested below; these four are the contract's names.
    assert (packets.COMMAND_BYTES, packets.REPLY_BYTES) == (12, 8)
    assert (packets.LIST_COMMANDS, packets.LIST_BYTES) == (256, 3072)


def test_status_bits_read_the_recorded_status_words():
    busy, ready = packets.STATUS_BUSY, packets.STATUS_READY
    # idle, absorbing a packet, running and not ready, running and ready
    assert [bool(word & busy) for word in (0x0220, 0x0200, 0x0204, 0x0224)] == [
        False,
        False,
        True,
        True,
    ]
    assert [bool(word & ready) for word in (0x0220, 0x0200, 0x0204, 0x0224)] == [
        True,
        False,
        False,
        True,
    ]


# -------------------------------------------------------------------- encode_command


@pytest.mark.parametrize(
    ("args", "expected_hex"),
    [
        # EZCAD2 at connect: SetFpkParam2(0xFFB, 1, 409, 100)
        ((0x002E, 0x0FFB, 1, 409, 100), "2e00 fb0f 0100 9901 6400 0000"),
        # EZCAD2 starting a preview: WritePort with the red-pointer bit
        ((0x0021, 0x0100), "2100 0001 0000 0000 0000 0000"),
        # EZCAD2 at connect: SetStandby(2000, 20)
        ((0x001D, 2000, 20), "1d00 d007 1400 0000 0000 0000"),
        # opcode alone
        ((0x0025,), "2500 0000 0000 0000 0000 0000"),
        # EZCAD2's mark list: listLaserOnDelay 100 with the sign word
        ((0x8007, 100, 0x8000), "0780 6400 0080 0000 0000 0000"),
        # EZCAD2's mark list: listJumpTo with the distance in the fourth word
        ((0x8001, 0x8EAD, 0x87C3, 0, 0x1099), "0180 ad8e c387 0000 9910 0000"),
        # all five parameters, largest values
        ((0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF), "ffff ffff ffff ffff ffff ffff"),
    ],
)
def test_encode_command_bytes(args, expected_hex):
    assert packets.encode_command(*args) == bytes.fromhex(expected_hex)


@pytest.mark.parametrize(
    "args",
    [
        (0x10000,),
        (-1,),
        (0x0021, 0x10000),
        (0x0021, -1),
        (0x8001, 0, 0, 0, 0, 0x10000),
        (0x8001, 0, 0, 0, 0, 0, 0),  # six parameters
        (0x0021, 1.0),
        (33.0,),
        (0x0021, "1"),
        (0x0021, None),
        (0x0015, True),
    ],
)
def test_encode_command_refuses_anything_that_is_not_six_words(args):
    with pytest.raises(ValueError, match=r"word|parameter"):
        packets.encode_command(*args)


# -------------------------------------------------------------------- decode_command


def test_decode_command_bytes():
    data = bytes.fromhex("2e00 fb0f 0100 9901 6400 0000")
    assert packets.decode_command(data) == (0x002E, (0x0FFB, 1, 409, 100, 0))


@pytest.mark.parametrize("length", [0, 1, 11, 13, 24, 3072])
def test_decode_command_refuses_a_wrong_length(length):
    with pytest.raises(ValueError, match="12"):
        packets.decode_command(bytes(length))


@given(opcode=words, params=st.lists(words, max_size=5))
def test_command_round_trip(opcode, params):
    data = packets.encode_command(opcode, *params)
    assert len(data) == 12
    padded = tuple(params) + (0,) * (5 - len(params))
    assert packets.decode_command(data) == (opcode, padded)


# ---------------------------------------------------------------------- decode_reply


@pytest.mark.parametrize(
    ("reply_hex", "expected"),
    [
        # GetVersion on the recorded board
        ("0000 024c 0900 2002", (0x0000, 0x4C02, 0x0009, 0x0220)),
        # ReadPort at rest on the recorded board
        ("0000 faff 0000 2002", (0x0000, 0xFFFA, 0x0000, 0x0220)),
        # the reply to ExecuteList: busy, not ready
        ("0000 0000 0000 0402", (0x0000, 0x0000, 0x0000, 0x0204)),
        ("ffff ffff ffff ffff", (0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF)),
    ],
)
def test_decode_reply_words(reply_hex, expected):
    assert packets.decode_reply(bytes.fromhex(reply_hex)) == expected


@pytest.mark.parametrize("length", [0, 1, 4, 7, 9, 12, 16])
def test_decode_reply_refuses_a_wrong_length(length):
    with pytest.raises(ControllerProtocolError, match=str(length)):
        packets.decode_reply(bytes(length))


# --------------------------------------------------------------------- build_packets


def test_build_packets_pads_a_short_list():
    commands = [(0x8051,), (0x8006, 1017), (0x8001, 0x8000, 0x8000, 0, 0x0123)]
    built = packets.build_packets(commands)
    assert isinstance(built, tuple)
    assert len(built) == 1
    packet = built[0]
    assert isinstance(packet, bytes)
    assert len(packet) == 3072
    assert packet[:36] == bytes.fromhex(
        "5180 0000 0000 0000 0000 00000680 f903 0000 0000 0000 00000180 0080 0080 0000 2301 0000"
    )
    assert packet[36:] == PAD * 253


def test_build_packets_with_no_commands_is_one_packet_of_padding():
    assert packets.build_packets([]) == (PAD * 256,)


def test_an_empty_packet_equals_galvoplotters():
    controller = pytest.importorskip("galvo.controller")
    assert packets.build_packets(()) == (bytes(controller.empty),)


@pytest.mark.parametrize(
    ("count", "packet_count", "padding_in_last"),
    [
        (1, 1, 255),
        (255, 1, 1),
        (256, 2, 256),  # a full packet has no end marker, so a packet of padding follows
        (257, 2, 255),
        (512, 3, 256),
        (600, 3, 168),
    ],
)
def test_build_packets_splits_into_256s_and_always_ends_the_list(
    count, packet_count, padding_in_last
):
    commands = [(0x8001, index, 0xFFFF - index, 0, 7) for index in range(count)]
    built = packets.build_packets(commands)
    assert len(built) == packet_count
    assert all(len(packet) == 3072 for packet in built)
    joined = b"".join(built)
    for index in (0, count - 1):
        record = joined[index * 12 : index * 12 + 12]
        assert record == bytes.fromhex("0180") + index.to_bytes(2, "little") + (
            0xFFFF - index
        ).to_bytes(2, "little") + bytes.fromhex("0000 0700 0000")
    assert joined[count * 12 :] == PAD * padding_in_last
    assert built[-1].endswith(PAD)


@pytest.mark.parametrize(
    "command",
    [
        (0x0021, 0x0100),  # a single command has no place in a list
        (0x7FFF,),
        (),
        (0x8001, 0, 0, 0, 0, 0, 0),
        (0x8001, 0x10000),
        (0x8001, -1),
        (0x8001, 1.5),
    ],
)
def test_build_packets_refuses_a_command_that_cannot_go_in_a_list(command):
    with pytest.raises(ValueError, match=r"word|parameter|list|opcode"):
        packets.build_packets([(0x8051,), command])


# ----------------------------------------------------------------------- iter_packet


def test_iter_packet_decodes_all_256_commands():
    packet = packets.build_packets([(0x8051,), (0x8012, 2048), (0x8005, 1, 2, 3, 4, 5)])[0]
    decoded = list(packets.iter_packet(packet))
    assert len(decoded) == 256
    assert decoded[:3] == [
        (0x8051, (0, 0, 0, 0, 0)),
        (0x8012, (2048, 0, 0, 0, 0)),
        (0x8005, (1, 2, 3, 4, 5)),
    ]
    assert decoded[3:] == [(0x8002, (0, 0, 0, 0, 0))] * 253


@pytest.mark.parametrize("length", [0, 12, 3060, 3071, 3073, 6144])
def test_iter_packet_refuses_a_wrong_length(length):
    with pytest.raises(ValueError, match="3072"):
        list(packets.iter_packet(bytes(length)))


def test_iter_packet_refuses_at_the_call_not_at_the_first_item():
    with pytest.raises(ValueError, match="3072"):
        packets.iter_packet(bytes(12))  # never iterated


@given(commands=st.lists(list_commands, max_size=600))
def test_list_round_trip(commands):
    built = packets.build_packets(commands)
    assert len(built) == len(commands) // 256 + 1
    decoded = [record for packet in built for record in packets.iter_packet(packet)]
    assert decoded[: len(commands)] == [(command[0], command[1:]) for command in commands]
    tail = decoded[len(commands) :]
    assert 1 <= len(tail) <= 256
    assert all(record == (0x8002, (0, 0, 0, 0, 0)) for record in tail)


# ---------------------------------------------------------------------- signed_delay


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (100, (100, 0x0000)),
        (-100, (100, 0x8000)),  # EZCAD2's recorded listLaserOnDelay words: 0064 8000
        (0, (0, 0x0000)),
        (1, (1, 0x0000)),
        (-1, (1, 0x8000)),
        (65535, (65535, 0x0000)),
        (-65535, (65535, 0x8000)),
    ],
)
def test_signed_delay(value, expected):
    assert packets.signed_delay(value) == expected


@pytest.mark.parametrize("value", [65536, -65536, 10**9, 1.0, -100.0, "100", None, True])
def test_signed_delay_refuses_what_does_not_fit_a_word(value):
    with pytest.raises(ValueError, match="delay"):
        packets.signed_delay(value)
