"""Tests for laserstation.lmc.opcodes.

The opcode numbers are the wire protocol, and the frozen sets are the single definition of
what the station may ever send. So every expected value below is typed in by hand as a
number: from the contract (docs/superpowers/specs/contracts/lmc.md), from the tables in
research report 03, and from Balor's recording of EZCAD2's own USB traffic, which shows
most of them on the wire. Nothing expected here is computed by the code under test.
"""

from __future__ import annotations

import dataclasses

import pytest

from laserstation.lmc import opcodes

# Every opcode the contract names, with its number.
CONTRACT_OPCODES = {
    # single commands
    "LaserSignalOn": 0x000F,
    "StopList": 0x0020,
    "RestartList": 0x0013,
    "GetVersion": 0x0007,
    "GetSerialNo": 0x0009,
    "ReadPort": 0x0025,
    "GetPositionXY": 0x000C,
    "GetMarkTime": 0x0041,
    "Fiber_GetStMO_AP": 0x0034,
    "StopExecute": 0x001F,
    "ResetList": 0x0012,
    "Fiber_SetMo": 0x0033,
    "WritePort": 0x0021,
    "SetEndOfList": 0x0019,
    "ExecuteList": 0x0005,
    "SetControlMode": 0x0016,
    "EzcadReset": 0x0003,
    "Reset": 0x0040,
    "WriteCorTable": 0x0015,
    "WriteCorLine": 0x0010,
    "EnableLaser": 0x0004,
    "SetLaserMode": 0x001B,
    "SetDelayMode": 0x0017,
    "SetTiming": 0x001C,
    "SetStandby": 0x001D,
    "SetFirstPulseKiller": 0x001A,
    "SetPwmHalfPeriod": 0x001E,
    "SetPwmPulseWidth": 0x0006,
    "SetFpkParam2": 0x002E,
    "SetFlyRes": 0x0032,
    "EnableZ": 0x003A,
    "WriteAnalogPort1": 0x0022,
    # list commands
    "listReadyMark": 0x8051,
    "listEndOfList": 0x8002,
    "listJumpTo": 0x8001,
    "listJumpSpeed": 0x8006,
    "listMarkSpeed": 0x800C,
    "listJumpDelay": 0x800D,
    "listLaserOnDelay": 0x8007,
    "listLaserOffDelay": 0x8008,
    "listPolygonDelay": 0x800F,
    "listDelayTime": 0x8004,
    "listWritePort": 0x8011,
    "listMarkTo": 0x8005,
    "listMarkCurrent": 0x8012,
    "listQSwitchPeriod": 0x801B,
    "listFiberOpenMO": 0x8021,
    "listLaserOnPoint": 0x8003,
    "listWaitForInput": 0x8022,
    "listFlyWaitInput": 0x801F,
    "listDirectLaserSwitch": 0x801C,
}

# The contract's table of sets, as numbers.
SINGLE_ALWAYS = {0x0007, 0x0009, 0x0025, 0x000C, 0x0041, 0x0034, 0x001F, 0x0012}
SINGLE_ALWAYS_IF_ZERO = {0x0033, 0x0021}  # Fiber_SetMo(0), WritePort(0)
SINGLE_INIT = {
    0x0003,
    0x0040,
    0x0015,
    0x0010,
    0x0004,
    0x0016,
    0x001B,
    0x0017,
    0x001C,
    0x001D,
    0x001A,
    0x001E,
    0x0006,
    0x002E,
    0x0032,
    0x003A,
    0x0022,
    0x0031,  # InputPort, since A12 (2026-11-18): EZCAD2 sends it at start-up on the B4
}
SINGLE_LIST_CONTROL = {0x0019, 0x0005, 0x0016}
LIST_PREVIEW = {
    0x8051,
    0x8002,
    0x8001,
    0x8006,
    0x800C,
    0x800D,
    0x8007,
    0x8008,
    0x800F,
    0x8004,
    0x8011,
}
LIST_MARK = LIST_PREVIEW | {0x8005, 0x8012, 0x801B, 0x8021}
EMISSION_CAPABLE = {0x8005, 0x8003, 0x000F, 0x0033, 0x8021}
EMISSION_CAPABLE_UNLESS_ZERO = {0x0033, 0x8021}

