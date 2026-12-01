"""Opcodes of the BJJCZ LMC controller, and the single definition of what may be sent.

The numbers and names are those of galvoplotter 0.2.0, ``galvo/consts.py``
(https://github.com/meerk40t/galvoplotter, MIT licence, Copyright (c) 2023 MeerK40t).
Every one the station may send was also checked against the tables in research report 03
and against Balor's two recordings of EZCAD2's own USB traffic. EZCAD2 itself was seen to
send all of them except ``listWritePort`` (0x8011), which only galvoplotter sends:
``Reset`` (0x0040, with 1) and ``InputPort`` (0x0031, with 4 and then 1) are in EZCAD2's
start-up on this B4 (the commissioning recording of 2026-11-17, step A12), though not in
Balor's. ``EzcadReset`` is the one constant here that galvoplotter does not have.

The frozen sets are the table in the contract (docs/superpowers/specs/contracts/lmc.md,
"opcodes.py"). Three commands depend on their argument:

* ``Fiber_SetMo`` and ``WritePort`` are always allowed only with a zero argument, which
  switches the oscillator or the outputs off.
* ``Fiber_SetMo`` and ``listFiberOpenMO`` can start emission unless their argument is zero.

"A zero argument" means that every parameter word is 0. That rule lives in one place,
:func:`classify`. Ask it. Do not test ``opcode in SOME_SET`` for those three commands: the
plain sets are written so that such a test errs on the safe side (it refuses, or it calls
the command emission-capable), which will show up as a failing test, not as a laser pulse.

``Fiber_SetMo(1)`` stays emission-capable and in no set here. Since 2026-11-18 SafeLink
sends it in the ezcad dialect, under a rule of its own (``link.py``, ``_may_open``; the
contract's "oscillator rule"), as the host's oscillator-on just before each mark chunk runs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

FIRST_LIST_OPCODE = 0x8000
"""Opcodes from here up go inside a list packet; lower ones are single commands."""

MAX_PARAMS = 5
"""A command is an opcode and five parameter words."""

# ----------------------------------------------------------------------- list commands

listJumpTo = 0x8001
listEndOfList = 0x8002
listLaserOnPoint = 0x8003
listDelayTime = 0x8004
listMarkTo = 0x8005
listJumpSpeed = 0x8006
listLaserOnDelay = 0x8007
listLaserOffDelay = 0x8008
listMarkFreq = 0x800A
listMarkPowerRatio = 0x800B
listMarkSpeed = 0x800C
listJumpDelay = 0x800D
listPolygonDelay = 0x800F
listWritePort = 0x8011
listMarkCurrent = 0x8012
listMarkFreq2 = 0x8013
listFlyEnable = 0x801A
listQSwitchPeriod = 0x801B
listDirectLaserSwitch = 0x801C
listFlyDelay = 0x801D
listSetCo2FPK = 0x801E
listFlyWaitInput = 0x801F
listFiberOpenMO = 0x8021
listWaitForInput = 0x8022
listChangeMarkCount = 0x8023
listSetWeldPowerWave = 0x8024
listEnableWeldPowerWave = 0x8025
listFiberYLPMPulseWidth = 0x8026
listFlyEncoderCount = 0x8028
listSetDaZWord = 0x8029
listJptSetParam = 0x8050
listReadyMark = 0x8051

# --------------------------------------------------------------------- single commands

DisableLaser = 0x0002
EzcadReset = 0x0003
"""What EZCAD2 itself sends at connect where galvoplotter sends ``Reset`` (0x0040). Not in
galvoplotter; Balor calls it reset. Seen in the recording of EZCAD2's start-up."""
EnableLaser = 0x0004
ExecuteList = 0x0005
SetPwmPulseWidth = 0x0006
GetVersion = 0x0007
GetSerialNo = 0x0009
GetListStatus = 0x000A
GetPositionXY = 0x000C
GotoXY = 0x000D
LaserSignalOff = 0x000E
LaserSignalOn = 0x000F
WriteCorLine = 0x0010
ResetList = 0x0012
RestartList = 0x0013
WriteCorTable = 0x0015
SetControlMode = 0x0016
SetDelayMode = 0x0017
SetMaxPolyDelay = 0x0018
SetEndOfList = 0x0019
SetFirstPulseKiller = 0x001A
SetLaserMode = 0x001B
SetTiming = 0x001C
SetStandby = 0x001D
SetPwmHalfPeriod = 0x001E
StopExecute = 0x001F
StopList = 0x0020
WritePort = 0x0021
WriteAnalogPort1 = 0x0022
WriteAnalogPort2 = 0x0023
WriteAnalogPortX = 0x0024
ReadPort = 0x0025
SetAxisMotionParam = 0x0026
SetAxisOriginParam = 0x0027
AxisGoOrigin = 0x0028
MoveAxisTo = 0x0029
GetAxisPos = 0x002A
GetFlyWaitCount = 0x002B
GetMarkCount = 0x002D
SetFpkParam2 = 0x002E
FiberPulseWidth = 0x002F
FiberGetConfigExtend = 0x0030
InputPort = 0x0031
SetFlyRes = 0x0032
Fiber_SetMo = 0x0033
Fiber_GetStMO_AP = 0x0034
GetUserData = 0x0036
GetFlySpeed = 0x0038
DisableZ = 0x0039
EnableZ = 0x003A
SetZData = 0x003B
SetSPISimmerCurrent = 0x003C
Reset = 0x0040
GetMarkTime = 0x0041
SetFpkParam = 0x0062

