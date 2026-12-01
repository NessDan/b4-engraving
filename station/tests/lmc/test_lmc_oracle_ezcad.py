"""Oracle: the ``ezcad`` dialect against what EZCAD2 itself sent to a 20 W fibre LMCV4 board.

The expected sequences below are facts read from two recordings of EZCAD2's own USB
traffic, kept in Balor (Bryce Schroeder, GPL-3). Only opcode numbers and values are taken
from them, nothing else:

* BLOBS: ``balor/BJJCZ_LMCV4_FIBER_M_blobs.py``, the recorded sequences ``init``, ``start``,
  ``run``, ``end``, ``quit``, ``mark_prefix`` and ``mark_suffix``. ``init[16]`` is entry 16
  of the recorded ``init`` list. OUT and IN entries alternate, except that WriteCorLine and
  list packets get no IN.
* CAP: ``Documentation/ThreeOvals.pcap``, a USBPcap file of EZCAD2 marking three ovals.
  ``CAP #1660`` is bulk transfer 1660, counting from 0 the transfers that carry data (OUT
  on endpoint 0x02 and IN on 0x88 together) in capture order. The mark is #1648 to #3939,
  5.40 s to 5.64 s into the capture.

Both were decoded for this file with a throwaway reader (``ast.literal_eval`` of the blobs
file, a USBPcap reader for the capture), not taken from the research reports. EZCAD2 polls
the board between almost every two commands (``ReadPort``, ``GetVersion``); those polls
are left out of every recorded sequence here, as SafeLink's own ``ReadPort`` polls are left
out of what it sent. Opcodes are written as numbers, so that this file checks
``opcodes.py`` too.

Each test compares one step of a session with the recording and names, at the test, every
difference that the contract states as intended. A failing test is a difference nobody has
accepted.

Differences that the designer ruled intended on 2026-11-16, after this file had found them
or their like (the contract is to be amended to match; the numbers are the rulings'):

  R2  the oscillator-off comes before StopExecute, in the safe state on connect and at the
      start of every stop. EZCAD2 stops first. A stopped list no longer closes the
      oscillator itself, so with EZCAD2's order a host that died between the two commands
      left the oscillator on;
  R4  after a job and on a stop, the harmless list is written over the board's memory as
      the first thing once the oscillator is off, before the outputs are switched off and
      before the mark time is asked. A mark list left in memory could be run again by a
      hardware input; EZCAD2 leaves its list there;
  R5  no list relies on a position the board reports. EZCAD2 asks GetPositionXY before
      every list and measures its first jump from the answer. Ours never computes anything
      from that reply (its layout comes from a report nobody verified): every list ends
      with a jump to the centre, so the next one starts there, and the harmless list's one
      jump says the longest length there is, 0xFFFF, where EZCAD2 says the true one;
  R6  one oscillator-on and one oscillator-off for each chunk. EZCAD2 wraps every shape of
      a list in its own (and, by Balor's notes, every hatch line). A chunk of ours is a run
      of hatch lines, like one shape in EZCAD2: the oscillator stays on across the jumps
      between them;
  R7  speed words are cut to a whole count, as EZCAD2's recorded counts are.

And one ruled on 2026-11-16 after a review of the controller package (lmc D1, the designer's
ruling 1 of that review):

  D1  every chunk opens the oscillator and serves its wait at the head of its list, after
      the parameter block and before its first jump. EZCAD2 jumps to a shape's first point
      first and opens the oscillator there. With EZCAD2's order a stop that came while the
      chunk was still jumping out could let the list open the oscillator between the
      stop's oscillator-off and its StopExecute, and a host lost then left it on; how long
      that jump takes depends on the board's speed, which nobody has measured.
      ``opened_first`` moves EZCAD2's first oscillator-on and wait to where ours are.

And one adopted on 2026-11-18, after step A12 of commissioning recorded EZCAD2
marking on this very B4 (the A12 tests at the end of this file):

  H1  the host switches the oscillator, as EZCAD2 does on this B4: ``Fiber_SetMo(1)`` as the
      last write before each chunk's ExecuteList, ``Fiber_SetMo(0)`` once the chunk has
      ended, and no ``listFiberOpenMO`` in any list; the open-oscillator wait is the list's
      first command after ``listReadyMark``. On Balor's board (BLOBS, CAP) EZCAD2 opened the
      oscillator inside the list, round each shape, so every comparison with those
      recordings now names H1 where D1 stood: ``host_opened`` takes EZCAD2's in-list
      oscillator commands out and puts its wait at the head, where this B4's EZCAD2 has it.

A12: ``station/tests/fixtures/a12/a8-square.json``, EZCAD2's own traffic to this B4 for the
A8 square (10 x 10 mm at the centre, pen 0), decoded from the bytes of the commissioning
recording ``capture-A-laser-only.pcapng`` (2026-11-17, 22:56:15.50 to 22:56:18.00): every
command and list packet from the end of the red light to the end of the mark, polls left
out. It is contract test 14, the acceptance test of the oscillator change: what SafeLink
sends for the same square must equal it but for the differences named there, each of which
the test checks is really in the recording.
"""

from __future__ import annotations

import json
import math
import struct
from dataclasses import replace
from pathlib import Path

import pytest

from laserstation.errors import PlanError
from laserstation.lmc import compiler, dialect, verify
from laserstation.lmc import opcodes as op
from laserstation.lmc.corfile import CorTable
from laserstation.lmc.link import LinkMode, SafeLink
from laserstation.lmc.packets import LIST_BYTES, build_packets, decode_command, iter_packet
from laserstation.lmc.simlmc import (
    DISTANCE_WORD,
    LONGEST_DISTANCE_WORD,
    MARK_WITH_MO_OFF,
    MO_ON_AT_IDLE,
    SimClock,
    SimLmc,
    SimOptions,
)
from laserstation.model import (
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    LaserParams,
    MarkLimits,
    MarkPath,
    Permit,
    PlanPass,
)

PACKET = "list packet"
"""Stands for one 3,072-byte list packet in a sequence of single commands."""

CENTRE = 0x8000
PEDAL = 14

# 65536 / 65.536 = 1000 galvo units per mm, so a recorded position word w is the FIELD
# coordinate (w - 0x8000) / 1000 mm, and the plan below lands on the recorded words exactly.
FIELD = FieldCalibration(field_size_mm=65.536, swap_xy=False, window_mm=(-30.0, -30.0, 30.0, 30.0))

# The settings of the pen EZCAD2 marked the ovals with, as our settings. Speeds are given in
# mm/s that come out at 1000 units per mm and the 1.28 ms tick as exactly the recorded
# counts: the middle of each count, since a speed is cut to a whole count (R7) and
# count / 1.28 x 1.28 can land a hair under the count in floating point.
SETTINGS = ControllerSettings(
    dialect="ezcad",
    pedal_bit=PEDAL,
    pedal_pressed_level=0,
    idle_input_word=0xFFFA,
    laser_on_delay_us=-100,  # CAP #1660 record 5: 100 with the sign word 0x8000
    laser_off_delay_us=100,  # record 6
    polygon_delay_us=100,  # record 7: 10, in tens of us
    end_delay_us=300,  # record 61: listDelayTime 30 after each oval
    open_mo_delay_ms=8.0,  # record 11: listDelayTime 800 after each listFiberOpenMO(1)
    jump_delay=8,  # record 8
    jump_speed_mm_s=1017.5 / 1.28,  # record 3: listJumpSpeed 1017
    preview_speed_mm_s=1526.5 / 1.28,  # BLOBS start[358] records 1 and 2: 1526
    min_frequency_khz=20.0,  # the pen ran at 20 kHz: listQSwitchPeriod 1000
)
PEN = LaserParams(power_pct=2047 * 100 / 4095, speed_mm_s=254.5 / 1.28, frequency_khz=20.0)
LIMITS = MarkLimits()


# --------------------------------------------------------------------- recorded facts

# EZCAD2's start-up, BLOBS init, single commands in order, polls left out.
EZCAD2_IDENTIFY = (
    (0x0009, 0, 0, 0, 0, 0),  # [0] GetSerialNo
    (0x0007, 1, 0, 0, 0, 0),  # [2] GetVersion(1)
    (0x0009, 0, 0, 0, 0, 0),  # [4] GetSerialNo again
    (0x0034, 0, 0, 0, 0, 0),  # [6] Fiber_GetStMO_AP; [8] to [14] repeat [0] to [6]
)
EZCAD2_RESET_AND_TABLE = (
    (0x0003, 0, 0, 0, 0, 0),  # [16] reset (EzcadReset)
    (0x0015, 1, 0, 0, 0, 0),  # [18] WriteCorTable(1); [20] to [4244] 4,225 x WriteCorLine
)
EZCAD2_SETUP = (
    (0x0004, 0, 0, 0, 0, 0),  # [4245] EnableLaser
    (0x0016, 0, 0, 0, 0, 0),  # [4247] SetControlMode(0)
    (0x001B, 1, 0, 0, 0, 0),  # [4249] SetLaserMode(1)
    (0x0017, 1, 0, 0, 0, 0),  # [4251] SetDelayMode(1)
    (0x001C, 1, 0, 0, 0, 0),  # [4253] SetTiming(1)
    (0x001D, 2000, 20, 0, 0, 0),  # [4255] SetStandby
    (0x001A, 200, 0, 0, 0, 0),  # [4257] SetFirstPulseKiller
    (0x001E, 125, 0, 0, 0, 0),  # [4259] SetPwmHalfPeriod
    (0x0006, 125, 0, 0, 0, 0),  # [4261] SetPwmPulseWidth
    (0x0033, 0, 0, 0, 0, 0),  # [4263] Fiber_SetMo(0); [4265] is a GetVersion(0) poll
    (0x002E, 4091, 1, 409, 100, 0),  # [4267] SetFpkParam2
    (0x0032, 0, 99, 1000, 25, 0),  # [4269] SetFlyRes
    (0x0021, 0, 0, 0, 0, 0),  # [4271] WritePort(0)
    (0x003A, 0, 0, 0, 0, 0),  # [4273] EnableZ
    (0x0022, 2047, 0, 0, 0, 0),  # [4275] WriteAnalogPort1(0x7FF)
    (0x003A, 0, 0, 0, 0, 0),  # [4277] EnableZ
)
# EZCAD2's start-up on this B4 (the commissioning recording of 2026-11-17, read in step
# A12: the start at 22:00:19 and again at 22:28:35, polls left out). Where it differs from
# BLOBS init, the B4 wins: the dialect speaks to this machine.
B4_RESET = (
    (0x0003, 0, 0, 0, 0, 0),  # EzcadReset, as BLOBS init[16]
    (0x0040, 1, 0, 0, 0, 0),  # Reset(1): not in BLOBS
)
B4_SETUP = (
    (0x0004, 0, 0, 0, 0, 0),  # EnableLaser
    (0x0016, 0, 0, 0, 0, 0),  # SetControlMode(0)
    (0x001B, 1, 0, 0, 0, 0),  # SetLaserMode(1)
    (0x0017, 1, 0, 0, 0, 0),  # SetDelayMode(1)
    (0x001C, 1, 0, 0, 0, 0),  # SetTiming(1)
    (0x001D, 2000, 20, 1, 0, 0),  # SetStandby: BLOBS has 0 for the third word
    (0x001A, 200, 0, 0, 0, 0),  # SetFirstPulseKiller
    (0x001E, 50, 0, 0, 0, 0),  # SetPwmHalfPeriod: BLOBS 125
    (0x0006, 50, 0, 0, 0, 0),  # SetPwmPulseWidth: BLOBS 125
    (0x0033, 0, 0, 0, 0, 0),  # Fiber_SetMo(0), then a GetVersion poll
    (0x002E, 4091, 1, 409, 100, 0),  # SetFpkParam2
    (0x0032, 0, 131, 1000, 25, 0),  # SetFlyRes: BLOBS 99
    (0x0021, 0, 0, 0, 0, 0),  # WritePort(0)
    (0x003A, 0, 0, 0, 0, 0),  # EnableZ
    (0x0031, 4, 0, 0, 0, 0),  # InputPort(4): BLOBS has WriteAnalogPort1(0x7FF) here
    (0x0031, 1, 0, 0, 0, 0),  # InputPort(1)
    (0x003A, 0, 0, 0, 0, 0),  # EnableZ
)

# The first eight correction lines, BLOBS init[20] to init[27]: (dx, dy, flag), the flag 0
# for the first line and 1 after it. No IN follows any of them.
EZCAD2_FIRST_COR_LINES = (
    (0, 0, 0),
    (0, 32870, 1),
    (0, 32968, 1),
    (0, 33064, 1),
    (0, 33156, 1),
    (0, 33245, 1),
    (0, 33331, 1),
    (0, 33413, 1),
)