NEVER_NAMED = {0x000F, 0x0020, 0x0013, 0x8003, 0x8022, 0x801F, 0x801C}
NEVER_FLY = {0x002B, 0x0038, 0x801A, 0x801D, 0x8028}
NEVER_WELD = {0x8024, 0x8025}
NEVER_CO2 = {0x800A, 0x800B, 0x801E}
NEVER_AXIS = {0x0026, 0x0027, 0x0028, 0x0029, 0x002A}
NEVER_ANALOG_2_X = {0x0023, 0x0024}
# Known to galvoplotter and not named in the contract: never, however harmless they look.
NEVER_UNNAMED_EXAMPLES = {0x0002, 0x000A, 0x000D, 0x000E, 0x0018, 0x8023, 0x8026}

SENDABLE = SINGLE_ALWAYS | SINGLE_ALWAYS_IF_ZERO | SINGLE_INIT | SINGLE_LIST_CONTROL | LIST_MARK

# Every opcode in the two recordings of EZCAD2's own USB traffic that ship with Balor
# (balor/BJJCZ_LMCV4_FIBER_M_blobs.py and Documentation/ThreeOvals.pcap), decoded as data
# on 2026-11-15. Typed in from that decode; the recordings are not part of this repo.
SEEN_FROM_EZCAD2 = {
    # single commands (blobs: init, start, run, end, quit, mark_prefix, mark_suffix)
    0x0003,
    0x0004,
    0x0005,
    0x0006,
    0x0007,
    0x0009,
    0x000C,
    0x000D,
    0x0010,
    0x0012,
    0x0015,
    0x0016,
    0x0017,
    0x0019,
    0x001A,
    0x001B,
    0x001C,
    0x001D,
    0x001E,
    0x001F,
    0x0021,
    0x0022,
    0x0025,
    0x002E,
    0x0032,
    0x0033,
    0x0034,
    0x003A,
    0x0041,
    # list commands (blobs: the preview lists; pcap: the mark list)
    0x8001,
    0x8002,
    0x8004,
    0x8005,
    0x8006,
    0x8007,
    0x8008,
    0x800C,
    0x800D,
    0x800F,
    0x8012,
    0x801B,
    0x8021,
    0x8051,
}

# Every opcode in EZCAD2's start-up and marks on this B4 that Balor's recordings lack (the
# commissioning recording of 2026-11-17, read in step A12). 0x0066 and 0x0069 are sent and
# read at program start only; the contract does not name them.
SEEN_FROM_EZCAD2_ON_THE_B4 = {0x0031, 0x0040, 0x0066, 0x0069}

UNKNOWN_SAMPLES = [0x0000, 0x0001, 0x0008, 0x0037, 0x0042, 0x7FFF, 0x8000, 0x8009, 0x8052, 0xFFFF]

FLAGS = (
    "never",
    "single_always",
    "single_init",
    "single_list_control",
    "list_preview",
    "list_mark",
    "emission_capable",
)


def flags(classification) -> set[str]:
    return {name for name in FLAGS if getattr(classification, name)}


def opcode_constants() -> dict[str, int]:
    """Every opcode constant the module defines: its mixed-case integer names."""
    return {
        name: value
        for name, value in vars(opcodes).items()
        if isinstance(value, int) and not name.startswith("_") and not name.isupper()
    }


# ------------------------------------------------------------------------- constants


@pytest.mark.parametrize(("name", "number"), sorted(CONTRACT_OPCODES.items()))
def test_every_opcode_the_contract_names_has_its_number(name, number):
    assert getattr(opcodes, name) == number


def test_no_two_constants_share_a_number():
    constants = opcode_constants()
    assert len(set(constants.values())) == len(constants)


def test_names_lookup_covers_exactly_the_constants():
    constants = opcode_constants()
    assert dict(opcodes.NAMES) == {number: name for name, number in constants.items()}