# ------------------------------------------------------------------------ names, for logs

NAMES: Mapping[int, str] = MappingProxyType(
    {
        listJumpTo: "listJumpTo",
        listEndOfList: "listEndOfList",
        listLaserOnPoint: "listLaserOnPoint",
        listDelayTime: "listDelayTime",
        listMarkTo: "listMarkTo",
        listJumpSpeed: "listJumpSpeed",
        listLaserOnDelay: "listLaserOnDelay",
        listLaserOffDelay: "listLaserOffDelay",
        listMarkFreq: "listMarkFreq",
        listMarkPowerRatio: "listMarkPowerRatio",
        listMarkSpeed: "listMarkSpeed",
        listJumpDelay: "listJumpDelay",
        listPolygonDelay: "listPolygonDelay",
        listWritePort: "listWritePort",
        listMarkCurrent: "listMarkCurrent",
        listMarkFreq2: "listMarkFreq2",
        listFlyEnable: "listFlyEnable",
        listQSwitchPeriod: "listQSwitchPeriod",
        listDirectLaserSwitch: "listDirectLaserSwitch",
        listFlyDelay: "listFlyDelay",
        listSetCo2FPK: "listSetCo2FPK",
        listFlyWaitInput: "listFlyWaitInput",
        listFiberOpenMO: "listFiberOpenMO",
        listWaitForInput: "listWaitForInput",
        listChangeMarkCount: "listChangeMarkCount",
        listSetWeldPowerWave: "listSetWeldPowerWave",
        listEnableWeldPowerWave: "listEnableWeldPowerWave",
        listFiberYLPMPulseWidth: "listFiberYLPMPulseWidth",
        listFlyEncoderCount: "listFlyEncoderCount",
        listSetDaZWord: "listSetDaZWord",
        listJptSetParam: "listJptSetParam",
        listReadyMark: "listReadyMark",
        DisableLaser: "DisableLaser",
        EzcadReset: "EzcadReset",
        EnableLaser: "EnableLaser",
        ExecuteList: "ExecuteList",
        SetPwmPulseWidth: "SetPwmPulseWidth",
        GetVersion: "GetVersion",
        GetSerialNo: "GetSerialNo",
        GetListStatus: "GetListStatus",
        GetPositionXY: "GetPositionXY",
        GotoXY: "GotoXY",
        LaserSignalOff: "LaserSignalOff",
        LaserSignalOn: "LaserSignalOn",
        WriteCorLine: "WriteCorLine",
        ResetList: "ResetList",
        RestartList: "RestartList",
        WriteCorTable: "WriteCorTable",
        SetControlMode: "SetControlMode",
        SetDelayMode: "SetDelayMode",
        SetMaxPolyDelay: "SetMaxPolyDelay",
        SetEndOfList: "SetEndOfList",
        SetFirstPulseKiller: "SetFirstPulseKiller",
        SetLaserMode: "SetLaserMode",
        SetTiming: "SetTiming",
        SetStandby: "SetStandby",
        SetPwmHalfPeriod: "SetPwmHalfPeriod",
        StopExecute: "StopExecute",
        StopList: "StopList",
        WritePort: "WritePort",
        WriteAnalogPort1: "WriteAnalogPort1",
        WriteAnalogPort2: "WriteAnalogPort2",
        WriteAnalogPortX: "WriteAnalogPortX",
        ReadPort: "ReadPort",
        SetAxisMotionParam: "SetAxisMotionParam",
        SetAxisOriginParam: "SetAxisOriginParam",
        AxisGoOrigin: "AxisGoOrigin",
        MoveAxisTo: "MoveAxisTo",
        GetAxisPos: "GetAxisPos",
        GetFlyWaitCount: "GetFlyWaitCount",
        GetMarkCount: "GetMarkCount",
        SetFpkParam2: "SetFpkParam2",
        FiberPulseWidth: "FiberPulseWidth",
        FiberGetConfigExtend: "FiberGetConfigExtend",
        InputPort: "InputPort",
        SetFlyRes: "SetFlyRes",
        Fiber_SetMo: "Fiber_SetMo",
        Fiber_GetStMO_AP: "Fiber_GetStMO_AP",
        GetUserData: "GetUserData",
        GetFlySpeed: "GetFlySpeed",
        DisableZ: "DisableZ",
        EnableZ: "EnableZ",
        SetZData: "SetZData",
        SetSPISimmerCurrent: "SetSPISimmerCurrent",
        Reset: "Reset",
        GetMarkTime: "GetMarkTime",
        SetFpkParam: "SetFpkParam",
    }
)
"""Every known opcode and its name. An opcode that is not a key here is unknown."""