# Replies the board gave, with the status word last.
REPLY_SERIAL = (0, 0x0007, 0x0006, 0x0220)  # BLOBS init[1]
REPLY_VERSION = (0, 0x4C02, 0x0009, 0x0220)  # BLOBS init[3]
REPLY_STMO_AP = (0, 0x0241, 0x0000, 0x0220)  # BLOBS init[7]
REPLY_READ_PORT = (0, 0xFFFA, 0x0000, 0x0220)  # BLOBS init[4280]
REPLY_POSITION = (0, 0x8000, 0x8000, 0x0220)  # BLOBS mark_prefix[9]
REPLY_MARK_TIME_CAP = (0, 0x5872, 0x0000, 0x0220)  # CAP #3937: the three ovals took 226.42 ms
REPLY_MARK_TIME_BLOBS = (0, 0xD898, 0x0002, 0x0220)  # BLOBS mark_suffix[5]: 0x2D898 counts
STATUS_AFTER_COMMIT = 0x0200  # BLOBS start[360]: SetEndOfList's reply, READY clear
STATUS_AFTER_EXECUTE = 0x0206  # BLOBS end[26] and quit[154]: ExecuteList's reply, BUSY

# The red-light preview, BLOBS start. Single commands, polls left out.
EZCAD2_PREVIEW_START = (
    (0x0021, 0x0100, 0, 0, 0, 0),  # [44] WritePort: the red pointer, output bit 8
    (0x0012, 0, 0, 0, 0, 0),  # [48] ResetList
    (0x000C, 0, 0, 0, 0, 0),  # [50] GetPositionXY
    (0x000D, 32769, 32769, 0, 0, 0),  # [52] GotoXY
    PACKET,  # [358]
    (0x0019, 0, 0, 0, 0, 0),  # [359] SetEndOfList
    PACKET,  # [671]
    (0x0019, 0, 0, 0, 0, 0),  # [672] SetEndOfList
    (0x0005, 0, 0, 0, 0, 0),  # [674] ExecuteList, with the list already running on
    PACKET,  # [992]; BLOBS run[2] and run[3] carry on the same way, and no packet holds
    (0x0019, 0, 0, 0, 0, 0),  # [993]  padding: the preview list never ends by itself
)
# The head of the preview list, BLOBS start[358] records 0 to 6; only jumps follow.
EZCAD2_PREVIEW_HEAD = (
    (0x8051, 0, 0, 0, 0, 0),  # listReadyMark
    (0x8006, 1526, 0, 0, 0, 0),  # listJumpSpeed
    (0x800C, 1526, 0, 0, 0, 0),  # listMarkSpeed
    (0x8007, 0, 0, 0, 0, 0),  # listLaserOnDelay
    (0x8008, 0, 0, 0, 0, 0),  # listLaserOffDelay
    (0x800F, 0, 0, 0, 0, 0),  # listPolygonDelay
    (0x800D, 0, 0, 0, 0, 0),  # listJumpDelay
)
# The rectangle the red dot traced, BLOBS start[358] records 7 to 11: the start, then the
# three other corners and back to the start. Each later loop begins with a jump of length 0
# to the start (record 12).
EZCAD2_PREVIEW_CORNERS = ((36809, 22975), (36809, 30580), (39835, 30580), (39835, 22975))

# Ending the preview, BLOBS end. StopExecute's own reply already shows BUSY clear ([9]).
EZCAD2_PREVIEW_END = (
    (0x001F, 0, 0, 0, 0, 0),  # [8] StopExecute
    (0x0021, 0x0100, 0, 0, 0, 0),  # [10] WritePort: the red pointer stays on
    (0x0012, 0, 0, 0, 0, 0),  # [14] ResetList
    (0x000C, 0, 0, 0, 0, 0),  # [16] GetPositionXY: (0x9B9B, 0x6616), mid-edge of the rectangle
    (0x000D, 39836, 26135, 0, 0, 0),  # [18] GotoXY
    PACKET,  # [22]
    (0x0019, 39836, 26135, 0, 0, 0),  # [23] SetEndOfList, with stale words
    (0x0005, 0, 0, 0, 0, 0),  # [25] ExecuteList
    (0x0016, 1, 0, 0, 0, 0),  # [27] SetControlMode(1)
)
EZCAD2_PREVIEW_END_LIST = (  # BLOBS end[22], then 252 records of padding
    (0x8051, 0, 0, 0, 0, 0),  # listReadyMark
    (0x8006, 1526, 0, 0, 0, 0),  # listJumpSpeed
    (0x800D, 8, 0, 0, 0, 0),  # listJumpDelay
    (0x8001, 0x8000, 0x8000, 0, 9692, 0),  # listJumpTo the centre, from (39836, 26135)
)

# Quitting, BLOBS quit. Nothing was running.
EZCAD2_QUIT = (
    (0x0012, 0, 0, 0, 0, 0),  # [142] ResetList
    (0x000C, 0, 0, 0, 0, 0),  # [144] GetPositionXY: (0x8000, 0x8000)
    (0x000D, 32769, 32769, 0, 0, 0),  # [146] GotoXY
    PACKET,  # [150]
    (0x0019, 32769, 32769, 0, 0, 0),  # [151] SetEndOfList
    (0x0005, 0, 0, 0, 0, 0),  # [153] ExecuteList
    (0x0016, 1, 0, 0, 0, 0),  # [155] SetControlMode(1)
    (0x0021, 0, 0, 0, 0, 0),  # [159] WritePort(0)
    (0x0033, 0, 0, 0, 0, 0),  # [161] Fiber_SetMo(0)
)
EZCAD2_QUIT_LIST = (  # BLOBS quit[150], then 252 records of padding
    (0x8051, 0, 0, 0, 0, 0),  # listReadyMark
    (0x8006, 508, 0, 0, 0, 0),  # listJumpSpeed
    (0x800D, 1, 0, 0, 0, 0),  # listJumpDelay
    (0x8001, 0x8000, 0x8000, 0, 1, 0),  # listJumpTo the centre, from (32769, 32769)
)

# Marking the three ovals, CAP. Single commands, polls left out.
EZCAD2_MARK_BEFORE = (
    (0x0034, 0, 0, 0, 0, 0),  # #1648 Fiber_GetStMO_AP (also BLOBS mark_prefix[2])
    (0x0012, 0, 0, 0, 0, 0),  # #1652 ResetList
    (0x000C, 0, 0, 0, 0, 0),  # #1654 GetPositionXY
    (0x000D, 32769, 32769, 0, 0, 0),  # #1656 GotoXY
    PACKET,  # #1660
    (0x0019, 32769, 32769, 0, 0, 0),  # #1661 SetEndOfList; then READY is awaited
    PACKET,  # #1667
    (0x0019, 32769, 32769, 0, 0, 0),  # #1668 SetEndOfList
    (0x0005, 0, 0, 0, 0, 0),  # #1670 ExecuteList: its reply shows BUSY
    (0x0016, 1, 0, 0, 0, 0),  # #1672 SetControlMode(1)
)
EZCAD2_MARK_AFTER = (  # once a poll shows BUSY clear (#3931)
    (0x0021, 0, 0, 0, 0, 0),  # #3932 WritePort(0)
    (0x0033, 0, 0, 0, 0, 0),  # #3934 Fiber_SetMo(0)
    (0x0041, 3, 0, 0, 0, 0),  # #3936 GetMarkTime(3), asked again at #3938
)

# The mark list, CAP #1660 records 0 to 8: the parameter block.
EZCAD2_MARK_HEAD = (
    (0x8051, 0, 0, 0, 0, 0),  # listReadyMark
    (0x801B, 1000, 0, 0, 0, 0),  # listQSwitchPeriod: 20 kHz in 50 ns
    (0x8012, 2047, 0, 0, 0, 0),  # listMarkCurrent: 0x7FF
    (0x8006, 1017, 0, 0, 0, 0),  # listJumpSpeed
    (0x800C, 254, 0, 0, 0, 0),  # listMarkSpeed
    (0x8007, 100, 0x8000, 0, 0, 0),  # listLaserOnDelay: 100 us, negative
    (0x8008, 100, 0, 0, 0, 0),  # listLaserOffDelay: 100 us
    (0x800F, 10, 0, 0, 0, 0),  # listPolygonDelay: 100 us in tens of us
    (0x800D, 8, 0, 0, 0, 0),  # listJumpDelay
)
# Each oval: the jump to its start (position words, distance word), then each mark as
# (position 1, position 2, distance word). Around every oval EZCAD2 wrote, in this order:
# the jump, listFiberOpenMO(1), listDelayTime(800), the marks, listDelayTime(30),
# listFiberOpenMO(0) (CAP #1660 records 9 to 62, 63 to 195, 196 to 255 and #1667 records
# 0 to 72). The angle word of each mark is left out of this data: EZCAD2 gives the turn at
# the vertex (2674 on the first oval, 855 to 1343 on the others, 0 on an oval's first
# mark); the contract sends 0 there on purpose ("Third word 0").
OVAL_STARTS = ((36525, 34755, 4249), (36525, 38731, 3976), (35773, 42707, 4046))
# fmt: off
OVAL_1 = (
    (36509, 35010, 254), (36463, 35260, 254), (36388, 35501, 253), (36283, 35731, 252),
    (36152, 35944, 250), (35996, 36138, 248), (35818, 36310, 246), (35620, 36455, 245),
    (35407, 36573, 243), (35181, 36661, 242), (34946, 36718, 241), (34706, 36742, 241),
    (34466, 36734, 241), (34228, 36693, 241), (33997, 36621, 241), (33777, 36518, 242),
    (33571, 36386, 244), (33383, 36227, 246), (33216, 36044, 247), (33072, 35840, 249),
    (32954, 35618, 251), (32863, 35382, 252), (32802, 35135, 253), (32771, 34883, 254),
    (32771, 34628, 255), (32802, 34375, 254), (32863, 34129, 253), (32954, 33893, 252),
    (33072, 33671, 251), (33216, 33467, 249), (33383, 33284, 247), (33571, 33125, 246),
    (33777, 32993, 244), (33997, 32890, 242), (34228, 32817, 241), (34466, 32777, 241),
    (34706, 32769, 241), (34946, 32793, 241), (35181, 32850, 241), (35407, 32938, 242),
    (35620, 33055, 243), (35818, 33201, 245), (35996, 33372, 246), (36152, 33566, 248),
    (36283, 33780, 250), (36388, 34009, 252), (36463, 34251, 253), (36509, 34501, 254),
    (36525, 34755, 254),
)
OVAL_2 = (
    (36522, 38812, 81), (36515, 38893, 80), (36503, 38972, 79), (36486, 39049, 79),
    (36465, 39126, 79), (36440, 39201, 79), (36410, 39275, 79), (36376, 39347, 79),
    (36338, 39417, 79), (36296, 39486, 80), (36251, 39552, 81), (36202, 39617, 81),
    (36149, 39679, 81), (36093, 39740, 82), (36034, 39797, 82), (35971, 39853, 82),
    (35906, 39906, 83), (35837, 39956, 84), (35766, 40003, 85), (35693, 40048, 86),
    (35616, 40089, 86), (35538, 40128, 88), (35457, 40163, 88), (35374, 40195, 88),
    (35288, 40224, 89), (35201, 40249, 90), (35113, 40271, 91), (35022, 40289, 91),
    (34930, 40303, 93), (34837, 40313, 93), (34742, 40319, 95), (34646, 40322, 96),
    (34550, 40319, 96), (34456, 40313, 95), (34362, 40303, 93), (34270, 40289, 93),
    (34180, 40271, 91), (34091, 40249, 91), (34004, 40224, 90), (33919, 40195, 89),
    (33836, 40163, 88), (33755, 40128, 88), (33676, 40089, 88), (33600, 40048, 86),
    (33526, 40003, 86), (33455, 39956, 85), (33387, 39906, 84), (33321, 39853, 83),
    (33259, 39797, 82), (33199, 39740, 82), (33143, 39679, 82), (33091, 39617, 81),
    (33042, 39552, 81), (32996, 39486, 81), (32954, 39417, 80), (32916, 39347, 79),
    (32883, 39275, 79), (32853, 39201, 79), (32827, 39126, 79), (32806, 39049, 79),
    (32789, 38972, 79), (32777, 38893, 79), (32770, 38812, 80), (32768, 38731, 81),
    (32770, 38650, 81), (32777, 38570, 80), (32789, 38491, 79), (32806, 38413, 79),
    (32827, 38336, 79), (32853, 38261, 79), (32883, 38187, 79), (32916, 38115, 79),
    (32954, 38045, 79), (32996, 37977, 80), (33042, 37910, 81), (33091, 37845, 81),
    (33143, 37783, 81), (33199, 37723, 82), (33259, 37665, 82), (33321, 37610, 82),
    (33387, 37557, 83), (33455, 37507, 84), (33526, 37459, 85), (33600, 37415, 86),
    (33676, 37373, 86), (33755, 37334, 88), (33836, 37299, 88), (33919, 37267, 88),
    (34004, 37238, 89), (34091, 37213, 90), (34180, 37191, 91), (34270, 37173, 91),
    (34362, 37159, 93), (34456, 37149, 93), (34550, 37143, 95), (34646, 37141, 96),
    (34742, 37143, 96), (34837, 37149, 95), (34930, 37159, 93), (35022, 37173, 93),
    (35113, 37191, 91), (35201, 37213, 91), (35288, 37238, 90), (35374, 37267, 89),
    (35457, 37299, 88), (35538, 37334, 88), (35616, 37373, 88), (35693, 37415, 86),
    (35766, 37459, 86), (35837, 37507, 85), (35906, 37557, 84), (35971, 37610, 83),
    (36034, 37665, 82), (36093, 37723, 82), (36149, 37783, 82), (36202, 37845, 81),
    (36251, 37910, 81), (36296, 37977, 81), (36338, 38045, 80), (36376, 38115, 79),
    (36410, 38187, 79), (36440, 38261, 79), (36465, 38336, 79), (36486, 38413, 79),
    (36503, 38491, 79), (36515, 38570, 79), (36522, 38650, 80), (36525, 38731, 81),
)
OVAL_3 = (
    (35771, 42808, 101), (35766, 42909, 100), (35756, 43007, 99), (35743, 43105, 97),
    (35726, 43201, 97), (35705, 43295, 96), (35681, 43387, 95), (35654, 43477, 93),
    (35624, 43565, 92), (35591, 43650, 92), (35554, 43733, 90), (35515, 43814, 89),
    (35473, 43892, 88), (35428, 43967, 87), (35380, 44040, 85), (35330, 44109, 85),
    (35278, 44175, 84), (35223, 44238, 83), (35167, 44297, 82), (35108, 44353, 81),
    (35047, 44405, 80), (34984, 44453, 79), (34919, 44497, 78), (34852, 44537, 77),
    (34784, 44573, 76), (34715, 44605, 76), (34644, 44632, 75), (34571, 44654, 75),
    (34498, 44672, 76), (34423, 44685, 76), (34347, 44692, 76), (34270, 44695, 77),
    (34194, 44692, 77), (34118, 44685, 76), (34043, 44672, 76), (33970, 44654, 76),
    (33897, 44632, 75), (33826, 44605, 75), (33757, 44573, 76), (33689, 44537, 76),
    (33622, 44497, 77), (33557, 44453, 78), (33494, 44405, 79), (33433, 44353, 80),
    (33374, 44297, 81), (33317, 44238, 82), (33263, 44175, 83), (33210, 44109, 84),
    (33160, 44040, 85), (33113, 43967, 85), (33068, 43892, 87), (33026, 43814, 88),
    (32987, 43733, 89), (32950, 43650, 90), (32917, 43565, 92), (32887, 43477, 92),
    (32860, 43387, 93), (32836, 43295, 95), (32815, 43201, 96), (32798, 43105, 97),
    (32785, 43007, 97), (32775, 42909, 99), (32769, 42808, 100), (32768, 42707, 101),
    (32769, 42606, 101), (32775, 42505, 100), (32785, 42406, 99), (32798, 42309, 97),
    (32815, 42213, 97), (32836, 42119, 96), (32860, 42027, 95), (32887, 41937, 93),
    (32917, 41849, 92), (32950, 41764, 92), (32987, 41680, 90), (33026, 41600, 89),
    (33068, 41522, 88), (33113, 41447, 87), (33160, 41374, 85), (33210, 41305, 85),
    (33263, 41239, 84), (33317, 41176, 83), (33374, 41117, 82), (33433, 41061, 81),
    (33494, 41009, 80), (33557, 40961, 79), (33622, 40917, 78), (33689, 40877, 77),
    (33757, 40841, 76), (33826, 40809, 76), (33897, 40782, 75), (33970, 40760, 75),
    (34043, 40742, 76), (34118, 40729, 76), (34194, 40722, 76), (34270, 40719, 77),
    (34347, 40722, 77), (34423, 40729, 76), (34498, 40742, 76), (34571, 40760, 76),
    (34644, 40782, 75), (34715, 40809, 75), (34784, 40841, 76), (34852, 40877, 76),
    (34919, 40917, 77), (34984, 40961, 78), (35047, 41009, 79), (35108, 41061, 80),
    (35167, 41117, 81), (35223, 41176, 82), (35278, 41239, 83), (35330, 41305, 84),
    (35380, 41374, 85), (35428, 41447, 85), (35473, 41522, 87), (35515, 41600, 88),
    (35554, 41680, 89), (35591, 41764, 90), (35624, 41849, 92), (35654, 41937, 92),
    (35681, 42027, 93), (35705, 42119, 95), (35726, 42213, 96), (35743, 42309, 97),
    (35756, 42406, 97), (35766, 42505, 99), (35771, 42606, 100), (35773, 42707, 101),
)
# fmt: on
OVALS = (OVAL_1, OVAL_2, OVAL_3)
# After the last oval, CAP #1667 record 73, then 182 records of padding (0x8002).
EZCAD2_JUMP_HOME = (0x8001, 0x8000, 0x8000, 0, 10383, 0)
EZCAD2_PADDING = 182