def test_opcode_name_for_logs():
    assert opcodes.opcode_name(0x8005) == "listMarkTo"
    assert opcodes.opcode_name(0x0033) == "Fiber_SetMo"
    assert opcodes.opcode_name(0x0003) == "EzcadReset"
    assert opcodes.opcode_name(0x1234) == "unknown 0x1234"
    assert opcodes.opcode_name(0x0008) == "unknown 0x0008"


def test_constants_equal_galvoplotter():
    """The oracle: galvoplotter 0.2.0's own table, number for number and name for name."""
    consts = pytest.importorskip("galvo.consts")
    theirs = {**consts.single_command_lookup, **consts.list_command_lookup}
    assert len(theirs) == 86
    for number, name in theirs.items():
        assert getattr(consts, name) == number  # their lookup agrees with their constants
        assert getattr(opcodes, name) == number
        assert opcodes.NAMES[number] == name
    # The one opcode we know that galvoplotter does not: EZCAD2's reset.
    assert set(opcodes.NAMES) - set(theirs) == {0x0003}


# ------------------------------------------------------------------------------ sets


@pytest.mark.parametrize(
    ("set_name", "expected"),
    [
        ("SINGLE_ALWAYS", SINGLE_ALWAYS),
        ("SINGLE_ALWAYS_IF_ZERO", SINGLE_ALWAYS_IF_ZERO),
        ("SINGLE_INIT", SINGLE_INIT),
        ("SINGLE_LIST_CONTROL", SINGLE_LIST_CONTROL),
        ("LIST_PREVIEW", LIST_PREVIEW),
        ("LIST_MARK", LIST_MARK),
        ("EMISSION_CAPABLE", EMISSION_CAPABLE),
        ("EMISSION_CAPABLE_UNLESS_ZERO", EMISSION_CAPABLE_UNLESS_ZERO),
    ],
)
def test_set_is_exactly_the_contract_table(set_name, expected):
    actual = getattr(opcodes, set_name)
    assert isinstance(actual, frozenset)
    assert actual == expected


@pytest.mark.parametrize(
    "group",
    [
        NEVER_NAMED,
        NEVER_FLY,
        NEVER_WELD,
        NEVER_CO2,
        NEVER_AXIS,
        NEVER_ANALOG_2_X,
        NEVER_UNNAMED_EXAMPLES,
    ],
)
def test_never_holds_every_group_the_contract_lists(group):
    assert isinstance(opcodes.NEVER, frozenset)
    assert group <= opcodes.NEVER


def test_never_is_every_known_opcode_not_otherwise_allowed():
    known = set(opcodes.NAMES)
    assert known - SENDABLE == opcodes.NEVER
    assert len(opcodes.NEVER) == 86 + 1 - len(SENDABLE)


@pytest.mark.parametrize(
    "allowed",
    [
        "SINGLE_ALWAYS",
        "SINGLE_ALWAYS_IF_ZERO",
        "SINGLE_INIT",
        "SINGLE_LIST_CONTROL",
        "LIST_PREVIEW",
        "LIST_MARK",
    ],
)
def test_never_shares_nothing_with_an_allowed_set(allowed):
    assert not (opcodes.NEVER & getattr(opcodes, allowed))


def test_single_sets_hold_only_single_opcodes_and_list_sets_only_list_opcodes():
    assert opcodes.FIRST_LIST_OPCODE == 0x8000
    singles = (
        opcodes.SINGLE_ALWAYS
        | opcodes.SINGLE_ALWAYS_IF_ZERO
        | opcodes.SINGLE_INIT
        | opcodes.SINGLE_LIST_CONTROL
    )
    assert all(0 < opcode < 0x8000 for opcode in singles)
    assert all(0x8000 <= opcode <= 0xFFFF for opcode in opcodes.LIST_MARK)


def test_always_allowed_commands_are_in_no_other_single_set():
    always = opcodes.SINGLE_ALWAYS | opcodes.SINGLE_ALWAYS_IF_ZERO
    assert not (opcodes.SINGLE_ALWAYS & opcodes.SINGLE_ALWAYS_IF_ZERO)
    assert not (always & opcodes.SINGLE_INIT)
    assert not (always & opcodes.SINGLE_LIST_CONTROL)