# ------------------------------------------------------------------------------- the sets

SINGLE_ALWAYS: frozenset[int] = frozenset(
    {
        GetVersion,
        GetSerialNo,
        ReadPort,
        GetPositionXY,
        GetMarkTime,
        Fiber_GetStMO_AP,
        StopExecute,
        ResetList,
    }
)
"""Single commands allowed in every mode, whatever their arguments."""

SINGLE_ALWAYS_IF_ZERO: frozenset[int] = frozenset({Fiber_SetMo, WritePort})
"""Single commands allowed in every mode only with a zero argument: oscillator off, and
every output off. They are kept out of ``SINGLE_ALWAYS`` on purpose."""

SINGLE_INIT: frozenset[int] = frozenset(
    {
        EzcadReset,
        Reset,
        WriteCorTable,
        WriteCorLine,
        EnableLaser,
        SetControlMode,
        SetLaserMode,
        SetDelayMode,
        SetTiming,
        SetStandby,
        SetFirstPulseKiller,
        SetPwmHalfPeriod,
        SetPwmPulseWidth,
        SetFpkParam2,
        SetFlyRes,
        EnableZ,
        WriteAnalogPort1,
        InputPort,
    }
)
"""Single commands only the init sequence inside ``open()`` may send. The init sequence
also sends ``Fiber_SetMo(0)``, ``Fiber_GetStMO_AP`` and ``WritePort(0)``; those are always
allowed and are not repeated here."""

SINGLE_LIST_CONTROL: frozenset[int] = frozenset({SetEndOfList, ExecuteList, SetControlMode})
"""Single commands that commit and start a list."""

LIST_PREVIEW: frozenset[int] = frozenset(
    {
        listReadyMark,
        listEndOfList,
        listJumpTo,
        listJumpSpeed,
        listMarkSpeed,
        listJumpDelay,
        listLaserOnDelay,
        listLaserOffDelay,
        listPolygonDelay,
        listDelayTime,
        listWritePort,
    }
)
"""List commands a red-dot preview may hold. None of them can emit."""

LIST_MARK: frozenset[int] = LIST_PREVIEW | frozenset(
    {listMarkTo, listMarkCurrent, listQSwitchPeriod, listFiberOpenMO}
)
"""List commands a mark chunk may hold."""

EMISSION_CAPABLE: frozenset[int] = frozenset(
    {listMarkTo, listLaserOnPoint, LaserSignalOn, Fiber_SetMo, listFiberOpenMO}
)
"""Commands that can cause emission with at least one argument value."""