def ezcad2_ovals_list() -> list[tuple[int, ...]]:
    """EZCAD2's whole mark list for the three ovals, records in order, padding left out,
    with every angle word 0."""
    commands = list(EZCAD2_MARK_HEAD)
    for (x, y, distance), marks in zip(OVAL_STARTS, OVALS, strict=True):
        commands.append((0x8001, x, y, 0, distance, 0))
        commands += [(0x8021, 1, 0, 0, 0, 0), (0x8004, 800, 0, 0, 0, 0)]
        commands += [(0x8005, mx, my, 0, md, 0) for mx, my, md in marks]
        commands += [(0x8004, 30, 0, 0, 0, 0), (0x8021, 0, 0, 0, 0, 0)]
    commands.append(EZCAD2_JUMP_HOME)
    return commands


# ---------------------------------------------------------------------------- helpers


def mm(word: tuple[int, int]) -> tuple[float, float]:
    """A recorded position as a FIELD point in mm, at 1000 units per mm."""
    return ((word[0] - CENTRE) / 1000, (word[1] - CENTRE) / 1000)


def make_plan(paths, preview=EZCAD2_PREVIEW_CORNERS, params=PEN) -> CompiledPlan:
    """A one-pass plan whose paths and preview are given as position words."""
    marks = tuple(MarkPath(tuple(mm(word) for word in path)) for path in paths)
    return CompiledPlan(
        job_id="ovals",
        attempt=1,
        material="gold",
        passes=(PlanPass("pen 0", params, marks),),
        preview=tuple(mm(word) for word in preview),
        bounds_mm=(-1.0, -1.0, 12.0, 12.0),
        mark_length_mm=0.0,
        jump_length_mm=0.0,
        est_seconds=0.0,
        digest="0e" * 32,
    )


OVALS_PLAN = make_plan(
    [
        (start[:2], *(mark[:2] for mark in marks))
        for start, marks in zip(OVAL_STARTS, OVALS, strict=True)
    ]
)


def real_commands(packets) -> list[tuple[int, ...]]:
    """The commands of one list, packets in order, as six words, with the padding at its end
    cut off (padding anywhere else fails the test)."""
    commands = [(opcode, *params) for packet in packets for opcode, params in iter_packet(packet)]
    real = [command for command in commands if command[0] != 0x8002]
    assert commands[: len(real)] == real, "padding may only come at the end of a list"
    return real


def moves_as_positions(commands) -> list[tuple[int, ...]]:
    """The commands with each jump and mark cut to (opcode, position 1, position 2)."""
    return [c[:3] if c[0] in (0x8001, 0x8005) else c for c in commands]


def received(sim: SimLmc, start: int = 0) -> list:
    """What the board received from record ``start`` on: single commands as six words,
    list packets as ``PACKET``, SafeLink's ``ReadPort`` polls left out."""
    out = []
    for record in sim.records[start:]:
        if record.kind == "list":
            out.append(PACKET)
        elif record.opcode != 0x0025:
            out.append((record.opcode, *record.data))
    return out


def packets_received(sim: SimLmc, start: int = 0) -> list[bytes]:
    return [record.data for record in sim.records[start:] if record.kind == "list"]


class Station:
    """SafeLink in the ezcad dialect on the simulated controller, on virtual time."""

    def __init__(self, settings=SETTINGS, plan=OVALS_PLAN, cor=None) -> None:
        self.clock = SimClock()
        self.sim = SimLmc(self.clock)
        self.plan = plan
        self.link = SafeLink(
            self.sim,
            settings,
            FIELD,
            cor=cor,
            redeem=lambda permit, digest, now: True,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )
        self.mark = compiler.compile_mark(plan, FIELD, settings)
        self.preview = compiler.compile_preview(plan, FIELD, settings, seconds=0.1)

    def ready(self) -> Station:
        self.link.open()
        self.link.prepare(self.mark, self.preview, self.plan, LIMITS)
        return self

    def engrave(self) -> None:
        # The foot has lifted after the completed hold (the owner's decision of 2026-11-16:
        # the start's own pedal reading must show the pedal released; it read pressed).
        self.sim.set_input(PEDAL, 1)
        permit = Permit(job_digest=self.mark.digest, issued_at=self.clock.now(), nonce="n")
        self.link.start_engrave(permit)

    def pump(self, seconds: float, step: float = 0.001) -> None:
        end = self.clock.now() + seconds
        while self.clock.now() < end:
            self.link.pump()
            self.clock.sleep(step)

    def finish(self, limit_s: float = 5.0) -> None:
        end = self.clock.now() + limit_s
        while not self.link.pump().finished:
            assert self.clock.now() < end, "the mark job did not finish"
            self.clock.sleep(0.001)

    def wait(self, seconds: float) -> None:
        """Let virtual time pass without calling the link."""
        for _ in range(round(seconds / 0.001)):
            self.clock.sleep(0.001)


class RecordedBoard:
    """A transport that answers each single command with the reply EZCAD2's board gave to
    that command in the recordings, and keeps what it was sent. No list runs on it."""

    def __init__(self, mark_time: tuple[int, int, int, int] = REPLY_MARK_TIME_BLOBS) -> None:
        self.replies = {
            0x0009: REPLY_SERIAL,  # GetSerialNo
            0x0007: REPLY_VERSION,  # GetVersion
            0x0034: REPLY_STMO_AP,  # Fiber_GetStMO_AP
            0x0025: REPLY_READ_PORT,  # ReadPort
            0x000C: REPLY_POSITION,  # GetPositionXY
            0x0041: mark_time,  # GetMarkTime
        }
        self.status = {0x0019: STATUS_AFTER_COMMIT, 0x0005: STATUS_AFTER_EXECUTE}
        self.is_open = False
        self.sent: list[bytes] = []
        self._data = (0, 0)
        self._waiting: list[bytes] = []

    def open(self) -> None:
        self.is_open = True

    def close(self) -> None:
        self.is_open = False

    def write(self, data: bytes) -> None:
        self.sent.append(data)
        if len(data) == LIST_BYTES:
            return  # a list packet gets no reply
        opcode, _ = decode_command(data)
        if opcode == 0x0010:
            return  # nor does a correction line (WriteCorLine)
        reply = self.replies.get(opcode)
        if reply is not None:
            self._data = reply[1:3]
        else:  # a command with no data repeats the last query's data words
            reply = (0, *self._data, self.status.get(opcode, 0x0220))
        self._waiting.append(struct.pack("<4H", *reply))

    def read(self) -> bytes:
        return self._waiting.pop(0)


def open_on_recorded_board(
    settings=SETTINGS, mark_time=REPLY_MARK_TIME_BLOBS
) -> tuple[RecordedBoard, SafeLink]:
    board = RecordedBoard(mark_time)
    clock = SimClock()
    link = SafeLink(
        board,
        settings,
        FIELD,
        cor=None,
        redeem=lambda permit, digest, now: True,
        clock=clock.now,
        sleep=clock.sleep,
    )
    link.open()
    return board, link


# ======================================================================== conversions


@pytest.mark.parametrize(
    ("mm_s", "recorded"),
    [
        (2000, 1017),  # CAP #1660 record 3: jump speed
        (500, 254),  # CAP #1660 record 4: mark speed
        (3000, 1526),  # BLOBS start[358] records 1 and 2: the red light's speed
    ],
)
def test_speed_counts_of_the_recording_within_one_count(mm_s, recorded):
    # The scale is Balor's notes' 397.5 units per mm (a 10 mm square is 3,975 units on the
    # second position word). EZCAD2 cuts: floor(mm_s * 397.5 * 1.28 / 1000) gives every
    # recorded count exactly (1017.6 -> 1017). The contract rounds (1018) and asks for
    # agreement within one count. Since ruling 7 of 2026-11-16 the dialect cuts as EZCAD2
    # does, so the counts are the recorded ones exactly, which is more than the name asks.
    assert dialect.speed_count(mm_s, 397.5, 1.28) == recorded