def test_init_and_list_control_share_only_set_control_mode():
    shared = opcodes.SINGLE_INIT & opcodes.SINGLE_LIST_CONTROL
    assert shared == {0x0016}


def test_everything_sendable_was_sent_by_ezcad2_itself_except_one_command():
    """Only galvoplotter's in-list port write lacks EZCAD2's example.

    A new sendable opcode that EZCAD2 was never seen to send must be added here by hand,
    which is the moment to ask what proves it is safe. The reset 0x0040 and InputPort were
    added on 2026-11-18, when the recording of this B4 showed EZCAD2 sending them (A12).
    """
    seen = SEEN_FROM_EZCAD2 | SEEN_FROM_EZCAD2_ON_THE_B4
    only_ours = SENDABLE - seen
    assert only_ours == {0x8011}
    # EZCAD2 also sends GotoXY before every job, and 0x0066 and 0x0069 at program start on
    # the B4. The contract does not name them: never.
    only_ezcad2 = seen - SENDABLE
    assert only_ezcad2 == {0x000D, 0x0066, 0x0069}
    assert 0x000D in opcodes.NEVER


def test_a_preview_list_can_hold_nothing_that_emits():
    assert opcodes.LIST_PREVIEW < opcodes.LIST_MARK
    assert not (opcodes.EMISSION_CAPABLE & opcodes.LIST_PREVIEW)


def test_emission_capable_commands_are_never_unconditionally_allowed_singles():
    assert not (opcodes.EMISSION_CAPABLE & opcodes.SINGLE_ALWAYS)
    assert not (opcodes.EMISSION_CAPABLE & opcodes.SINGLE_INIT)
    assert not (opcodes.EMISSION_CAPABLE & opcodes.SINGLE_LIST_CONTROL)
    assert opcodes.EMISSION_CAPABLE_UNLESS_ZERO < opcodes.EMISSION_CAPABLE


# -------------------------------------------------------------------------- classify

CLASSIFY_CASES = [
    # Fiber_SetMo: off with a zero argument, emission-capable with anything else.
    (0x0033, (), {"single_always"}),
    (0x0033, (0,), {"single_always"}),
    (0x0033, (0, 0, 0, 0, 0), {"single_always"}),
    (0x0033, (1,), {"emission_capable"}),
    (0x0033, (2,), {"emission_capable"}),
    (0x0033, (0xFFFF,), {"emission_capable"}),
    (0x0033, (0, 1), {"emission_capable"}),
    (0x0033, (0, 0, 0, 0, 1), {"emission_capable"}),
    # listFiberOpenMO: the same rule inside a list.
    (0x8021, (), {"list_mark"}),
    (0x8021, (0,), {"list_mark"}),
    (0x8021, (0, 0, 0, 0, 0), {"list_mark"}),
    (0x8021, (1,), {"list_mark", "emission_capable"}),
    (0x8021, (2,), {"list_mark", "emission_capable"}),
    (0x8021, (0, 0, 7), {"list_mark", "emission_capable"}),
    # WritePort: always allowed only with value 0. Other values are for the link's own
    # per-mode rule (the red-light bit), so they are in no set and not "never" either.
    (0x0021, (), {"single_always"}),
    (0x0021, (0,), {"single_always"}),
    (0x0021, (0x0100,), set()),
    (0x0021, (1,), set()),
    (0x0021, (0, 1), set()),
    # Emission-capable whatever the arguments.
    (0x8005, (), {"list_mark", "emission_capable"}),
    (0x8005, (0x8000, 0x8000, 0, 0), {"list_mark", "emission_capable"}),
    (0x8003, (10,), {"never", "emission_capable"}),
    (0x000F, (), {"never", "emission_capable"}),
    # Plain members.
    (0x0007, (1,), {"single_always"}),
    (0x0041, (3,), {"single_always"}),
    (0x0025, (), {"single_always"}),
    (0x001F, (), {"single_always"}),
    (0x0012, (), {"single_always"}),
    (0x0016, (0,), {"single_init", "single_list_control"}),
    (0x0016, (1,), {"single_init", "single_list_control"}),
    (0x0005, (), {"single_list_control"}),
    (0x0019, (0,), {"single_list_control"}),
    (0x0010, (5, 0x8005, 1), {"single_init"}),
    (0x0003, (), {"single_init"}),
    (0x0040, (), {"single_init"}),
    (0x0040, (1,), {"single_init"}),
    (0x0031, (4,), {"single_init"}),
    (0x0031, (1,), {"single_init"}),
    (0x0022, (0x07FF,), {"single_init"}),
    (0x8001, (1, 2, 0, 3), {"list_preview", "list_mark"}),
    (0x8011, (0x0100,), {"list_preview", "list_mark"}),
    (0x8002, (), {"list_preview", "list_mark"}),
    (0x8051, (), {"list_preview", "list_mark"}),
    (0x8012, (4095,), {"list_mark"}),
    (0x801B, (667,), {"list_mark"}),
    # Never.
    (0x0020, (), {"never"}),
    (0x0013, (), {"never"}),
    (0x000D, (0x8000, 0x8000), {"never"}),
    (0x0002, (), {"never"}),
    (0x000E, (), {"never"}),
    (0x8022, (0x8000, 0), {"never"}),
    (0x801C, (), {"never"}),
]


