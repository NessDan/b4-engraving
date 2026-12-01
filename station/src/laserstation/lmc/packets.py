"""The controller's wire format: 12-byte commands, 8-byte replies, 3,072-byte list packets.

Pure functions over bytes; nothing here talks to a device. The format is in the contract
(docs/superpowers/specs/contracts/lmc.md, "Wire format"):

* A single command is six little-endian unsigned 16-bit words: the opcode, then five
  parameters.
* Its reply is four such words. Word 3 is the status word.
* A list packet is exactly 256 commands with list opcodes, the tail padded with
  ``listEndOfList``, which is also the marker that ends the list.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator, Sequence

from laserstation.errors import ControllerProtocolError
from laserstation.lmc.opcodes import FIRST_LIST_OPCODE, listEndOfList, opcode_name

COMMAND_BYTES = 12
REPLY_BYTES = 8
LIST_COMMANDS = 256
LIST_BYTES = 3072

STATUS_BUSY = 0x0004
"""Status word bit: a list is running."""
STATUS_READY = 0x0020
"""Status word bit: another list packet may be written."""

Params = tuple[int, int, int, int, int]
"""The five parameter words of one command."""

_MAX_WORD = 0xFFFF
_MAX_PARAMS = 5
_NEGATIVE = 0x8000
_COMMAND = struct.Struct("<6H")
_REPLY = struct.Struct("<4H")
_PADDING = _COMMAND.pack(listEndOfList, 0, 0, 0, 0, 0)


def _is_word(value: object) -> bool:
    """True for a real integer (not a bool, not a float) from 0 to 0xFFFF."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_WORD


def encode_command(opcode: int, *params: int) -> bytes:
    """The 12 bytes of one command. Missing parameters are 0.

    Raises ``ValueError`` for more than five parameters, and for any word that is not a
    whole number from 0 to 0xFFFF. Nothing is rounded, masked or clamped.
    """
    if len(params) > _MAX_PARAMS:
        raise ValueError(f"A command takes at most five parameters, not {len(params)}.")
    words = (opcode, *params, *([0] * (_MAX_PARAMS - len(params))))
    for word in words:
        if not _is_word(word):
            raise ValueError(
                f"Every word of a command must be a whole number from 0 to 65535, not {word!r}."
            )
    return _COMMAND.pack(*words)


def decode_command(data: bytes) -> tuple[int, Params]:
    """The opcode and five parameters of a 12-byte command. Any other length: ``ValueError``."""
    if len(data) != COMMAND_BYTES:
        raise ValueError(f"A command is 12 bytes, not {len(data)}.")
    opcode, p1, p2, p3, p4, p5 = _COMMAND.unpack(data)
    return opcode, (p1, p2, p3, p4, p5)


def decode_reply(data: bytes) -> tuple[int, int, int, int]:
    """The four words of a reply. Anything but exactly 8 bytes: ``ControllerProtocolError``."""
    if len(data) != REPLY_BYTES:
        raise ControllerProtocolError(
            f"The laser controller answered with {len(data)} bytes where 8 were expected."
        )
    word0, word1, word2, status = _REPLY.unpack(data)
    return word0, word1, word2, status


def build_packets(commands: Sequence[tuple[int, ...]]) -> tuple[bytes, ...]:
    """Pack list commands into 3,072-byte packets: 256 commands each, the tail padded.

    Each command is ``(opcode, parameter, ...)`` with at most five parameters; missing
    ones are 0. The opcode must be a list opcode (0x8000 and up).

    The list always ends with at least one ``listEndOfList``, so the controller never runs
    off the end of what it was given: when the commands fill their last packet exactly, one
    more packet of padding follows. No commands at all gives one packet of padding, which
    is a complete list that does nothing. galvoplotter produces the same bytes.

    Raises ``ValueError`` for a command that cannot be encoded or is not a list command.
    """
    records: list[bytes] = []
    for command in commands:
        if len(command) == 0:
            raise ValueError("A list command needs an opcode.")
        record = encode_command(*command)
        if command[0] < FIRST_LIST_OPCODE:
            raise ValueError(
                f"{opcode_name(command[0])} is a single command and cannot go in a list packet."
            )
        records.append(record)
    padding = LIST_COMMANDS - len(records) % LIST_COMMANDS
    records.extend([_PADDING] * padding)
    stream = b"".join(records)
    return tuple(stream[start : start + LIST_BYTES] for start in range(0, len(stream), LIST_BYTES))


def iter_packet(packet: bytes) -> Iterator[tuple[int, Params]]:
    """The 256 commands of one list packet, in order, padding included.

    Raises ``ValueError`` at once, before anything is yielded, unless the packet is exactly
    3,072 bytes.
    """
    if len(packet) != LIST_BYTES:
        raise ValueError(f"A list packet is 3072 bytes, not {len(packet)}.")
    return (
        decode_command(packet[start : start + COMMAND_BYTES])
        for start in range(0, LIST_BYTES, COMMAND_BYTES)
    )


def signed_delay(value_us: int) -> tuple[int, int]:
    """A signed delay as the two words the controller takes: magnitude, then the sign.

    The second word is 0x8000 for a negative delay and 0 otherwise, zero included.
    Raises ``ValueError`` unless the value is a whole number from -65535 to 65535.
    """
    if isinstance(value_us, bool) or not isinstance(value_us, int) or abs(value_us) > _MAX_WORD:
        raise ValueError(f"A delay must be a whole number from -65535 to 65535, not {value_us!r}.")
    return abs(value_us), (_NEGATIVE if value_us < 0 else 0)