def test_power_frequency_and_delays_of_the_recorded_pen():
    # CAP #1660: 50 % went out as 2047 (EZCAD2 cuts 2047.5; the contract rounds it to 2048,
    # within one count), 20 kHz as 1000, the on delay -100 us as 100 with 0x8000, the off
    # delay as 100, the polygon delay 100 us as 10, the open-MO wait 8 ms as 800 and the end
    # delay 300 us as 30 (records 11 and 61).
    assert abs(dialect.power_word(50) - 2047) <= 1
    assert dialect.qswitch_period(20) == 1000
    assert dialect.laser_on_delay_words(-100) == (100, 0x8000)
    assert dialect.laser_off_delay_word(100) == 100
    assert dialect.polygon_delay_words(100, "ezcad") == (10,)
    assert dialect.open_mo_delay_count(8.0) == 800
    assert dialect.end_delay_count(300) == 30
    assert dialect.jump_delay_word(8) == 8


@pytest.mark.parametrize(
    ("start", "to", "recorded"),
    [
        ((39836, 26135), (0x8000, 0x8000), 9692),  # BLOBS end[22] record 3: 9692.95, cut
        ((32769, 32769), (0x8000, 0x8000), 1),  # BLOBS quit[150] record 3
        ((35773, 42707), (0x8000, 0x8000), 10383),  # CAP #1667 record 73
        ((36525, 38731), (35773, 42707), 4046),  # CAP #1660 record 196
        ((36525, 34755), (36525, 38731), 3976),  # CAP #1660 record 63
    ],
)
def test_jump_distance_word_is_ezcad2s_from_where_ezcad2_put_the_beam(start, to, recorded):
    # A jump's distance is measured from where EZCAD2 had just put the beam with GotoXY, and
    # cut to whole units, as ours is.
    assert dialect.jump(to, start) == (0x8001, *to, 0, recorded)


def test_mark_time_reply_is_read_low_word_then_high_word():
    # CAP #3937: 0x5872 counts of 10 us = 226.42 ms, the three ovals. BLOBS mark_suffix[5]:
    # low word 0xD898, high word 0x0002, 0x2D898 = 186,520 counts = 1.8652 s.
    _, link = open_on_recorded_board(mark_time=REPLY_MARK_TIME_CAP)
    assert link.last_mark_time_s() == pytest.approx(0.22642)
    _, link = open_on_recorded_board(mark_time=REPLY_MARK_TIME_BLOBS)
    assert link.last_mark_time_s() == pytest.approx(1.86520)


def test_identify_reads_the_recorded_board_and_accepts_its_serial():
    # BLOBS init[1] and init[3]. The configured serial is compared on words 0 to 2; word 3
    # is the status word.
    settings = replace(SETTINGS, board_serial=(0, 0x0007, 0x0006, 0))
    board = RecordedBoard()
    clock = SimClock()
    link = SafeLink(
        board,
        settings,
        FIELD,
        cor=None,
        redeem=lambda permit, digest, now: True,
        clock=clock.now,
        sleep=clock.sleep,
    )
    found = link.open()
    # After the four commands of the safe state.
    assert board.sent[4:6] == [
        bytes.fromhex("0900" + "00" * 10),
        bytes.fromhex("07000100" + "00" * 8),
    ]
    assert found.serial_words == REPLY_SERIAL
    assert found.version_words == REPLY_VERSION
    assert link.mode is LinkMode.IDLE


@pytest.mark.parametrize(
    ("status", "ready", "busy"),
    [
        (0x0220, True, False),  # idle: BLOBS init[1] and everywhere
        (0x0200, False, False),  # a packet being taken in: BLOBS start[360]
        (0x0204, False, True),  # ExecuteList's reply: BLOBS start[675]
        (0x0224, True, True),  # a list running: BLOBS start[679]
        (0x0206, False, True),  # ExecuteList's reply with bit 1 set: BLOBS end[26]
    ],
)
def test_status_words_of_the_recording_read_as_the_board_meant_them(status, ready, busy):
    board, link = open_on_recorded_board()
    board.replies[0x0025] = (0, 0xFFFA, 0, status)  # ReadPort
    sample = link.poll()
    assert (sample.inputs, sample.ready, sample.busy) == (0xFFFA, ready, busy)


# ===================================================================== start-up (init)


def test_open_is_ezcad2s_start_up():
    """SafeLink's open() against EZCAD2's start-up: BLOBS init, with this B4's own reset
    and setup (A12), which the dialect follows where the two boards differ.

    Intended differences, from the contract: the safe state (StopExecute, Fiber_SetMo(0),
    WritePort(0)) is sent first, with the oscillator-off also in front of StopExecute (R2);
    identify is GetSerialNo and GetVersion(1) once; the harmless list follows the start-up;
    the B4's board reads at program start (0x0069, 0x0066, a second endpoint) are left out.
    Judged harmless, not in the contract: EZCAD2 asks who the board is twice and asks
    GetSerialNo again before Fiber_GetStMO_AP (pure queries), also on the B4.
    """
    station = Station()
    station.link.open()
    sent = received(station.sim)
    safe_state = [
        (0x0033, 0, 0, 0, 0, 0),  # Fiber_SetMo(0), first (R2)
        (0x001F, 0, 0, 0, 0, 0),  # StopExecute
        (0x0033, 0, 0, 0, 0, 0),  # Fiber_SetMo(0)
        (0x0021, 0, 0, 0, 0, 0),  # WritePort(0)
    ]
    identify = [EZCAD2_IDENTIFY[0], EZCAD2_IDENTIFY[1]]
    no_table = [(0x0015, 0, 0, 0, 0, 0)]  # no table configured: WriteCorTable(0)
    harmless = [(0x0012, 0, 0, 0, 0, 0), PACKET, (0x0019, 0, 0, 0, 0, 0), (0x0005, 0, 0, 0, 0, 0)]
    assert sent == [
        *safe_state,
        *identify,
        EZCAD2_IDENTIFY[3],  # Fiber_GetStMO_AP before the reset, as recorded
        *B4_RESET,
        *no_table,
        *B4_SETUP,
        *harmless,
    ]


def test_open_writes_the_correction_table_as_ezcad2_did():
    # BLOBS init[18] to init[4244]: WriteCorTable(1), then 4,225 lines, the first eight
    # being EZCAD2_FIRST_COR_LINES. A table that starts with the recorded entries must go out
    # word for word, and no reply may be read for a line (the simulator has none to give).
    first = [(dx, dy) for dx, dy, _ in EZCAD2_FIRST_COR_LINES]
    rest = [(index % 300, 0x8000 + index % 200) for index in range(4225 - len(first))]
    table = CorTable(entries=(*first, *rest), units_per_mm=1000.0, layout="float", sha256="0" * 64)
    station = Station(cor=table)
    station.link.open()
    sent = received(station.sim)
    begin = sent.index(EZCAD2_RESET_AND_TABLE[1])
    assert sent[begin - 2 : begin] == list(B4_RESET)
    lines = sent[begin + 1 : begin + 1 + 4225]
    assert [line[0] for line in lines] == [0x0010] * 4225
    assert [line[1:4] for line in lines[:8]] == list(EZCAD2_FIRST_COR_LINES)
    assert [line[3] for line in lines] == [0] + [1] * 4224
    assert sent[begin + 1 + 4225] == B4_SETUP[0] == EZCAD2_SETUP[0]


# ========================================================================= the preview


def test_preview_start_is_ezcad2s_red_light():
    """start_preview() and the first upload against BLOBS start.

    Intended differences, from the contract: no GetPositionXY and GotoXY (GotoXY is a NEVER
    opcode); one self-ending packet run with ExecuteList, where EZCAD2 streams an endless
    list (rule S9). Shared, and checked on both: every packet is followed at once by
    SetEndOfList(0), and ExecuteList comes straight after a SetEndOfList.
    """
    station = Station().ready()
    start = len(station.sim.records)
    station.link.start_preview()
    station.pump(0.003)
    ours = received(station.sim, start)
    assert ours == [
        EZCAD2_PREVIEW_START[0],  # WritePort(0x0100)
        EZCAD2_PREVIEW_START[1],  # ResetList
        PACKET,
        EZCAD2_PREVIEW_START[5],  # SetEndOfList(0)
        (0x0005, 0, 0, 0, 0, 0),  # ExecuteList
    ]
    for sequence in (ours, list(EZCAD2_PREVIEW_START)):
        for index, step in enumerate(sequence):
            if step == PACKET:
                assert sequence[index + 1][0] == 0x0019
            elif step[0] == 0x0005:
                assert sequence[index - 1][0] == 0x0019
    (packet,) = packets_received(station.sim, start)
    commands = real_commands([packet])
    assert commands[:7] == list(EZCAD2_PREVIEW_HEAD)
    assert {command[0] for command in commands[7:]} == {0x8001}