@pytest.mark.parametrize(("opcode", "params", "expected"), CLASSIFY_CASES)
def test_classify(opcode, params, expected):
    assert flags(opcodes.classify(opcode, params)) == expected


@pytest.mark.parametrize("opcode", UNKNOWN_SAMPLES)
@pytest.mark.parametrize("params", [(), (0,), (1,), (0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF)])
def test_an_unknown_opcode_is_never_allowed(opcode, params):
    result = opcodes.classify(opcode, params)
    assert flags(result) == {"never"}
    assert result.known is False
    assert result.name == f"unknown 0x{opcode:04X}"


def test_classify_reports_the_opcode_its_name_and_its_kind():
    mark = opcodes.classify(0x8005, (1, 2, 0, 3))
    assert (mark.opcode, mark.name, mark.known, mark.is_list) == (0x8005, "listMarkTo", True, True)
    port = opcodes.classify(0x0025)
    assert (port.opcode, port.name, port.known, port.is_list) == (0x0025, "ReadPort", True, False)
    assert opcodes.classify(0x7FFF).is_list is False
    assert opcodes.classify(0x8000).is_list is True


def test_classification_cannot_be_changed():
    result = opcodes.classify(0x0033, (1,))
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.emission_capable = False  # type: ignore[misc]


def test_classify_refuses_more_than_five_parameters():
    with pytest.raises(ValueError, match="five"):
        opcodes.classify(0x0007, (0, 0, 0, 0, 0, 0))


@pytest.mark.parametrize("params", [(), (0,), (1,), (0, 0, 0, 0, 1)])
def test_classify_over_the_whole_opcode_space(params):
    """Default deny: outside the hand-typed table nothing is allowed and nothing is quiet."""
    zero = all(word == 0 for word in params)
    for opcode in range(0x10000):
        result = opcodes.classify(opcode, params)
        got = flags(result)
        assert ("never" in got) == (opcode not in SENDABLE), hex(opcode)
        if "never" in got:
            assert got <= {"never", "emission_capable"}, hex(opcode)
        assert ("single_always" in got) == (
            opcode in SINGLE_ALWAYS or (opcode in SINGLE_ALWAYS_IF_ZERO and zero)
        ), hex(opcode)
        assert ("single_init" in got) == (opcode in SINGLE_INIT), hex(opcode)
        assert ("single_list_control" in got) == (opcode in SINGLE_LIST_CONTROL), hex(opcode)
        assert ("list_preview" in got) == (opcode in LIST_PREVIEW), hex(opcode)
        assert ("list_mark" in got) == (opcode in LIST_MARK), hex(opcode)
        assert ("emission_capable" in got) == (
            opcode in EMISSION_CAPABLE and not (opcode in EMISSION_CAPABLE_UNLESS_ZERO and zero)
        ), hex(opcode)
        assert result.is_list == (opcode >= 0x8000), hex(opcode)