EMISSION_CAPABLE_UNLESS_ZERO: frozenset[int] = frozenset({Fiber_SetMo, listFiberOpenMO})
"""The members of ``EMISSION_CAPABLE`` that are harmless with a zero argument (oscillator
off). With any other argument they count as emission-capable: the contract names the value
1, and nobody knows what the board does with 2."""

NEVER: frozenset[int] = frozenset(
    {
        # Named in the contract.
        LaserSignalOn,
        StopList,
        RestartList,
        listLaserOnPoint,
        listWaitForInput,
        listFlyWaitInput,
        listDirectLaserSwitch,
        # Fly (marking on a moving conveyor).
        GetFlyWaitCount,
        GetFlySpeed,
        listFlyEnable,
        listFlyDelay,
        listFlyEncoderCount,
        # Weld.
        listSetWeldPowerWave,
        listEnableWeldPowerWave,
        # CO2 and other laser sources.
        listMarkFreq,
        listMarkPowerRatio,
        listMarkFreq2,
        listSetCo2FPK,
        listFiberYLPMPulseWidth,
        listJptSetParam,
        FiberPulseWidth,
        FiberGetConfigExtend,
        SetSPISimmerCurrent,
        # Axis and Z.
        SetAxisMotionParam,
        SetAxisOriginParam,
        AxisGoOrigin,
        MoveAxisTo,
        GetAxisPos,
        DisableZ,
        SetZData,
        listSetDaZWord,
        # Analog ports 2 and X.
        WriteAnalogPort2,
        WriteAnalogPortX,
        # Everything else the contract does not name.
        DisableLaser,
        GetListStatus,
        GotoXY,
        LaserSignalOff,
        SetMaxPolyDelay,
        GetMarkCount,
        GetUserData,
        SetFpkParam,
        listChangeMarkCount,
    }
)
"""Known opcodes that are refused in every mode. An unknown opcode is refused as well; see
:func:`classify`."""


# ------------------------------------------------------------------------------ classify


@dataclass(frozen=True)
class Classification:
    """What one command, with its arguments, is. Made by :func:`classify`."""

    opcode: int
    name: str
    """The opcode's name, or ``unknown 0x....``."""
    known: bool
    is_list: bool
    """True for an opcode that belongs inside a list packet (0x8000 and up)."""
    never: bool
    """True for a ``NEVER`` opcode and for every unknown opcode. Refuse it in every mode."""
    single_always: bool
    """Allowed in every mode. Depends on the argument for ``Fiber_SetMo`` and ``WritePort``."""
    single_init: bool
    single_list_control: bool
    list_preview: bool
    list_mark: bool
    emission_capable: bool
    """Can cause emission. Depends on the argument for ``Fiber_SetMo`` and ``listFiberOpenMO``."""


def opcode_name(opcode: int) -> str:
    """The opcode's name for a log line, or ``unknown 0x....`` if it has none."""
    name = NAMES.get(opcode)
    if name is None:
        return f"unknown 0x{opcode:04X}"
    return name


def classify(opcode: int, params: Sequence[int] = ()) -> Classification:
    """Say which sets a command belongs to, taking its arguments into account.

    ``params`` holds the parameter words that follow the opcode; missing ones count as 0.
    More than five is a ``ValueError``. The answer for an opcode this module does not know
    is ``never``, with every other flag False.
    """
    if len(params) > MAX_PARAMS:
        raise ValueError(f"A command has at most five parameters, not {len(params)}.")
    argument_is_zero = all(word == 0 for word in params)
    known = opcode in NAMES
    return Classification(
        opcode=opcode,
        name=opcode_name(opcode),
        known=known,
        is_list=opcode >= FIRST_LIST_OPCODE,
        never=opcode in NEVER or not known,
        single_always=opcode in SINGLE_ALWAYS
        or (opcode in SINGLE_ALWAYS_IF_ZERO and argument_is_zero),
        single_init=opcode in SINGLE_INIT,
        single_list_control=opcode in SINGLE_LIST_CONTROL,
        list_preview=opcode in LIST_PREVIEW,
        list_mark=opcode in LIST_MARK,
        emission_capable=opcode in EMISSION_CAPABLE
        and not (opcode in EMISSION_CAPABLE_UNLESS_ZERO and argument_is_zero),
    )