def test_preview_traces_the_recorded_rectangle_corner_by_corner():
    # Our lists visit the recorded corners in the recorded order, loop after loop. EZCAD2
    # also jumps to the start once more, with length 0, at the start of every loop; ours
    # does not (judged harmless: a jump to where the beam is).
    #
    # Changed 2026-11-19 (owner requirement, and what this B4's own EZCAD2 does in the
    # A12 recording: from the centre to the first corner once, then round the box until the
    # stop). Until then our one list ended with a jump to the centre (R5) and was run again
    # and again, each run's first jump measured from there. Now the first list, the lead-in,
    # ends on the first corner, and every list after it, the loop list, begins and ends
    # there: like EZCAD2's, our red dot never goes back to the centre while it traces.
    # EZCAD2's list never ends; ours are whole lists of about a second each (rule S9).
    station = Station().ready()
    start = len(station.sim.records)
    station.link.start_preview()
    station.pump(0.003)
    (packet,) = packets_received(station.sim, start)
    targets = [command[1:3] for command in real_commands([packet])[7:]]
    loop = [*EZCAD2_PREVIEW_CORNERS[1:], EZCAD2_PREVIEW_CORNERS[0]]
    assert targets[0] == EZCAD2_PREVIEW_CORNERS[0]
    assert targets[-1] == EZCAD2_PREVIEW_CORNERS[0]  # it was the centre until 2026-11-19
    assert (CENTRE, CENTRE) not in targets
    round_the_outline = targets[1:]
    assert len(round_the_outline) >= len(loop)
    assert len(round_the_outline) % len(loop) == 0
    assert round_the_outline == loop * (len(round_the_outline) // len(loop))

    # The lists that follow: the loop list, the same head and the same corners, with no
    # jump from the centre and none to it.
    station.pump(2.5)
    lead_in, *later = packets_received(station.sim, start)
    assert lead_in == packet
    assert len(later) >= 2
    assert len(set(later)) == 1
    commands = real_commands([later[0]])
    assert commands[:7] == list(EZCAD2_PREVIEW_HEAD)
    targets = [command[1:3] for command in commands[7:]]
    assert len(targets) >= len(loop)
    assert targets == loop * (len(targets) // len(loop))
    assert (CENTRE, CENTRE) not in targets


def test_stopping_a_preview_is_ezcad2s_end_with_the_outputs_off():
    """stop() during a preview against BLOBS end.

    Shared: StopExecute, and then a list that jumps home is loaded and run: listReadyMark,
    listJumpSpeed, listJumpDelay, listJumpTo(centre). Intended differences: the oscillator
    is switched off before StopExecute (R2) and again after it; the harmless list follows
    at once (R4); the oscillator and every output are switched off after it, where EZCAD2
    leaves the red pointer on. Judged harmless: no GetPositionXY and GotoXY, no
    SetControlMode(1), zero stale words. The jump's speed and delay are ours (EZCAD2 used
    its preview's). Its distance word is the longest there is (R5), where EZCAD2 said
    9692, the true distance from where the board had told it the beam was.
    """
    station = Station().ready()
    station.link.start_preview()
    station.pump(0.005)
    start = len(station.sim.records)
    station.link.stop("operator")
    sent = received(station.sim, start)
    assert sent[1] == EZCAD2_PREVIEW_END[0]  # StopExecute, after the oscillator-off (R2)
    assert sent == [
        (0x0033, 0, 0, 0, 0, 0),  # Fiber_SetMo(0)
        (0x001F, 0, 0, 0, 0, 0),  # StopExecute
        (0x0033, 0, 0, 0, 0, 0),  # Fiber_SetMo(0)
        (0x0012, 0, 0, 0, 0, 0),  # ResetList
        PACKET,
        (0x0019, 0, 0, 0, 0, 0),  # SetEndOfList
        (0x0005, 0, 0, 0, 0, 0),  # ExecuteList
        (0x0033, 0, 0, 0, 0, 0),  # Fiber_SetMo(0)
        (0x0021, 0, 0, 0, 0, 0),  # WritePort(0)
    ]
    (packet,) = packets_received(station.sim, start)
    ours = real_commands([packet])
    assert [c[0] for c in ours] == [c[0] for c in EZCAD2_PREVIEW_END_LIST]
    assert ours[-1][1:3] == EZCAD2_PREVIEW_END_LIST[-1][1:3]
    assert ours[-1][4] == 0xFFFF  # R5
    assert station.link.mode is LinkMode.IDLE


def test_close_is_ezcad2s_quit_with_the_safe_state_first():
    """close() from IDLE against BLOBS quit.

    Shared: ResetList, a list that jumps home (the same four commands), SetEndOfList,
    ExecuteList, and the outputs and the oscillator off. Intended differences: the exit
    sequence begins with Fiber_SetMo(0), StopExecute, Fiber_SetMo(0) (the contract's safe
    state in the order of R2; its WritePort(0) has given way to the harmless list, R4), and
    the last two are Fiber_SetMo(0) then WritePort(0) where EZCAD2 sends WritePort(0) then
    Fiber_SetMo(0). Judged harmless: no GetPositionXY, GotoXY or SetControlMode(1).
    """
    station = Station().ready()
    start = len(station.sim.records)
    station.link.close()
    assert received(station.sim, start) == [
        (0x0033, 0, 0, 0, 0, 0),  # Fiber_SetMo(0)  the exit sequence begins with the
        (0x001F, 0, 0, 0, 0, 0),  # StopExecute     oscillator-off, the stop and the
        (0x0033, 0, 0, 0, 0, 0),  # Fiber_SetMo(0)  oscillator-off (R2)
        EZCAD2_QUIT[0],  # ResetList
        PACKET,  # EZCAD2_QUIT[3]
        (0x0019, 0, 0, 0, 0, 0),  # EZCAD2_QUIT[4], without its stale words
        EZCAD2_QUIT[5],  # ExecuteList
        EZCAD2_QUIT[8],  # Fiber_SetMo(0)
        EZCAD2_QUIT[7],  # WritePort(0): EZCAD2 sends these two the other way round
    ]
    (packet,) = packets_received(station.sim, start)
    ours = real_commands([packet])
    assert [c[0] for c in ours] == [c[0] for c in EZCAD2_QUIT_LIST]
    assert ours[-1][1:3] == EZCAD2_QUIT_LIST[-1][1:3]


# ========================================================================= the mark job


WAIT_800 = (0x8004, 800, 0, 0, 0, 0)
"""listDelayTime(800): the open-oscillator wait of 8 ms (CAP #1660 record 11; A12)."""


def test_three_ovals_compile_to_one_chunk_with_ezcad2s_parameter_block():
    # Changed 2026-11-18 (H1): the parameter block is still EZCAD2's, word for word, with
    # the open-oscillator wait in front of it, right after listReadyMark, where this B4's
    # EZCAD2 has it (A12); the whole head is still pinned.
    job = compiler.compile_mark(OVALS_PLAN, FIELD, SETTINGS)
    (chunk,) = job.chunks
    assert len(chunk.packets) == 2  # as EZCAD2's: #1660 and #1667
    head = real_commands(chunk.packets)[:10]
    assert head == [EZCAD2_MARK_HEAD[0], WAIT_800, *EZCAD2_MARK_HEAD[1:]]
    assert chunk.marks == sum(len(marks) for marks in OVALS) == 305


def test_three_ovals_mark_ezcad2s_positions_in_order_with_angle_word_0():
    job = compiler.compile_mark(OVALS_PLAN, FIELD, SETTINGS)
    ours = [c for c in real_commands(job.chunks[0].packets) if c[0] == 0x8005]
    theirs = [c for c in ezcad2_ovals_list() if c[0] == 0x8005]
    assert [c[1:3] for c in ours] == [c[1:3] for c in theirs]
    assert {c[3] for c in ours} == {0}  # the contract's "Third word 0"; EZCAD2 sends the turn


def test_three_ovals_mark_distance_words_within_two_of_ezcad2s():
    # EZCAD2 measures lengths on its own unrounded geometry, so its words can be one or two
    # units off the whole-unit length between two rounded positions. Ours are that length.
    job = compiler.compile_mark(OVALS_PLAN, FIELD, SETTINGS)
    ours = [c for c in real_commands(job.chunks[0].packets) if c[0] == 0x8005]
    theirs = [c for c in ezcad2_ovals_list() if c[0] == 0x8005]
    differences = [abs(a[4] - b[4]) for a, b in zip(ours, theirs, strict=True)]
    assert max(differences) <= 2


def opened_first(commands: list[tuple[int, ...]]) -> list[tuple[int, ...]]:
    """EZCAD2's list with its first listFiberOpenMO(1) and the wait after it moved in front
    of the first jump, where every chunk of ours had them from lmc D1 until H1, and where
    the galvoplotter dialect's chunks still have them."""
    on = next(index for index, command in enumerate(commands) if command[:2] == (0x8021, 1))
    jump = next(index for index, command in enumerate(commands) if command[0] == 0x8001)
    assert jump == on - 1  # EZCAD2: the jump to the shape's start, then the oscillator-on
    assert commands[on + 1][0] == 0x8004  # and its wait
    return [*commands[:jump], commands[on], commands[on + 1], commands[jump], *commands[on + 2 :]]


def host_opened(commands: list[tuple[int, ...]]) -> list[tuple[int, ...]]:
    """EZCAD2's list from Balor's board as this B4's EZCAD2 sends a list (H1, owner
    decision of 2026-11-18): every listFiberOpenMO taken out, since the host switches the
    oscillator, and the first open-oscillator wait moved to the head, right after
    listReadyMark (A12). Each part of that is checked to be in the list first."""
    ons = [index for index, command in enumerate(commands) if command[:2] == (0x8021, 1)]
    assert ons, "the list does not open the oscillator in the list"
    wait = ons[0] + 1
    assert commands[wait][0] == 0x8004  # the wait follows its oscillator-on
    assert any(command[:2] == (0x8021, 0) for command in commands)
    rest = [
        command for index, command in enumerate(commands) if index != wait and command[0] != 0x8021
    ]
    assert rest[0] == (0x8051, 0, 0, 0, 0, 0)  # listReadyMark
    return [rest[0], commands[wait], *rest[1:]]


def test_one_oval_alone_is_ezcad2s_structure_around_one_shape():
    # A chunk of one shape: parameter block, jump to the start, listFiberOpenMO(1),
    # listDelayTime(800), the marks, listDelayTime(30), listFiberOpenMO(0), and (last chunk)
    # the jump home, as around the first oval in CAP #1660 records 0 to 62 and #1667 record
    # 73. Jumps and marks are compared by position. Changed by lmc D1: ours opens the
    # oscillator and waits before the jump to the start (``opened_first``).
    #
    # Changed 2026-11-18 (H1): ours holds no listFiberOpenMO and has the wait at its head,
    # as this B4's EZCAD2 sends a list (``host_opened``); every other record is still
    # EZCAD2's, in EZCAD2's order, compared record by record.
    plan = make_plan([(OVAL_STARTS[0][:2], *(mark[:2] for mark in OVAL_1))])
    job = compiler.compile_mark(plan, FIELD, SETTINGS)
    (chunk,) = job.chunks
    around_first_oval = ezcad2_ovals_list()[: 9 + 1 + 2 + len(OVAL_1) + 2]
    theirs = host_opened([*around_first_oval, EZCAD2_JUMP_HOME])
    assert moves_as_positions(real_commands(chunk.packets)) == moves_as_positions(theirs)


def test_between_two_shapes_in_two_chunks_the_list_ends_and_a_new_one_begins():
    """What reaches the board between the end of one oval and the start of the next when
    each oval is a chunk of its own, against EZCAD2's records between two ovals in one list
    (CAP #1660 records 61 to 65: listDelayTime(30), listFiberOpenMO(0), the jump,
    listFiberOpenMO(1), listDelayTime(800)).

    Intended differences, from the contract (rule S9, and "a chunk never relies on what an
    earlier one left behind"): the list ends after listFiberOpenMO(0) and a jump to the
    centre (R5); the host waits for BUSY to clear, asks GetMarkTime(3), sends ResetList and
    the next list, which starts with listReadyMark and the whole parameter block again and
    jumps out from the centre. The oscillator stays off for that whole gap, and every
    distance word is true. Changed by lmc D1: the next list opens the oscillator and waits
    before it jumps out, where EZCAD2 jumps first.

    Changed 2026-11-18 (H1): the first list ends after its end delay with the jump to the
    centre, and holds no oscillator-off; the host's Fiber_SetMo(0) follows once it has
    ended, before GetMarkTime(3) and the next ResetList. The next list begins with
    listReadyMark, the wait and the whole parameter block, and the host's Fiber_SetMo(1)
    goes just before its ExecuteList. The oscillator is still off for the whole gap between
    the two ovals but for the moments of the host's own commands: one off, then one on,
    both the host's, and nothing is marked in between.
    """
    settings = replace(SETTINGS, max_chunk_s=0.12)
    station = Station(settings=settings).ready()
    assert len(station.mark.chunks) == 3
    start = len(station.sim.records)
    station.engrave()
    station.finish()
    first, second = (real_commands(chunk.packets) for chunk in station.mark.chunks[:2])
    assert first[-2] == (0x8004, 30, 0, 0, 0, 0)  # the end delay, and no oscillator-off
    assert first[-1][:3] == (0x8001, CENTRE, CENTRE)  # R5: every chunk ends at the centre
    assert second[:10] == [EZCAD2_MARK_HEAD[0], WAIT_800, *EZCAD2_MARK_HEAD[1:]]  # H1
    assert moves_as_positions(second[10:11]) == [(0x8001, *OVAL_STARTS[1][:2])]
    assert not any(command[0] == 0x8021 for command in [*first, *second])  # H1
    sent = received(station.sim, start)
    after_first = sent.index((0x0005, 0, 0, 0, 0, 0)) + 1  # after the first ExecuteList
    mo_off, get_mark_time, reset_list = (
        (0x0033, 0, 0, 0, 0, 0),
        (0x0041, 3, 0, 0, 0, 0),
        (0x0012, 0, 0, 0, 0, 0),
    )
    assert sent[after_first : after_first + 3] == [mo_off, get_mark_time, reset_list]
    second_execute = sent.index((0x0005, 0, 0, 0, 0, 0), after_first)
    assert sent[second_execute - 1] == (0x0033, 1, 0, 0, 0, 0)  # H1: the host's on
    emissions = station.sim.emissions
    gap_from = emissions[len(OVAL_1) - 1].end_time
    gap_to = emissions[len(OVAL_1)].start_time
    changes = [change for change in station.sim.mo_log if gap_from <= change.time <= gap_to]
    assert [(change.value, change.source) for change in changes] == [(0, "single"), (1, "single")]
    assert len(emissions) == 305
    assert all(emission.mo_on for emission in emissions)
    assert station.sim.flags_of(DISTANCE_WORD) == ()


def as_one_oscillator_cycle(commands: list[tuple[int, ...]]) -> list[tuple[int, ...]]:
    """EZCAD2's list with the oscillator cycles between its shapes taken out (R6): the
    first listFiberOpenMO(1) with its wait and the last listDelayTime(end) with its
    listFiberOpenMO(0) stay; every such pair in between goes."""
    on = [index for index, command in enumerate(commands) if command[:2] == (0x8021, 1)]
    off = [index for index, command in enumerate(commands) if command[:2] == (0x8021, 0)]
    assert all(commands[index + 1][0] == 0x8004 for index in on)  # the wait follows
    assert all(commands[index - 1][0] == 0x8004 for index in off)  # the end delay precedes
    drop = {index + step for index in on[1:] for step in (0, 1)}
    drop |= {index - step for index in off[:-1] for step in (0, 1)}
    return [command for index, command in enumerate(commands) if index not in drop]


def test_three_ovals_list_is_ezcad2s_list():
    """Our compiled list for the three ovals against EZCAD2's (CAP #1660 and #1667),
    record by record, comparing jumps and marks by their positions only.

    EZCAD2 wraps every shape in its own oscillator cycle: after a shape's last mark,
    listDelayTime(end) and listFiberOpenMO(0); before the next shape's first mark,
    listFiberOpenMO(1) and listDelayTime(open MO). Balor's notes show the same around every
    hatch line. A chunk of ours opens the oscillator once and keeps it on across the jumps
    between its shapes.

    This file found that difference (defect EZ-1) when the contract did not name it. The
    designer's ruling 6 of 2026-11-16 names it as intended: one oscillator-on and one
    oscillator-off for each chunk; a chunk is a run of hatch lines, like one shape in
    EZCAD2. (With EZCAD2's wrap every hatch line would cost its own 8 ms wait.) So the
    comparison is with EZCAD2's list less the cycles between its shapes, and, since lmc D1,
    with its one remaining oscillator-on and wait before the first jump
    (``opened_first``); everything else is the same, record by record.

    Changed 2026-11-18 (H1): the one remaining oscillator cycle goes too. The host switches
    the oscillator, as EZCAD2 does on this B4, so ours holds no listFiberOpenMO at all and
    has EZCAD2's one remaining wait at its head (``host_opened``); everything else is still
    EZCAD2's, record by record.
    """
    job = compiler.compile_mark(OVALS_PLAN, FIELD, SETTINGS)
    ours = real_commands(job.chunks[0].packets)
    theirs = ezcad2_ovals_list()
    assert sum(1 for command in theirs if command[:2] == (0x8021, 1)) == 3
    assert not any(command[0] == 0x8021 for command in ours)
    expected = host_opened(as_one_oscillator_cycle(theirs))
    assert moves_as_positions(ours) == moves_as_positions(expected)


def test_each_shape_in_a_chunk_gets_its_own_oscillator_open_and_close():
    """The smallest case of the difference above: two 1 mm lines of one pass, one chunk.
    EZCAD2's pattern around every shape is CAP #1660 records 9 to 11 and 60 to 62: jump,
    listFiberOpenMO(1), listDelayTime(800), the marks, listDelayTime(30),
    listFiberOpenMO(0).

    The name states what EZCAD2 does, and what this test demanded while the difference was
    a defect (EZ-1). Ruling 6 of 2026-11-16 makes it intended: the chunk has that pattern
    once, around both lines, and the oscillator stays on across the jump between them.
    Changed by lmc D1: the oscillator-on and its wait now come before the jump to the
    first line's start.

    Changed 2026-11-18 (H1): the oscillator-on and -off are no longer in the list at all;
    the host sends them, before the chunk runs and after it has ended. The wait stands
    right after listReadyMark, and the end delay is the last thing before the jump home.
    The whole chunk is still pinned, record by record."""
    a = ((0x8000, 0x8000), (0x8000 + 1000, 0x8000))
    b = ((0x8000, 0x8000 + 1000), (0x8000 + 1000, 0x8000 + 1000))
    job = compiler.compile_mark(make_plan([a, b]), FIELD, SETTINGS)
    (chunk,) = job.chunks
    ours = [c[:1] if c[0] in (0x8001, 0x8005) else c[:2] for c in real_commands(chunk.packets)]
    assert ours[:2] == [(0x8051, 0), (0x8004, 800)]  # H1: the wait at the head
    assert ours[2:10] == [command[:2] for command in EZCAD2_MARK_HEAD[1:]]
    assert ours[10:] == [
        (0x8001,),  # the jump to the first line's start
        (0x8005,),
        (0x8001,),  # the jump to the second line, with the oscillator on (R6)
        (0x8005,),
        (0x8004, 30),
        (0x8001,),  # the jump home
    ]


def test_mark_job_is_sent_as_ezcad2_sent_the_three_ovals():
    """start_engrave() and pump() to the end against CAP #1648 to #3939.

    Shared: Fiber_GetStMO_AP, ResetList, each packet then SetEndOfList, ExecuteList after
    the last packet; once BUSY clears, WritePort(0), Fiber_SetMo(0) and GetMarkTime(3).
    Intended differences: WritePort(0) first (the contract's "before the first chunk"); the
    harmless list after the job; and the order after the job (R4): the oscillator-off
    first, then the harmless list written over the mark list at once, the mark time asked
    before that list is run (while it is still the job's), and the outputs off last.
    Judged harmless: no GetPositionXY, GotoXY or SetControlMode(1); SetEndOfList without
    stale words; GetMarkTime asked once.

    Changed 2026-11-18 (H1): the host's Fiber_SetMo(1) goes just before ExecuteList, as
    this B4's EZCAD2 sends it before each list (on Balor's board the list opened the
    oscillator itself). Everything else is demanded as before, in the same order.
    """
    station = Station().ready()
    start = len(station.sim.records)
    station.engrave()
    station.finish()
    sent = received(station.sim, start)
    assert sent == [
        (0x0021, 0, 0, 0, 0, 0),  # WritePort(0): the contract's "before the first chunk"
        EZCAD2_MARK_BEFORE[0],  # Fiber_GetStMO_AP
        EZCAD2_MARK_BEFORE[1],  # ResetList
        PACKET,  # #1660
        (0x0019, 0, 0, 0, 0, 0),  # #1661, without its stale words
        PACKET,  # #1667
        (0x0019, 0, 0, 0, 0, 0),  # #1668, without its stale words
        (0x0033, 1, 0, 0, 0, 0),  # H1: the host's oscillator-on, as on this B4 (A12)
        EZCAD2_MARK_BEFORE[8],  # ExecuteList
        EZCAD2_MARK_AFTER[1],  # Fiber_SetMo(0)
        (0x0012, 0, 0, 0, 0, 0),  # the harmless list: ResetList,
        PACKET,  # its packet,
        (0x0019, 0, 0, 0, 0, 0),  # SetEndOfList
        EZCAD2_MARK_AFTER[2],  # GetMarkTime(3)
        (0x0005, 0, 0, 0, 0, 0),  # the harmless list is run
        EZCAD2_MARK_AFTER[0],  # WritePort(0)
    ]
    after = sent[sent.index(EZCAD2_MARK_BEFORE[8]) + 1 :]
    assert all(command in after for command in EZCAD2_MARK_AFTER)  # EZCAD2's three are there
    assert packets_received(station.sim, start)[:2] == list(station.mark.chunks[0].packets)


def test_estimate_of_ezcad2s_own_list_is_not_shorter_than_the_board_took():
    # CAP #3937: the board ran EZCAD2's list in 226.42 ms. The chunk limit of rule S9 rests
    # on the estimate, so the estimate of that same list must not be shorter.
    seconds = compiler.estimate_chunk_seconds(ezcad2_ovals_list(), SETTINGS)
    assert seconds >= 0.22642, seconds


def job_of_one_chunk(commands) -> compiler.CompiledJob:
    packets = build_packets(commands)
    chunk = compiler.Chunk(
        packets=packets,
        est_seconds=compiler.estimate_chunk_seconds(commands, SETTINGS),
        marks=305,
    )
    return compiler.CompiledJob(
        kind="mark",
        dialect="ezcad",
        chunks=(chunk,),
        digest=compiler.job_digest("mark", "ezcad", (chunk,)),
        plan_digest=OVALS_PLAN.digest,
        commands=len(commands),
        marks=305,
        est_seconds=chunk.est_seconds,
    )


def test_verifier_accepts_ezcad2s_shape_by_shape_oscillator_cycles():
    # EZCAD2's own list, as one chunk, with the angle words 0 and each distance word the
    # whole-unit length from the position before (the beam starts at the centre).
    #
    # The name is from when the verifier had to accept the shape-by-shape structure so that
    # the compiler could make it (the fix this file proposed for EZ-1). Ruling 6 of
    # 2026-11-16 decided the other way: one oscillator-on and one oscillator-off for each
    # chunk. The verifier now holds every chunk to that, because SafeLink's way of stopping
    # a chunk rests on it: once a running chunk's one oscillator-on is behind it, nothing
    # in the list can open the oscillator again. So EZCAD2's list as it stands is refused
    # at its second oscillator-on, and the same list as one cycle is accepted.
    #
    # Changed 2026-11-18 (H1): in the ezcad dialect a chunk may hold no oscillator command
    # at all, and its wait must stand right after listReadyMark. So EZCAD2's list from
    # Balor's board is refused at once (command 1 is not the wait), so is the same list
    # with only its wait moved to the head (at its first in-list oscillator-on), and so is
    # the one cycle that was accepted until today; the list as this B4's EZCAD2 sends it
    # (``host_opened``) is accepted, with all 305 marks.
    commands = []
    position = (CENTRE, CENTRE)
    for recorded in ezcad2_ovals_list():
        if recorded[0] in (0x8001, 0x8005):
            to = recorded[1:3]
            commands.append((recorded[0], *to, 0, dialect.distance_word(position, to), 0))
            position = to
        else:
            commands.append(recorded)

    with pytest.raises(PlanError, match=r"Chunk 0, command 1 .* open-oscillator wait"):
        verify.verify_mark(job_of_one_chunk(commands), OVALS_PLAN, FIELD, SETTINGS, LIMITS)
    one_cycle = as_one_oscillator_cycle(commands)
    with pytest.raises(PlanError, match=r"Chunk 0, command 1 .* open-oscillator wait"):
        verify.verify_mark(job_of_one_chunk(one_cycle), OVALS_PLAN, FIELD, SETTINGS, LIMITS)
    on = one_cycle.index((0x8021, 1, 0, 0, 0, 0))
    wait_first = [one_cycle[0], one_cycle[on + 1], *one_cycle[1 : on + 1], *one_cycle[on + 2 :]]
    with pytest.raises(PlanError, match=r"switches the oscillator inside the list"):
        verify.verify_mark(job_of_one_chunk(wait_first), OVALS_PLAN, FIELD, SETTINGS, LIMITS)
    as_on_this_b4 = job_of_one_chunk(host_opened(one_cycle))
    assert verify.verify_mark(as_on_this_b4, OVALS_PLAN, FIELD, SETTINGS, LIMITS).marks == 305


# ============================================== where the beam is when a list begins


def test_a_job_from_idle_sends_every_distance_word_true():
    # The control for the three tests after it: open, engrave from idle, finish, close. The
    # simulator flags a jump or mark whose distance word is more than one unit off the true
    # distance from where the beam is. EZCAD2 never sends one: it asks GetPositionXY before
    # every list (CAP #1654; BLOBS start[50], end[16], quit[144]) and measures from there.
    station = Station().ready()
    station.engrave()
    station.finish()
    station.link.close()
    assert station.sim.flags_of(DISTANCE_WORD) == ()


def test_jump_home_after_stopping_a_preview_says_the_longest_distance():
    # Until 2026-11-16: test_jump_home_after_stopping_a_preview_carries_the_true_distance.
    # BLOBS end: after StopExecute EZCAD2 read the beam at (0x9B9B, 0x6616), mid-edge of the
    # rectangle, and its jump home said 9692 (EZCAD2_PREVIEW_END_LIST). Our harmless packet
    # always said 0, wherever the beam was: a made-up length, shorter than the move (defect
    # EZ-2). The true length would need the board's GetPositionXY reply, whose layout
    # comes from a report nobody verified. Ruling 5: nothing is computed from that reply;
    # the jump home says the longest length there is, so that a board that times a jump by
    # this word can only take longer than needed. The simulator, which knows where the beam
    # is, flags no wrong word; the jumps that say the longest length are exactly the
    # harmless lists' (open() and this stop), and the beam ends at the centre.
    station = Station().ready()
    station.link.start_preview()
    station.pump(0.005)  # the red dot is on its way round the rectangle
    assert station.sim.position != (CENTRE, CENTRE)
    station.link.stop("operator")
    station.wait(0.1)
    assert station.sim.flags_of(DISTANCE_WORD) == ()
    assert len(station.sim.flags_of(LONGEST_DISTANCE_WORD)) == 2
    assert station.sim.position == (CENTRE, CENTRE)


def test_preview_list_run_again_carries_the_true_distance_on_its_first_jump():
    # Each list's first jump says how far it goes from where the beam rests. Before ruling 5
    # one list was run again and again, the beam was at its start after the first run, and
    # the word was wrong on every later one (defect EZ-2). Since 2026-11-19 the lead-in
    # starts at the centre and ends on the outline's first point, and the loop list, uploaded
    # again for each later run, starts and ends there: every run begins where its first jump
    # says.
    station = Station().ready()
    station.link.start_preview()
    station.pump(0.2)
    lists_run = sum(1 for record in station.sim.records if record.opcode == 0x0005) - 1
    assert lists_run >= 3  # without open()'s harmless list
    station.link.stop("operator")
    station.wait(0.1)
    assert station.sim.flags_of(DISTANCE_WORD) == ()


def test_first_chunk_after_a_preview_carries_the_true_distance_on_its_first_jump():
    # The compiler measures a job's first jump from the centre. From a preview the beam is
    # on the outline when the red-dot list is stopped (defect EZ-2). SafeLink now runs the
    # harmless list first, which brings the beam home (R5), and then the chunk.
    station = Station().ready()
    station.link.start_preview()
    station.pump(0.005)
    assert station.sim.position != (CENTRE, CENTRE)
    start = len(station.sim.records)
    station.engrave()
    sent = received(station.sim, start)
    assert sent[:5] == [
        (0x001F, 0, 0, 0, 0, 0),  # StopExecute
        (0x0012, 0, 0, 0, 0, 0),  # the harmless list
        PACKET,
        (0x0019, 0, 0, 0, 0, 0),
        (0x0005, 0, 0, 0, 0, 0),
    ]
    station.finish()
    assert station.sim.flags_of(DISTANCE_WORD) == ()
    assert len(station.sim.emissions) == 305


def test_preview_and_mark_lists_are_whole_numbers_of_packets():
    # Sanity of the decoding above: every recorded and every compiled list is whole packets.
    job = compiler.compile_mark(OVALS_PLAN, FIELD, SETTINGS)
    assert all(len(packet) == LIST_BYTES for packet in job.chunks[0].packets)
    total = len(ezcad2_ovals_list()) + EZCAD2_PADDING
    assert total == 2 * 256
    assert math.isclose(dialect.units_per_mm(FIELD), 1000.0)


# ============================================ acceptance against this B4's EZCAD2 (A12)
#
# Contract test 14, added 2026-11-18 with owner decision to switch the oscillator EZCAD2's
# way. EZCAD2 marked the A8 square on this very machine during commissioning, and the
# recording of its USB traffic is the reference: ``A12_FIXTURE``, decoded from the recorded
# bytes. SafeLink sends the same square with the same pen, on the simulated controller, and
# what it sends must be EZCAD2's but for the differences named below. Each one is taken out
# of the recording by a step that first checks it is really there, so a difference that
# disappears, or one that nobody named, fails the test.

A12_FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "a12" / "a8-square.json"

B4_FIELD = FieldCalibration()
"""This B4 as the station sees it (A6, B3): a 125 mm field, Galvo 2 is X (``swap_xy``)."""

B4_REST = 0xC012
"""The B4's input word at rest (A12, B6): the pedal and M on bit 14, 0 when pressed."""

A8_SETTINGS = ControllerSettings(
    dialect="ezcad",
    pedal_bit=PEDAL,
    pedal_pressed_level=0,
    idle_input_word=B4_REST,
    laser_on_delay_us=-300,  # Start TC -300 us
    laser_off_delay_us=100,  # Laser Off TC 100 us
    polygon_delay_us=100,  # Polygon TC 100 us
    end_delay_us=300,  # End TC 300 us
    open_mo_delay_ms=8.0,  # the source's open-oscillator wait (A6, B3)
    jump_delay=50,  # Jump Position TC 500 us, at 10 us a count (B15)
    jump_speed_mm_s=4000.0,  # pen 0's jump speed
    preview_speed_mm_s=3000.0,  # EZCAD2's red light: 2013 counts (A7)
)
"""Pen 0 as the A8 mark used it (commissioning log, A8 and A12), as the station's settings."""

A8_PEN = LaserParams(power_pct=100.0, speed_mm_s=1000.0, frequency_khz=30.0)
A8_CORNERS = ((-5.0, -5.0), (5.0, -5.0), (5.0, 5.0), (-5.0, 5.0))
A8_PLAN = CompiledPlan(
    job_id="a8",
    attempt=1,
    material="steel",
    passes=(PlanPass("pen 0", A8_PEN, (MarkPath((*A8_CORNERS, A8_CORNERS[0])),)),),
    preview=A8_CORNERS,
    bounds_mm=(-5.0, -5.0, 5.0, 5.0),
    mark_length_mm=40.0,
    jump_length_mm=0.0,
    est_seconds=0.0,
    digest="a8" * 32,
)
"""The A8 square: an outline from its lower-left corner, as EZCAD2 traced it."""


def a12_recorded() -> tuple[list, list[list[tuple[int, ...]]], list]:
    """The fixture: EZCAD2's steps (six words, or ``PACKET``), the records of each of its
    packets up to the padding (checked to be plain padding to the end), and the replies to
    its GetMarkTime."""
    data = json.loads(A12_FIXTURE.read_text(encoding="utf-8"))
    steps: list = []
    packets: list[list[tuple[int, ...]]] = []
    for step in data["steps"]:
        if "single" in step:
            steps.append(tuple(step["single"]))
        else:
            steps.append(PACKET)
            packets.append([tuple(record) for record in step["packet"]])
            assert len(step["packet"]) + step["padding"] == 256
    return steps, packets, data["mark_time_replies"]


class B4Station:
    """SafeLink in the ezcad dialect with the A8 pen, on a simulated board that rests at the
    B4's input word, on virtual time. ``cor``: a correction table to send at start-up, as
    this B4's station does (added 2026-11-18 after review); none by default."""

    def __init__(self, cor: CorTable | None = None) -> None:
        self.clock = SimClock()
        self.sim = SimLmc(self.clock, SimOptions(idle_inputs=B4_REST))
        self.link = SafeLink(
            self.sim,
            A8_SETTINGS,
            B4_FIELD,
            cor=cor,
            redeem=lambda permit, digest, now: True,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )
        self.mark = compiler.compile_mark(A8_PLAN, B4_FIELD, A8_SETTINGS)
        self.preview = compiler.compile_preview(A8_PLAN, B4_FIELD, A8_SETTINGS, seconds=0.1)

    def fire(self) -> tuple[int, float]:
        """Open, prepare, show the red dot for a while, then the release: start the job
        and pump it to its end, every 10 ms. Returns the first record of the start and the
        controller's time for the job."""
        self.link.open()
        self.link.prepare(self.mark, self.preview, A8_PLAN, LIMITS)
        self.link.start_preview()
        for _ in range(20):
            self.link.pump()
            self.clock.sleep(0.01)
        start = len(self.sim.records)
        self.sim.set_input(PEDAL, 1)  # the foot has lifted after the hold
        permit = Permit(job_digest=self.mark.digest, issued_at=self.clock.now(), nonce="a8")
        self.link.start_engrave(permit)
        for _ in range(500):
            self.clock.sleep(0.01)
            result = self.link.pump()
            if result.finished:
                return start, result.mark_seconds
        raise AssertionError("the A8 square did not finish")


class Recorded:
    """EZCAD2's steps, turned into what ours must be one named difference at a time. Each
    step checks that what it names is in the recording, exactly as often as said."""

    def __init__(self, steps: list) -> None:
        self.steps = list(steps)

    def drop(self, step: tuple[int, ...], count: int) -> None:
        assert self.steps.count(step) == count, (step, self.steps.count(step))
        self.steps = [s for s in self.steps if s != step]

    def drop_opcode(self, opcode: int, count: int) -> None:
        found = [s for s in self.steps if s != PACKET and s[0] == opcode]
        assert len(found) == count, (opcode, found)
        self.steps = [s for s in self.steps if s == PACKET or s[0] != opcode]

    def drop_the_last(self, step: tuple[int, ...], count: int) -> None:
        indexes = [i for i, s in enumerate(self.steps) if s == step]
        assert len(indexes) == count, (step, indexes)
        del self.steps[indexes[-1]]

    def zero_words(self, opcode: int, count: int) -> None:
        found = [i for i, s in enumerate(self.steps) if s != PACKET and s[0] == opcode]
        assert len(found) == count, (opcode, found)
        assert any(self.steps[i][1:] != (0,) * 5 for i in found)
        for i in found:
            self.steps[i] = (opcode, 0, 0, 0, 0, 0)

    def move_before(self, step: tuple[int, ...], before: tuple[int, ...], nth: int) -> None:
        """Move the one ``step`` to just before the ``nth`` ``before`` (0 is the first)."""
        assert self.steps.count(step) == 1, step
        self.steps.remove(step)
        indexes = [i for i, s in enumerate(self.steps) if s == before]
        self.steps.insert(indexes[nth], step)

    def replace_run(self, old: list, new: list) -> None:
        at = [i for i in range(len(self.steps)) if self.steps[i : i + len(old)] == old]
        assert len(at) == 1, (old, at)
        self.steps[at[0] : at[0] + len(old)] = new


def test_a12_fixture_is_the_a8_square_with_pen_0():
    # The recording itself, read in A12: the mark list carries pen 0's words (666 for
    # 30 kHz, cut; 4094 for 100 %; 2684 and 671 for 4000 and 1000 mm/s at the 1.28 ms tick;
    # the delays of A6; the 8 ms wait first), the oscillator is the host's
    # (Fiber_SetMo(1) before the list, Fiber_SetMo(0) after it, no listFiberOpenMO), and
    # the board timed the list at 5,362 counts of 10 us, 53.62 ms, as EZCAD2 showed.
    steps, (home, mark), replies = a12_recorded()
    assert steps.count((0x0033, 1, 0, 0, 0, 0)) == 1
    assert steps.count((0x0033, 0, 0, 0, 0, 0)) == 1
    assert steps.index((0x0033, 1, 0, 0, 0, 0)) < steps.index((0x0033, 0, 0, 0, 0, 0))
    assert [record[:2] for record in mark[:10]] == [
        (0x8051, 0),  # listReadyMark
        (0x8004, 800),  # the open-oscillator wait, first
        (0x801B, 666),
        (0x8012, 4094),
        (0x8006, 2684),
        (0x800C, 671),
        (0x8007, 300),
        (0x8008, 100),
        (0x800F, 10),
        (0x800D, 50),
    ]
    assert mark[6] == (0x8007, 300, 0x8000, 0, 0, 0)  # Start TC -300 us, negative
    assert not any(record[0] == 0x8021 for record in [*home, *mark])
    assert [reply["GetMarkTime"][1] for reply in replies] == [5362, 5362]


def test_a8_square_list_is_ezcad2s_on_this_b4_but_for_the_four_words_accepted():
    """Our list for the A8 square against EZCAD2's (A12, 22:56:17.930167), record by
    record. Everything is equal but the four accepted differences, each checked to
    be there and to be exactly what was accepted:

    1. the frequency word: ours 667 (30 kHz rounded), EZCAD2's 666 (cut);
    2. the power word: ours 4095 (100 % of 4095), EZCAD2's 4094;
    3. the corner angle word: EZCAD2 sends 0x8000 on the three marks that turn a corner,
       ours 0 (the contract's "third word 0");
    4. coordinates: ours rounded, EZCAD2's cut, so a word ending in .56 is one apart; and
       with them each move's length word, which is ours the true distance between our own
       positions, at most 2 units from EZCAD2's (whose first jump is measured from where its
       GotoXY put the beam, 32769, 32769).

    The order of the list is EZCAD2's on this B4 (H1): the wait first, then the parameter
    block, the jump out, the marks, the end delay and the jump home; no listFiberOpenMO."""
    _, (_, theirs), _ = a12_recorded()
    job = compiler.compile_mark(A8_PLAN, B4_FIELD, A8_SETTINGS)
    (chunk,) = job.chunks
    (packet,) = chunk.packets
    ours = real_commands([packet])
    assert len(ours) == len(theirs) == 17
    assert [c[0] for c in ours] == [c[0] for c in theirs]
    units = dialect.units_per_mm(B4_FIELD)
    targets = [*A8_CORNERS, A8_CORNERS[0], (0.0, 0.0)]  # the jump out, four marks, home
    moves = [index for index, command in enumerate(ours) if command[0] in (0x8001, 0x8005)]
    assert len(moves) == len(targets)
    position = (CENTRE, CENTRE)
    accepted = {"frequency": 0, "power": 0, "angle": 0, "coordinates": 0}
    for index, (o, t) in enumerate(zip(ours, theirs, strict=True)):
        if o[0] == 0x801B:  # 1
            assert (o[1], t[1]) == (667, 666)
            assert o[2:] == t[2:]
            accepted["frequency"] += 1
        elif o[0] == 0x8012:  # 2
            assert (o[1], t[1]) == (4095, 4094)
            assert o[2:] == t[2:]
            accepted["power"] += 1
        elif index in moves:
            x, y = targets[moves.index(index)]
            exact = (CENTRE + y * units, CENTRE + x * units)  # Galvo 2 is X
            assert o[1:3] == tuple(round(word) for word in exact)  # 4: ours rounded
            assert t[1:3] == tuple(math.floor(word) for word in exact)  # 4: EZCAD2's cut
            accepted["coordinates"] += o[1:3] != t[1:3]
            assert o[3] == 0  # 3: ours is 0
            assert t[3] in (0, 0x8000)
            accepted["angle"] += t[3] == 0x8000
            assert o[4] == dialect.distance_word(position, o[1:3])  # true, from our own
            assert abs(o[4] - t[4]) <= 2
            assert o[5] == t[5] == 0
            position = o[1:3]
        else:
            assert o == t, index
    # Four of the six moves land on a word ending in .56 (the corner at 5, 5 mm and the jump
    # home do not), so four differ by one unit.
    assert accepted == {"frequency": 1, "power": 1, "angle": 3, "coordinates": 4}
    assert packet[12 * 17 :] == bytes.fromhex("0280" + "00" * 10) * (256 - 17)


def test_a8_square_fire_sequence_is_ezcad2s_on_this_b4_but_for_the_named_differences():
    """The whole fire sequence for the A8 square: from the release that ends the red dot
    to the end of the job, against EZCAD2's from the end of its red light (F1) to the end
    of its mark (F2), single commands in order with every status poll left out, list
    packets in their places.

    EZCAD2's recording is turned into ours by these steps, in three groups, each step
    first checking that what it names is in the recording.

    Left out on purpose, as they set nothing (``lmc.md``, "Why each row differs"):
      a. no GetPositionXY before a list, and no second GetMarkTime(3) after the mark
         (queries);
      c. SetEndOfList without EZCAD2's leftover words (the words of the command it sent
         just before).
    Intended by the contract (the dialect table and its rules):
      d. the oscillator-on after the upload, as the very last write before ExecuteList,
         where EZCAD2 sends it before the upload, after GotoXY (owner decision of
         2026-11-18 and its oscillator rule: a host lost during the upload leaves the
         oscillator off);
      e. after the mark (R4): the oscillator-off first, then the harmless list written over
         the chunk at once, the mark time asked before that list runs, and the outputs off
         last, where EZCAD2 sends WritePort(0), SetStandby, Fiber_SetMo(0), GetMarkTime(3);
      f. the list that brings the beam home after the red dot is the harmless list: its
         jump speed is the settings' (2684, 4000 mm/s) where EZCAD2 used its red light's
         (2013, 3000 mm/s), and its length word the longest there is, 0xFFFF, where EZCAD2
         measured 3845 from where GetPositionXY said the beam was (R5).
    Open items (``lmc.md``, "Open design items"). Changed after review
    (2026-11-18): GotoXY, SetControlMode(1) and WriteAnalogPort1(4094) stood in the first
    group as intended by the contract, which nobody had decided; only the
    four words of the mark list. The test after this one compares what they leave the board
    set to when the list runs:
      b1. no GotoXY before a list (EZCAD2's goes to the position plus one unit; a NEVER
         opcode here);
      b2. no SetControlMode(1) after ExecuteList;
      b3. no WriteAnalogPort1(4094) after the mark;
      g. SetStandby(2000, 20, 1) after every list, the red light's and the mark's; ours
         sends it at start-up only;
      h. the red pointer: EZCAD2 writes 0x0100 again after StopExecute and after its home
         list, and 0 before the mark; ours writes 0 before the job only (the pointer is
         always on, B9);
      i. Fiber_GetStMO_AP before the job: ours asks, as EZCAD2 did on Balor's board; on this
         B4 EZCAD2 asks it at start-up only.
    The mark list itself is the test before this one."""
    theirs, (home, _), replies = a12_recorded()
    station = B4Station()
    start, mark_seconds = station.fire()
    ours = received(station.sim, start)

    recorded = Recorded(theirs)
    recorded.drop((0x000C, 0, 0, 0, 0, 0), 2)  # a: GetPositionXY
    recorded.drop_opcode(0x000D, 2)  # b1: GotoXY
    recorded.drop((0x0016, 1, 0, 0, 0, 0), 2)  # b2: SetControlMode(1)
    recorded.drop_the_last((0x0041, 3, 0, 0, 0, 0), 2)  # a: the second GetMarkTime(3)
    recorded.drop((0x0022, 4094, 0, 0, 0, 0), 1)  # b3: WriteAnalogPort1(4094)
    recorded.zero_words(0x0019, 2)  # c: SetEndOfList's leftover words
    recorded.drop((0x001D, 2000, 20, 1, 0, 0), 2)  # g: SetStandby after every list
    recorded.drop((0x0021, 0x0100, 0, 0, 0, 0), 2)  # h: the red pointer again
    on, run = (0x0033, 1, 0, 0, 0, 0), (0x0005, 0, 0, 0, 0, 0)
    recorded.move_before(on, run, 1)  # d: the oscillator-on just before the mark's run
    ports_off, mo_off, mark_time = (
        (0x0021, 0, 0, 0, 0, 0),
        (0x0033, 0, 0, 0, 0, 0),
        (0x0041, 3, 0, 0, 0, 0),
    )
    reset, commit = (0x0012, 0, 0, 0, 0, 0), (0x0019, 0, 0, 0, 0, 0)
    recorded.replace_run(  # e: R4, the harmless list over the chunk
        [run, ports_off, mo_off, mark_time],
        [run, mo_off, reset, PACKET, commit, mark_time, run, ports_off],
    )
    recorded.replace_run(  # i: ours asks the source's status before the job
        [ports_off, reset], [ports_off, (0x0034, 0, 0, 0, 0, 0), reset]
    )
    assert ours == recorded.steps

    # f: the list that brings the beam home after the red dot.
    packets = [record.data for record in station.sim.records[start:] if record.kind == "list"]
    ours_home = real_commands([packets[0]])
    assert packets[0] == packets[2]  # the same harmless list, over the chunk after the mark
    assert [c[0] for c in ours_home] == [c[0] for c in home]
    assert ours_home[0] == home[0]  # listReadyMark
    assert ours_home[1][1] == dialect.speed_word(4000.0, B4_FIELD, A8_SETTINGS) == 2684
    assert home[1][1] == dialect.speed_word(3000.0, B4_FIELD, A8_SETTINGS) == 2013
    assert ours_home[2] == home[2]  # listJumpDelay(50)
    assert ours_home[3][:3] == home[3][:3] == (0x8001, CENTRE, CENTRE)
    assert (ours_home[3][4], home[3][4]) == (0xFFFF, 3845)

    # The oscillator on the simulated board: opened once, by the host, just before the
    # list ran; the list's own 8 ms wait before the first mark; closed by the host after
    # the list had ended; every mark lit. And the job's time: EZCAD2's board said 53.62 ms.
    # The simulator's is a little shorter, since our corners carry angle word 0 and it
    # charges the polygon delay by the angle (3 corners x 0.1 ms).
    ons = [change for change in station.sim.mo_log if change.value == 1]
    assert [change.source for change in ons] == ["single"]
    lit = station.sim.emissions
    assert len(lit) == 4
    assert all(emission.mo_on for emission in lit)
    assert lit[0].start_time - ons[0].time >= 0.008
    off = next(c for c in station.sim.mo_log if c.value == 0 and c.time > ons[0].time)
    assert off.source == "single"
    assert off.time >= lit[-1].end_time
    assert station.sim.flags_of(MO_ON_AT_IDLE) == ()
    assert station.sim.flags_of(MARK_WITH_MO_OFF) == ()
    assert replies[0]["GetMarkTime"][1] * 10e-6 == pytest.approx(0.05362)
    assert mark_seconds == pytest.approx(0.05362 - 3 * 0.0001, abs=0.0002)


EZCAD2_SETTINGS_AT_THE_A8_RUN = {
    op.EzcadReset: (0, 0, 0, 0, 0),  # 22:28:35.890645, the second of two
    op.Reset: (1, 0, 0, 0, 0),  # 22:28:35.905589
    op.WriteCorTable: (1, 0, 0, 0, 0),  # 22:28:35.923152, then the 4,225 lines
    op.EnableLaser: (0, 0, 0, 0, 0),  # 22:28:36.115150
    op.SetControlMode: (1, 0, 0, 0, 0),  # 22:56:15.502147, right after a list's ExecuteList
    op.SetLaserMode: (1, 0, 0, 0, 0),  # 22:28:36.115353
    op.SetDelayMode: (1, 0, 0, 0, 0),  # 22:28:36.115457
    op.SetTiming: (1, 0, 0, 0, 0),  # 22:28:36.115549
    op.SetStandby: (2000, 20, 1, 0, 0),  # 22:56:15.505565, after that list as well
    op.SetFirstPulseKiller: (200, 0, 0, 0, 0),  # 22:28:36.115735
    op.SetPwmHalfPeriod: (50, 0, 0, 0, 0),  # 22:28:36.115822
    op.SetPwmPulseWidth: (50, 0, 0, 0, 0),  # 22:28:36.115922
    op.SetFpkParam2: (4091, 1, 409, 100, 0),  # 22:28:36.116223
    op.SetFlyRes: (0, 131, 1000, 25, 0),  # 22:28:36.116319
    op.EnableZ: (0, 0, 0, 0, 0),  # 22:28:36.116524
    op.InputPort: (1, 0, 0, 0, 0),  # 22:28:36.116720, after InputPort(4)
    op.WriteAnalogPort1: (4094, 0, 0, 0, 0),  # 22:55:30.024509, after the mark before
    op.WritePort: (0, 0, 0, 0, 0),  # 22:56:15.511744, the red pointer off
    op.GotoXY: (32769, 32769, 0, 0, 0),  # 22:56:17.929722, GetPositionXY's centre + 1
    op.Fiber_SetMo: (1, 0, 0, 0, 0),  # 22:56:17.929818
}
"""Added 2026-11-18 after review: what EZCAD2 had set the board to when the A8 square's list
ran (A12, its ExecuteList at 22:56:17.930695). The last words of every host command that
sets something, from the board's arrival on USB at 22:28:35 (device 15) to that ExecuteList.
The board had been off USB since 22:01 (the emergency stop), and it is taken to have lost
what it was sent before; EZCAD2 sent its whole start-up again. These are the last ones
recorded, read from the recording's narrative, which folds only status polls: the
recording has holes where USBPcap dropped packets during red traces (replies without their
command at 22:34:35 to 22:35:27 and at 22:56:13), and a command sent in one is missing. Not
settings, and so not here: the queries (GetVersion, ReadPort, GetSerialNo, GetPositionXY,
GetMarkTime, Fiber_GetStMO_AP), the list's own traffic (ResetList, SetEndOfList,
ExecuteList, StopExecute) and the correction lines after WriteCorTable(1)."""

NOT_SETTINGS = frozenset(
    {
        op.GetVersion,
        op.ReadPort,
        op.GetSerialNo,
        op.GetPositionXY,
        op.GetMarkTime,
        op.Fiber_GetStMO_AP,
        op.ResetList,
        op.SetEndOfList,
        op.ExecuteList,
        op.StopExecute,
        op.WriteCorLine,
    }
)


def test_a8_square_runs_with_ezcad2s_board_settings_but_for_the_four_open_ones():
    """Added 2026-11-18 after review: the board's settings when the A8 square's list runs,
    ours on the simulator against EZCAD2's (``EZCAD2_SETTINGS_AT_THE_A8_RUN``). For every
    host command that sets something, the last words the board got before that ExecuteList,
    from open() on, with this B4's correction table, through the red dot to the release.

    Equal, but for the four that ``lmc.md`` lists as open design items ("Why each row
    differs"), each checked to be exactly that:
      1. SetControlMode: EZCAD2's board runs the list in mode 1, ours in 0;
      2. WriteAnalogPort1: EZCAD2's 4094, ours never written;
      3. GotoXY: EZCAD2 starts the list one unit off the centre, ours at the centre, where
         the harmless list brought the beam (GotoXY's meaning is known, an immediate move,
         but it is a NEVER opcode here, held back for a one-unit effect);
      4. SetStandby: the same words; EZCAD2 sends them after every finite list, ours once.
    The correction table's own lines are this test's stand-in; that ours from the B4's file
    are EZCAD2's 4,225 was checked against the recording (A12, again 2026-11-18)."""
    first = [(dx, dy) for dx, dy, _ in EZCAD2_FIRST_COR_LINES]
    rest = [(index % 300, 0x8000 + index % 200) for index in range(4225 - len(first))]
    table = CorTable(entries=(*first, *rest), units_per_mm=524.28, layout="int", sha256="0" * 64)
    station = B4Station(cor=table)
    station.fire()
    records = station.sim.records
    singles = [
        (index, record.opcode, tuple(record.data))
        for index, record in enumerate(records)
        if record.kind == "single"
    ]
    on = next(i for i, code, words in singles if (code, *words) == (op.Fiber_SetMo, 1, 0, 0, 0, 0))
    run = next(i for i, code, _ in singles if i > on and code == op.ExecuteList)
    ours: dict[int, tuple[int, ...]] = {}
    standby_sends = 0
    for index, code, words in singles:
        if index < run and code not in NOT_SETTINGS:
            ours[code] = words
            standby_sends += code == op.SetStandby
    theirs = EZCAD2_SETTINGS_AT_THE_A8_RUN
    open_ones = {
        op.SetControlMode: ((1, 0, 0, 0, 0), (0, 0, 0, 0, 0)),  # 1
        op.WriteAnalogPort1: ((4094, 0, 0, 0, 0), None),  # 2
        op.GotoXY: ((32769, 32769, 0, 0, 0), None),  # 3
    }
    for code in sorted(set(theirs) | set(ours)):
        pair = (theirs.get(code), ours.get(code))
        expected = open_ones.get(code, (pair[0], pair[0]))
        assert pair == expected, op.opcode_name(code)
    assert ours[op.SetStandby] == theirs[op.SetStandby]  # 4: the same words
    assert standby_sends == 1  # 4: ours at start-up only

    # 3: our list starts where the harmless list left the beam, at the centre: the last
    # list packet before the A8 square's is the harmless one, which ends there.
    packets = [record.data for record in records[:run] if record.kind == "list"]
    harmless = dialect.harmless_packet(A8_SETTINGS, B4_FIELD)
    assert packets[-2] == harmless
    home = real_commands([harmless])[-1]
    assert home[:3] == (0x8001, CENTRE, CENTRE)
