"""Tests for laserstation.lmc.dialect: unit conversions, coordinates and command sequences.

Every expected number here is worked out by hand in a comment, or copied from what EZCAD2
itself sent in Balor's recordings of its USB traffic (``balor/BJJCZ_LMCV4_FIBER_M_blobs.py``
and ``Documentation/ThreeOvals.pcap``, decoded as data for research reports 01 and 03 and
again for this module), or in the recording of EZCAD2 on this B4 made at commissioning
(step A12, recorded 2026-11-17). Where a recording is the source, the test says which part.

Since 2026-11-18 the ezcad dialect switches the oscillator as EZCAD2 does on this B4 (A12):
the host sends Fiber_SetMo(1) just before each mark list runs and Fiber_SetMo(0) once it
has ended, and the list holds no oscillator command. On Balor's board EZCAD2 opened the
oscillator inside the list, so the tests that compare with Balor's recordings name that as
an intended difference.
"""

from __future__ import annotations

import math

import pytest

from laserstation.errors import ConfigError, PlanError
from laserstation.lmc import dialect
from laserstation.lmc import opcodes as op
from laserstation.lmc.corfile import CorTable
from laserstation.lmc.packets import LIST_BYTES, iter_packet
from laserstation.model import ControllerSettings, FieldCalibration, LaserParams

EZCAD = ControllerSettings(dialect="ezcad")
# galvoplotter itself assumes one speed count is 1 ms. With the measured tick set to that,
# the dialect's speed words are galvoplotter's own (512 units per mm: 500 mm/s is 256).
# galvoplotter's own start-up constants (the defaults are this B4's since A12).
GALVO = ControllerSettings(
    dialect="galvoplotter",
    speed_tick_ms=1.0,
    pwm_half_period=125,
    pwm_pulse_width=125,
    fly_res=(0, 99, 1000, 25),
)

# 65536 / 128 = 512 galvo units per mm exactly, so positions are easy to work out by hand.
FIELD = FieldCalibration(field_size_mm=128.0, swap_xy=False)

# 397.5 units per mm, the scale EZCAD2's own numbers imply. Cut to whole counts, as the
# dialect cuts them, 500, 2000 and 3000 mm/s come out as exactly the counts EZCAD2 sent.
# (Until the designer's ruling 7 of 2026-11-16 speeds were rounded, and this field was
# 164.93 mm, chosen so that rounding gave those counts.)
CAPTURE_FIELD = FieldCalibration(field_size_mm=65536 / 397.5, swap_xy=False)


def full(step):
    """A command as all six words (missing parameters are 0); a packet unchanged."""
    if isinstance(step, bytes):
        return step
    return tuple(step) + (0,) * (6 - len(step))


def full_all(steps):
    return [full(step) for step in steps]


def records(packet):
    """The packet's commands as six-word tuples, with the trailing padding counted apart."""
    commands = [(opcode, *params) for opcode, params in iter_packet(packet)]
    real = [command for command in commands if command[0] != op.listEndOfList]
    assert commands[: len(real)] == real, "padding may only come at the end"
    return real, len(commands) - len(real)


# ======================================================================== conversions


@pytest.mark.parametrize(
    ("mm_s", "ezcad_count"),
    # Report 03 section 5, from Balor's notes of EZCAD2's lists: these speeds at 397.5 units
    # per mm went out as these counts. The contract asks for agreement within one count;
    # cut to a whole count, as EZCAD2 itself must cut them, all six agree exactly.
    [(4000, 2035), (3000, 1526), (2000, 1017), (1000, 508), (800, 407), (500, 254)],
)
def test_speed_count_matches_ezcad2_within_one_count(mm_s, ezcad_count):
    count = dialect.speed_count(mm_s, 397.5, 1.28)
    assert count == ezcad_count


def test_speed_count_rounds_the_contract_formula():
    # The name is from when the contract's round() was used. Ruling 7 of 2026-11-16: each
    # dialect makes its speed words as its own reference does, and both references cut.
    # 2000 * 397.5 * 1.28 / 1000 = 1017.6: EZCAD2 sent 1017, and round() gave 1018.
    assert dialect.speed_count(2000, 397.5, 1.28) == 1017
    # galvoplotter's _convert_speed is int(speed * galvos_per_mm / 1000): on the B4's 125 mm
    # field 2000 mm/s is 1048.576 and goes out as 1048, 3000 mm/s (1572.864) as 1572.
    assert dialect.speed_count(2000, 524.288, 1.0) == 1048
    assert dialect.speed_count(3000, 524.288, 1.0) == 1572
    assert dialect.speed_count(500, 512.0, 1.0) == 256


def test_speed_word_is_the_cut_count_at_the_fields_scale_and_the_settings_tick():
    b4 = FieldCalibration()  # 125 mm: 524.288 units per mm
    assert dialect.speed_word(2000.0, b4, GALVO) == 1048
    assert dialect.speed_word(2000.0, b4, EZCAD) == 1342  # 1342.18 at 1.28 ms
    assert dialect.speed_word(3000.0, b4, EZCAD) == 2013  # 2013.27


def test_speed_count_is_at_least_one_and_at_most_a_word():
    assert dialect.speed_count(0.1, 397.5, 1.28) == 1  # 0.05 cut would be 0
    assert dialect.speed_count(1_000_000, 397.5, 1.28) == 0xFFFF


@pytest.mark.parametrize("mm_s", [0, -10, math.nan, math.inf])
def test_speed_count_refuses_a_speed_that_is_not_positive(mm_s):
    with pytest.raises(PlanError):
        dialect.speed_count(mm_s, 397.5, 1.28)


def test_units_per_mm_is_the_16_bit_range_over_the_field():
    assert dialect.units_per_mm(FieldCalibration(field_size_mm=125.0)) == 524.288
    assert dialect.units_per_mm(FIELD) == 512.0


def test_speed_tick_is_the_setting_in_ezcad_and_one_ms_in_galvoplotter():
    # The name is from when the galvoplotter dialect always converted at 1 ms. It now takes
    # the measured tick, like ezcad: at 1 ms a board that really counts 1.28 ms would mark
    # every line at 78 % of the plan's speed, with 28 % more energy per millimetre than the
    # material profile was tried at (the verifier attacker's defect V7). The setting is 1.0
    # where galvoplotter's own bytes are wanted (GALVO above).
    assert dialect.speed_tick_ms(EZCAD) == 1.28
    assert dialect.speed_tick_ms(ControllerSettings(dialect="ezcad", speed_tick_ms=1.3)) == 1.3
    assert dialect.speed_tick_ms(GALVO) == 1.0
    assert dialect.speed_tick_ms(ControllerSettings(dialect="galvoplotter")) == 1.28
    assert (
        dialect.speed_tick_ms(ControllerSettings(dialect="galvoplotter", speed_tick_ms=1.3)) == 1.3
    )


def test_power_word():
    # Balor's notes: 50 % went out as 0x07FF and 90 % as 3685. The contract rounds
    # pct * 4095 / 100, which gives 2047.5 -> 2048 and 3685.5 -> 3686: within one count.
    assert dialect.power_word(50) in (0x7FF, 0x800)
    assert abs(dialect.power_word(90) - 3685) <= 1
    assert dialect.power_word(33) == 1351  # 1351.35, as in Balor's notes
    assert dialect.power_word(100) == 4095
    assert dialect.power_word(49.99) == 0x7FF  # 2047.09


@pytest.mark.parametrize("pct", [0, -1, 100.01, math.nan, math.inf])
def test_power_word_refuses_anything_outside_0_to_100(pct):
    with pytest.raises(PlanError):
        dialect.power_word(pct)


def test_qswitch_period_is_20000_over_khz():
    assert dialect.qswitch_period(20) == 1000  # EZCAD2's 0x03E8 at 20 kHz (ThreeOvals.pcap)
    assert dialect.qswitch_period(33) == 606  # Balor's notes: 33 kHz = 606
    assert dialect.qswitch_period(30) == 667  # 666.67


@pytest.mark.parametrize("khz", [0, -20, math.nan, math.inf, 0.3, 50_000])
def test_qswitch_period_refuses_what_cannot_be_sent(khz):
    # 0.3 kHz would be 66,667 counts, beyond a word; 50 MHz would round to a period of 0.
    with pytest.raises(PlanError):
        dialect.qswitch_period(khz)


def test_laser_on_delay_is_magnitude_then_sign():
    assert dialect.laser_on_delay_words(-100) == (100, 0x8000)  # EZCAD2: 0064 8000
    assert dialect.laser_on_delay_words(100) == (100, 0)
    assert dialect.laser_on_delay_words(0) == (0, 0)  # galvoplotter would flag 0 as negative


@pytest.mark.parametrize("value", [70_000, -70_000, 1.5, True, None])
def test_laser_on_delay_refuses_what_is_not_a_whole_word(value):
    with pytest.raises(PlanError):
        dialect.laser_on_delay_words(value)


def test_laser_off_delay_is_the_value():
    assert dialect.laser_off_delay_word(100) == 100
    assert dialect.laser_off_delay_word(0) == 0
    with pytest.raises(PlanError):
        dialect.laser_off_delay_word(-1)


def test_polygon_delay_is_tens_of_us_in_ezcad_and_raw_in_galvoplotter():
    # EZCAD2's mark list holds 000A for its 100 us default (ThreeOvals.pcap; report 01, C18).
    assert dialect.polygon_delay_words(100, "ezcad") == (10,)
    assert dialect.polygon_delay_words(320, "ezcad") == (32,)
    # galvoplotter sends the microseconds and a sign word (its controller.py, list_polygon_delay).
    assert dialect.polygon_delay_words(100, "galvoplotter") == (100, 0)
    with pytest.raises(PlanError):
        dialect.polygon_delay_words(-10, "ezcad")


def test_delay_time_counts_are_10_us():
    # Balor's notes and ThreeOvals.pcap: 0x0320 after the oscillator opens, 0x001E at the end.
    assert dialect.open_mo_delay_count(8.0) == 800
    # Changed by lmc D4: until then 0.5 ms (50 counts) was accepted here; 4 ms is now the
    # least (next test).
    assert dialect.open_mo_delay_count(4.0) == 400
    assert dialect.open_mo_delay_count(4.005) == 400
    assert dialect.end_delay_count(300) == 30
    assert dialect.end_delay_count(320) == 32  # 0x20 when the end delay was set to 320


@pytest.mark.parametrize("ms", [-1, 700, math.nan, 0, 0.5, 3.999])
def test_open_mo_delay_refuses_what_cannot_be_sent(ms):
    # 0 to 3.999 ms: lmc D4, the open-oscillator wait's floor of 4 ms.
    with pytest.raises(PlanError):
        dialect.open_mo_delay_count(ms)


def test_jump_delay_is_the_raw_count():
    assert dialect.jump_delay_word(8) == 8
    assert dialect.jump_delay_word(0) == 0
    with pytest.raises(PlanError):
        dialect.jump_delay_word(-1)


def test_light_word_is_the_red_pointer_bit():
    assert dialect.light_word(EZCAD) == 0x0100  # bit 8, as EZCAD2 wrote at preview start


@pytest.mark.parametrize("bit", [0, 16, -1])
def test_light_word_refuses_bit_0_and_bits_that_do_not_exist(bit):
    # Bit 0 is the output galvoplotter raises while marking, so it cannot be the red pointer.
    with pytest.raises(ConfigError):
        dialect.light_word(ControllerSettings(red_light_bit=bit))


def test_distance_word_is_the_whole_units_between_two_positions():
    # EZCAD2 quitting: from 0x8001, 0x8001 to the centre, distance 1 (blobs `quit`).
    assert dialect.distance_word((0x8001, 0x8001), (0x8000, 0x8000)) == 1
    # EZCAD2 ending a preview: from 0x9B9C, 0x6617 to the centre, 0x25DC (blobs `end`).
    # sqrt(7068^2 + 6633^2) = 9692.95, cut to 9692 as galvoplotter does.
    assert dialect.distance_word((0x9B9C, 0x6617), (0x8000, 0x8000)) == 0x25DC
    assert dialect.distance_word((0, 0), (3, 4)) == 5
    assert dialect.distance_word((0, 0), (0xFFFF, 0xFFFF)) == 0xFFFF  # 92,680 capped


def test_jump_and_mark_carry_angle_0_and_the_distance():
    assert dialect.jump((0x8EAD, 0x87C3), (0x8EAD, 0x87C3 - 4)) == (
        op.listJumpTo,
        0x8EAD,
        0x87C3,
        0,
        4,
    )
    assert dialect.mark((3, 4), (0, 0)) == (op.listMarkTo, 3, 4, 0, 5)


# ======================================================================== coordinates


@pytest.mark.parametrize(
    ("swap_xy", "flip_x", "flip_y", "expected"),
    # FIELD point (10, 5) mm at 512 units per mm: gx = 5120, gy = 2560. A flip negates one;
    # the swap sends gy in the first word. Words are 0x8000 = 32768 plus the value.
    [
        (False, False, False, (37888, 35328)),
        (False, True, False, (27648, 35328)),
        (False, False, True, (37888, 30208)),
        (False, True, True, (27648, 30208)),
        (True, False, False, (35328, 37888)),
        (True, True, False, (35328, 27648)),
        (True, False, True, (30208, 37888)),
        (True, True, True, (30208, 27648)),
    ],
)
def test_to_galvo_for_every_swap_and_flip(swap_xy, flip_x, flip_y, expected):
    field = FieldCalibration(field_size_mm=128.0, swap_xy=swap_xy, flip_x=flip_x, flip_y=flip_y)
    assert dialect.to_galvo((10.0, 5.0), field) == expected


def test_to_galvo_applies_the_scale_trims_before_the_swap():
    # gx = 10 * 512 * 1.5 = 7680, gy = 5 * 512 * 0.5 = 1280
    field = FieldCalibration(field_size_mm=128.0, scale_x=1.5, scale_y=0.5, swap_xy=False)
    assert dialect.to_galvo((10.0, 5.0), field) == (40448, 34048)
    swapped = FieldCalibration(field_size_mm=128.0, scale_x=1.5, scale_y=0.5, swap_xy=True)
    assert dialect.to_galvo((10.0, 5.0), swapped) == (34048, 40448)


def test_to_galvo_rounds_to_the_nearest_unit():
    assert dialect.to_galvo((0.001, -0.001), FIELD) == (32769, 32767)  # +-0.512
    assert dialect.to_galvo((0.0, 0.0), FIELD) == (0x8000, 0x8000)


def test_to_galvo_red_trims_scale_then_offset():
    # (10, 5) scaled by (2, 0.5) is (20, 2.5), shifted by (1, -1) is (21, 1.5) mm:
    # 21 * 512 = 10752, 1.5 * 512 = 768.
    field = FieldCalibration(
        field_size_mm=128.0, swap_xy=False, red_scale=(2.0, 0.5), red_offset_mm=(1.0, -1.0)
    )
    assert dialect.red_trim((10.0, 5.0), field) == (21.0, 1.5)
    assert dialect.to_galvo_red((10.0, 5.0), field) == (43520, 33536)
    assert dialect.to_galvo((10.0, 5.0), field) == (37888, 35328)  # the beam is not trimmed


def test_to_galvo_red_checks_the_trimmed_point_against_the_window():
    field = FieldCalibration(field_size_mm=128.0, swap_xy=False, red_scale=(1.2, 1.0))
    assert dialect.to_galvo((40.0, 0.0), field) == (32768 + 20480, 32768)
    with pytest.raises(PlanError):
        dialect.to_galvo_red((40.0, 0.0), field)  # 48 mm, outside the 45 mm window


@pytest.mark.parametrize(
    "point",
    [
        (45.001, 0.0),
        (-45.001, 0.0),
        (0.0, 45.001),
        (0.0, -45.001),
        (math.nan, 0.0),
        (0.0, math.inf),
    ],
)
def test_to_galvo_refuses_a_point_outside_the_window(point):
    with pytest.raises(PlanError):
        dialect.to_galvo(point, FIELD)


def test_to_galvo_accepts_the_window_edge():
    assert dialect.to_galvo((45.0, -45.0), FIELD) == (32768 + 23040, 32768 - 23040)


def test_to_galvo_refuses_a_word_outside_16_bits():
    # A window wider than the field: -64 mm is word 0, +64 mm would be 65536.
    field = FieldCalibration(field_size_mm=128.0, swap_xy=False, window_mm=(-100, -100, 100, 100))
    assert dialect.to_galvo((-64.0, 0.0), field) == (0, 32768)
    with pytest.raises(PlanError):
        dialect.to_galvo((64.0, 0.0), field)
    with pytest.raises(PlanError):
        dialect.to_galvo((0.0, 64.0), field)


@pytest.mark.parametrize(
    "field",
    [
        FieldCalibration(field_size_mm=0.0),
        FieldCalibration(field_size_mm=-128.0),
        FieldCalibration(field_size_mm=math.inf),
        FieldCalibration(scale_x=0.0),
        FieldCalibration(scale_y=-1.0),
        FieldCalibration(red_scale=(math.nan, 1.0)),
    ],
)
def test_to_galvo_refuses_a_calibration_that_would_mirror_or_collapse(field):
    with pytest.raises(ConfigError):
        dialect.to_galvo_red((0.0, 0.0), field)


# ========================================================================== sequences


def test_an_unknown_dialect_is_refused():
    with pytest.raises(ConfigError):
        dialect.identify(ControllerSettings(dialect="lightburn"))  # type: ignore[arg-type]


@pytest.mark.parametrize("settings", [EZCAD, GALVO])
def test_safe_state_stops_closes_the_oscillator_and_clears_the_outputs(settings):
    # The contract's three commands, with the oscillator-off also sent first (the
    # designer's ruling 2 of 2026-11-16): a list that is stopped no longer closes the
    # oscillator itself, so a host that died right after StopExecute would leave it on.
    assert full_all(dialect.safe_state(settings)) == full_all(
        [(op.Fiber_SetMo, 0), (op.StopExecute,), (op.Fiber_SetMo, 0), (op.WritePort, 0)]
    )


def test_identify():
    # EZCAD2 asks GetVersion with 1 at start-up (blobs `init`); galvoplotter with nothing.
    assert full_all(dialect.identify(EZCAD)) == full_all([(op.GetSerialNo,), (op.GetVersion, 1)])
    assert full_all(dialect.identify(GALVO)) == full_all([(op.GetSerialNo,), (op.GetVersion, 0)])


# EZCAD2's start-up after identify on this B4, as recorded at commissioning (A12: the
# recording of 2026-11-17, the start at 22:00:19 and again at 22:28:35; the 21:41 starts are
# the same with WriteCorTable(0)). It asks Fiber_GetStMO_AP before the reset (the contract's
# table had it after SetFlyRes), sends 0x0003 and then 0x0040 with 1, SetStandby with a third
# word 1, and InputPort 4 and 1 between the EnableZs, where Balor's recording of another
# board (blobs `init`) has WriteAnalogPort1(0x7FF). A status poll (GetVersion) after
# Fiber_SetMo(0) is left out, as polls are everywhere.
EZCAD_INIT_NO_TABLE = [
    (op.Fiber_GetStMO_AP,),
    (op.EzcadReset,),
    (op.Reset, 1),
    (op.WriteCorTable, 0),
    (op.EnableLaser,),
    (op.SetControlMode, 0),
    (op.SetLaserMode, 1),
    (op.SetDelayMode, 1),
    (op.SetTiming, 1),
    (op.SetStandby, 2000, 20, 1),
    (op.SetFirstPulseKiller, 200),
    (op.SetPwmHalfPeriod, 50),
    (op.SetPwmPulseWidth, 50),
    (op.Fiber_SetMo, 0),
    (op.SetFpkParam2, 0xFFB, 1, 409, 100),
    (op.SetFlyRes, 0, 131, 1000, 25),
    (op.WritePort, 0),
    (op.EnableZ,),
    (op.InputPort, 4),
    (op.InputPort, 1),
    (op.EnableZ,),
]

# galvoplotter 0.2.0, controller.py init_laser() after identify.
GALVO_INIT_NO_TABLE = [
    (op.Reset,),
    (op.WriteCorTable, 0),
    (op.EnableLaser,),
    (op.SetControlMode, 0),
    (op.SetLaserMode, 1),
    (op.SetDelayMode, 1),
    (op.SetTiming, 1),
    (op.SetStandby, 2000, 20),
    (op.SetFirstPulseKiller, 200),
    (op.SetPwmHalfPeriod, 125),
    (op.SetPwmPulseWidth, 125),
    (op.Fiber_SetMo, 0),
    (op.SetFpkParam2, 0xFFB, 1, 409, 100),
    (op.SetFlyRes, 0, 99, 1000, 25),
    (op.EnableZ,),
    (op.WriteAnalogPort1, 0x7FF),
    (op.EnableZ,),
]


def test_init_without_a_table_is_ezcad2s_start_up():
    assert full_all(dialect.init(EZCAD, None)) == full_all(EZCAD_INIT_NO_TABLE)


def test_init_without_a_table_is_galvoplotters_start_up():
    assert full_all(dialect.init(GALVO, None)) == full_all(GALVO_INIT_NO_TABLE)


def test_init_takes_its_values_from_the_settings():
    settings = ControllerSettings(
        dialect="galvoplotter",
        control_mode=2,
        standby=(1000, 10),
        first_pulse_killer=150,
        fpk_param2=(1, 2, 3, 4),
        fly_res=(5, 6, 7, 8),
    )
    sequence = full_all(dialect.init(settings, None))
    assert full((op.SetControlMode, 2)) in sequence
    assert full((op.SetStandby, 1000, 10)) in sequence
    assert full((op.SetFirstPulseKiller, 150)) in sequence
    assert full((op.SetFpkParam2, 1, 2, 3, 4)) in sequence
    assert full((op.SetFlyRes, 5, 6, 7, 8)) in sequence


def test_init_refuses_a_setting_that_is_not_a_word():
    with pytest.raises(ConfigError):
        dialect.init(ControllerSettings(standby=(70_000, 20)), None)


def _table():
    entries = tuple((index, 0x8000 + index % 100) for index in range(4225))
    return CorTable(entries=entries, units_per_mm=524.288, layout="int", sha256="0" * 64)


def test_correction_table_is_4225_lines_flag_0_then_1():
    table = _table()
    sequence = dialect.correction_table(table)
    assert len(sequence) == 1 + 4225
    assert full(sequence[0]) == full((op.WriteCorTable, 1))
    assert full(sequence[1]) == full((op.WriteCorLine, 0, 0x8000, 0))
    assert full(sequence[2]) == full((op.WriteCorLine, 1, 0x8001, 1))
    assert full(sequence[-1]) == full((op.WriteCorLine, 4224, 0x8000 + 24, 1))


def test_correction_table_without_a_table_is_writecortable_0():
    assert full_all(dialect.correction_table(None)) == [full((op.WriteCorTable, 0))]


@pytest.mark.parametrize("settings", [EZCAD, GALVO])
def test_init_carries_the_whole_table_after_the_reset(settings):
    sequence = dialect.init(settings, _table())
    # ezcad: Fiber_GetStMO_AP, EzcadReset, then Reset(1), as on the B4 (A12).
    reset_at = 2 if settings.dialect == "ezcad" else 0
    table = dialect.correction_table(_table())
    assert full_all(sequence[reset_at + 1 : reset_at + 1 + len(table)]) == full_all(table)
    assert len(sequence) == len(dialect.init(settings, None)) - 1 + len(table)


def test_init_settle_pause_is_50_ms():
    assert dialect.INIT_SETTLE_S == 0.05  # galvoplotter's time.sleep(0.05) after init


def test_harmless_list_ezcad_jumps_home_as_ezcad2_does_when_it_quits():
    # blobs `quit`: ResetList; a packet of ReadyMark, JumpSpeed, JumpDelay, JumpTo(centre);
    # SetEndOfList; ExecuteList. Jump speed 2000 mm/s at 512 units/mm and 1.28 ms: 1310.72,
    # cut to 1310. EZCAD2 asks the board where the beam is and gives the jump its true
    # length. Ours relies on no position (ruling 5): the length word is the longest there
    # is, so a board that times the jump by it can only take longer than needed.
    steps = dialect.harmless_list(EZCAD, FIELD)
    assert full_all(steps[:1]) == [full((op.ResetList,))]
    assert full_all(steps[2:]) == full_all([(op.SetEndOfList, 0), (op.ExecuteList,)])
    assert isinstance(steps[1], bytes)
    assert len(steps[1]) == LIST_BYTES
    real, padding = records(steps[1])
    assert real == full_all(
        [
            (op.listReadyMark,),
            (op.listJumpSpeed, 1310),
            (op.listJumpDelay, 8),
            (op.listJumpTo, 0x8000, 0x8000, 0, 0xFFFF),
        ]
    )
    assert padding == 252
    assert dialect.harmless_packet(EZCAD, FIELD) == steps[1]
    assert dialect.HOME_FROM_UNKNOWN == 0xFFFF


def test_harmless_list_galvoplotter_is_one_packet_of_padding():
    # The name is from when this dialect's harmless packet was galvoplotter's abort() packet,
    # padding only. That left the beam wherever the last list ended, so the next list's
    # first jump, measured from the centre, carried a length that was not true (the
    # galvoplotter oracle's defect D1). Ruling 5: every list ends with a jump to the centre.
    # The packet now jumps home in both dialects, an intended difference from galvoplotter,
    # at the dialect's own jump speed: 2000 * 512 / 1000 = 1024.
    steps = dialect.harmless_list(GALVO, FIELD)
    real, padding = records(steps[1])
    assert full_all([steps[0], steps[2], steps[3]]) == full_all(
        [(op.ResetList,), (op.SetEndOfList, 0), (op.ExecuteList,)]
    )
    assert real == full_all(
        [
            (op.listReadyMark,),
            (op.listJumpSpeed, 1024),
            (op.listJumpDelay, 8),
            (op.listJumpTo, 0x8000, 0x8000, 0, 0xFFFF),
        ]
    )
    assert padding == 252


@pytest.mark.parametrize("settings", [EZCAD, GALVO])
def test_exit_sequence(settings):
    # Two orders differ from the contract's table (StopExecute, Fiber_SetMo(0),
    # WritePort(0), harmless list, Fiber_SetMo(0), WritePort(0)), both by the designer's
    # rulings of 2026-11-16. Ruling 2: the oscillator-off comes before StopExecute. Ruling
    # 4: writing the harmless list over what the board holds is the first thing after the
    # oscillator is off, so the first WritePort(0) has given way to it.
    harmless = dialect.harmless_list(settings, FIELD)
    assert full_all(dialect.exit_sequence(settings, FIELD)) == full_all(
        [
            (op.Fiber_SetMo, 0),
            (op.StopExecute,),
            (op.Fiber_SetMo, 0),
            *harmless,
            (op.Fiber_SetMo, 0),
            (op.WritePort, 0),
        ]
    )


def test_preview_before_and_head_ezcad_are_ezcad2s_red_light():
    # blobs `start`: WritePort(0x0100), ResetList; then ReadyMark, JumpSpeed and MarkSpeed both
    # at the preview speed (0x05F6 = 1526 for 3000 mm/s), the four delays at 0, jumps only.
    assert full_all(dialect.preview_before(EZCAD)) == full_all(
        [(op.WritePort, 0x0100), (op.ResetList,)]
    )
    settings = ControllerSettings(dialect="ezcad", preview_speed_mm_s=3000.0)
    assert full_all(dialect.preview_head(settings, CAPTURE_FIELD)) == full_all(
        [
            (op.listReadyMark,),
            (op.listJumpSpeed, 0x05F6),
            (op.listMarkSpeed, 0x05F6),
            (op.listLaserOnDelay, 0, 0),
            (op.listLaserOffDelay, 0),
            (op.listPolygonDelay, 0),
            (op.listJumpDelay, 0),
        ]
    )


def test_preview_before_and_head_galvoplotter():
    # galvoplotter lighting_configuration() then light(): ResetList; ReadyMark, WritePort with
    # the light bit, JumpSpeed (3000 * 512 / 1000 = 1536), JumpDelay 8, then jumps.
    assert full_all(dialect.preview_before(GALVO)) == full_all([(op.ResetList,)])
    assert full_all(dialect.preview_head(GALVO, FIELD)) == full_all(
        [
            (op.listReadyMark,),
            (op.listWritePort, 0x0100),
            (op.listJumpSpeed, 1536),
            (op.listJumpDelay, 8),
        ]
    )


CAPTURE_SETTINGS = ControllerSettings(
    dialect="ezcad",
    laser_on_delay_us=-100,
    laser_off_delay_us=100,
    polygon_delay_us=100,
    jump_delay=8,
    jump_speed_mm_s=2000.0,
)


def test_chunk_head_ezcad_is_ezcad2s_mark_list_head():
    # ThreeOvals.pcap, the mark list (report 03 section 1.4): ReadyMark, QSwitchPeriod 1000,
    # MarkCurrent 0x7FF, JumpSpeed 1017, MarkSpeed 254, LaserOnDelay 100/0x8000,
    # LaserOffDelay 100, PolygonDelay 10, JumpDelay 8. Power 49.99 % lands on 0x7FF (50 % would
    # round to 0x800).
    #
    # Changed by lmc D1 (the designer's ruling 1 of 2026-11-16): EZCAD2's head is followed
    # here by the oscillator-on and its wait (FiberOpenMO 1, DelayTime 800), which EZCAD2
    # sends after the shape's first jump. The first nine commands are still EZCAD2's.
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): the head now has the order of
    # EZCAD2's on this B4 (A12, the next test). The open-oscillator wait, DelayTime 800,
    # stands right after ReadyMark, and there is no FiberOpenMO. The intended difference from
    # ThreeOvals.pcap: the host's oscillator-on and the wait at the head of the list. On
    # Balor's board EZCAD2 sent FiberOpenMO 1 and DelayTime 800 in the list, after each
    # shape's first jump. The eight parameter words are still EZCAD2's, and the whole head
    # is still written out word for word, so this is as strict as before.
    params = LaserParams(power_pct=49.99, speed_mm_s=500.0, frequency_khz=20.0)
    assert full_all(dialect.chunk_head(params, CAPTURE_SETTINGS, CAPTURE_FIELD)) == full_all(
        [
            (op.listReadyMark,),
            (op.listDelayTime, 800),
            (op.listQSwitchPeriod, 0x03E8),
            (op.listMarkCurrent, 0x07FF),
            (op.listJumpSpeed, 0x03F9),
            (op.listMarkSpeed, 0x00FE),
            (op.listLaserOnDelay, 0x0064, 0x8000),
            (op.listLaserOffDelay, 0x0064),
            (op.listPolygonDelay, 0x000A),
            (op.listJumpDelay, 0x0008),
        ]
    )


# EZCAD2's mark list for the A8 square on this B4: its first ten records (A12, the
# commissioning recording of 2026-11-17, the list sent at 22:56:17.93). The open-oscillator
# wait stands right after ReadyMark, and there is no FiberOpenMO. Then came the jump to the
# first point, the four marks, DelayTime 30 and the jump to the centre.
A12_A8_HEAD = [
    (op.listReadyMark,),
    (op.listDelayTime, 800),
    (op.listQSwitchPeriod, 666),
    (op.listMarkCurrent, 4094),
    (op.listJumpSpeed, 2684),
    (op.listMarkSpeed, 671),
    (op.listLaserOnDelay, 300, 0x8000),
    (op.listLaserOffDelay, 100),
    (op.listPolygonDelay, 10),
    (op.listJumpDelay, 50),
]

# Settings that give the A12 list's words: laser-on delay -300 us, laser-off 100 us,
# polygon 100 us, jump delay 50, jump speed 4000 mm/s, open-oscillator wait 8 ms.
A12_SETTINGS = ControllerSettings(
    dialect="ezcad",
    laser_on_delay_us=-300,
    laser_off_delay_us=100,
    polygon_delay_us=100,
    jump_delay=50,
    jump_speed_mm_s=4000.0,
    open_mo_delay_ms=8.0,
)


def test_chunk_head_ezcad_is_the_b4s_own_mark_list_head():
    # Added 2026-11-18 (the oscillator, EZCAD2's way): the ezcad head follows EZCAD2 on this
    # B4 record for record (A12). On the B4's 125 mm field (524.288 units per mm) at 1.28 ms
    # a count, 4000 mm/s is 2684.35, cut to 2684, and 1000 mm/s is 671.09, cut to 671.
    # EZCAD2's frequency and power words are one count under ours, which is accepted
    # (A12): at 30 kHz and 100 % ours are 667 and 4095, EZCAD2's 666 and 4094. So the test
    # asks for 30.03 kHz and 99.98 %, which land on EZCAD2's own words.
    params = LaserParams(power_pct=99.98, speed_mm_s=1000.0, frequency_khz=30.03)
    head = dialect.chunk_head(params, A12_SETTINGS, FieldCalibration())
    assert full_all(head) == full_all(A12_A8_HEAD)
    assert dialect.qswitch_period(30.0) == 667
    assert dialect.power_word(100.0) == 4095


def test_chunk_head_galvoplotter_is_marking_configuration_then_set():
    # galvoplotter marking_configuration() and set(), fibre source, galvos_per_mm 512:
    # ReadyMark, DelayTime 800, WritePort(bit 0), JumpSpeed 1024, MarkCurrent 2048,
    # QSwitchPeriod 667, MarkSpeed 256, the three delays, then goto()'s JumpDelay 8.
    # One command is ours (ruling 1): listFiberOpenMO(1) in front of the opening wait,
    # where galvoplotter has sent the single command Fiber_SetMo(1) before its list.
    params = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=30.0)
    assert full_all(dialect.chunk_head(params, GALVO, FIELD)) == full_all(
        [
            (op.listReadyMark,),
            (op.listFiberOpenMO, 1),
            (op.listDelayTime, 800),
            (op.listWritePort, 0x0001),
            (op.listJumpSpeed, 1024),
            (op.listMarkCurrent, 2048),
            (op.listQSwitchPeriod, 667),
            (op.listMarkSpeed, 256),
            (op.listLaserOnDelay, 100, 0),
            (op.listLaserOffDelay, 100),
            (op.listPolygonDelay, 100, 0),
            (op.listJumpDelay, 8),
        ]
    )


def test_chunk_head_refuses_parameters_that_cannot_be_sent():
    with pytest.raises(PlanError):
        dialect.chunk_head(
            LaserParams(power_pct=120.0, speed_mm_s=500.0, frequency_khz=30.0), GALVO, FIELD
        )


@pytest.mark.parametrize("settings", [EZCAD, GALVO])
def test_chunk_head_refuses_a_pulse_width(settings):
    # A pulse width is for MOPA sources; its list command (0x8026) is never sent.
    params = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=30.0, pulse_width_ns=4)
    with pytest.raises(PlanError):
        dialect.chunk_head(params, settings, FIELD)


def test_oscillator_open_is_in_the_list_in_ezcad_and_before_it_in_galvoplotter():
    # ThreeOvals.pcap: FiberOpenMO 1, DelayTime 800 after each shape's first jump, before
    # its marks. Changed by lmc D1 (the designer's ruling 1 of 2026-11-16): the ezcad
    # dialect now opens the oscillator at the head of the list, before the first jump, as
    # the galvoplotter dialect does, so nothing follows the first jump in either dialect.
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): in ezcad the host opens the
    # oscillator, with chunk_open, exactly Fiber_SetMo(1), as EZCAD2 does on this B4 (A12).
    # The list holds no FiberOpenMO. Its wait, DelayTime 800, stands right after ReadyMark,
    # where EZCAD2 has it on this B4, and still nothing follows the first jump. As strict as
    # before: the wait's place and value are pinned, and so is the one command that opens
    # the oscillator; and now also that no FiberOpenMO is in the head at all.
    assert dialect.oscillator_open(EZCAD) == ()
    head = dialect.chunk_head(LaserParams(50.0, 500.0, 30.0), EZCAD, FIELD)
    assert full_all(head[:2]) == full_all([(op.listReadyMark,), (op.listDelayTime, 800)])
    assert all(command[0] != op.listFiberOpenMO for command in head)
    assert dialect.chunk_open(EZCAD) == ((op.Fiber_SetMo, 1),)
    # The name describes the two references. galvoplotter itself opens the oscillator with
    # the single command Fiber_SetMo(1) before its list. Ruling 1 of 2026-11-16: the link
    # never sends a single command that opens the oscillator; in this dialect the list
    # opens it, at its head (see the chunk-head test), so nothing more follows the first
    # jump, and no single command of a chunk can emit. (Since 2026-11-18 ruling 1 holds in
    # galvoplotter only.)
    assert dialect.oscillator_open(GALVO) == ()
    head = dialect.chunk_head(LaserParams(50.0, 500.0, 30.0), GALVO, FIELD)
    assert full_all(head[1:3]) == full_all([(op.listFiberOpenMO, 1), (op.listDelayTime, 800)])
    for settings in (EZCAD, GALVO):
        singles = (*dialect.chunk_before(settings), *dialect.chunk_arm(settings))
        assert all(command[0] != op.Fiber_SetMo for command in singles)


@pytest.mark.parametrize("settings", [EZCAD, GALVO])
def test_oscillator_close_is_end_delay_then_oscillator_off_in_the_list(settings):
    # ThreeOvals.pcap: DelayTime 30, FiberOpenMO 0 after each shape. In galvoplotter this is
    # our addition, so the board drops the oscillator itself.
    if settings.dialect == "ezcad":
        # Changed 2026-11-18 (the oscillator, EZCAD2's way): the name now holds for
        # galvoplotter only. An ezcad list ends as EZCAD2's does on this B4 (A12, the A8
        # square at 22:56:17.93): DelayTime 30 after the last mark, then the jump home, and
        # no FiberOpenMO 0. The intended difference from ThreeOvals.pcap: the host closes the
        # oscillator, with chunk_after, Fiber_SetMo(0), once the list has ended. Both are
        # pinned exactly, as raw words, as the in-list oscillator-off was.
        assert dialect.oscillator_close(settings) == ((op.listDelayTime, 30),)
        assert dialect.chunk_after(settings) == ((op.Fiber_SetMo, 0),)
        return
    assert full_all(dialect.oscillator_close(settings)) == full_all(
        [(op.listDelayTime, 30), (op.listFiberOpenMO, 0)]
    )


def test_chunk_tail_jumps_home_only_at_the_end_of_an_ezcad_job():
    # ThreeOvals.pcap ends its list with JumpTo 8000 8000 after the last FiberOpenMO 0.
    # The name is from when only the last chunk of an ezcad job did that. Ruling 5 of
    # 2026-11-16: every list ends with a jump to the centre, so that the next list starts
    # from a known point. Every chunk, in both dialects.
    end = (0x8000 + 3, 0x8000 + 4)
    for settings in (EZCAD, GALVO):
        assert full_all(dialect.chunk_tail(settings, end)) == full_all(
            [(op.listJumpTo, 0x8000, 0x8000, 0, 5)]
        )
        assert full_all(dialect.chunk_tail(settings, (0x8000, 0x8000))) == full_all(
            [(op.listJumpTo, 0x8000, 0x8000, 0, 0)]
        )


def test_chunk_before_and_after():
    # EZCAD2 resets the list before a job (ThreeOvals.pcap). galvoplotter's
    # marking_configuration() sends ResetList, WritePort(bit 0), Fiber_SetMo(1) before its
    # upload. Ours: ResetList alone before the upload in both dialects; WritePort(bit 0)
    # once the whole chunk is in the board (chunk_arm); and never Fiber_SetMo(1) (ruling 1:
    # the list opens the oscillator itself). After a galvoplotter list the oscillator is
    # switched off once more by a single command.
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): after an ezcad chunk the host now
    # closes the oscillator with Fiber_SetMo(0), as EZCAD2 does on this B4 once its list has
    # ended (A12). Until then it sent nothing. It is pinned exactly, as raw words, as the
    # empty sequence was. "Never Fiber_SetMo(1)" now holds in galvoplotter only: in ezcad it
    # is chunk_open (the next test).
    assert full_all(dialect.chunk_before(EZCAD)) == full_all([(op.ResetList,)])
    assert full_all(dialect.chunk_before(GALVO)) == full_all([(op.ResetList,)])
    assert dialect.chunk_arm(EZCAD) == ()
    assert full_all(dialect.chunk_arm(GALVO)) == full_all([(op.WritePort, 0x0001)])
    assert dialect.chunk_after(EZCAD) == ((op.Fiber_SetMo, 0),)
    assert full_all(dialect.chunk_after(GALVO)) == full_all([(op.Fiber_SetMo, 0)])


def test_chunk_open_is_the_hosts_oscillator_on_in_ezcad_and_nothing_in_galvoplotter():
    # Added 2026-11-18 (the oscillator, EZCAD2's way). EZCAD2 on this B4 opens the
    # oscillator with the single command Fiber_SetMo(1) just before each mark list (A12: at
    # 22:55:29.96, 22:56:17.93, 22:58:04.67 and 23:17:57.73). In ezcad chunk_open is that one
    # command, exactly, as raw words. SafeLink sends it as the very last write before a
    # chunk's ExecuteList, and refuses a dialect that says anything else. In galvoplotter the
    # list opens the oscillator itself, so there is nothing. An unknown dialect is refused,
    # not taken as one that opens nothing.
    assert dialect.chunk_open(EZCAD) == ((op.Fiber_SetMo, 1),)
    assert dialect.chunk_open(GALVO) == ()
    ((opcode, *params),) = dialect.chunk_open(EZCAD)
    assert op.classify(opcode, params).emission_capable
    with pytest.raises(ConfigError):
        dialect.chunk_open(ControllerSettings(dialect="lightburn"))  # type: ignore[arg-type]


@pytest.mark.parametrize("settings", [EZCAD, GALVO])
def test_chunk_after_is_the_oscillator_off_alone_in_both_dialects(settings):
    # Added 2026-11-18 (the oscillator, EZCAD2's way). In ezcad this is what closes the
    # oscillator that chunk_open opened, as EZCAD2 sends Fiber_SetMo(0) once its list has
    # ended on this B4 (A12: about 54 ms after the A8 square began). In galvoplotter it
    # closes it once more, after the list has closed it itself. Exactly this, as raw words:
    # SafeLink refuses a dialect whose chunk_after is anything else.
    assert dialect.chunk_after(settings) == ((op.Fiber_SetMo, 0),)
    ((opcode, *params),) = dialect.chunk_after(settings)
    assert not op.classify(opcode, params).emission_capable


def test_before_the_first_chunk():
    # Red pointer off, then the source status EZCAD2 reads before every job (blobs `mark_prefix`).
    assert full_all(dialect.before_first_chunk(EZCAD)) == full_all(
        [(op.WritePort, 0), (op.Fiber_GetStMO_AP,)]
    )
    assert dialect.before_first_chunk(GALVO) == ()


def test_after_the_last_chunk():
    # EZCAD2 after a mark: WritePort(0), Fiber_SetMo(0), GetMarkTime(3) (blobs `mark_suffix`,
    # ThreeOvals.pcap). galvoplotter's initial_configuration(): Fiber_SetMo(0), WritePort,
    # GetMarkTime(3). Neither writes anything over its list. Ruling 4 of 2026-11-16: after a
    # job ends, writing the harmless list over the last chunk is the first thing after the
    # oscillator is off, before anything else that can fail (the chunk could be run again
    # by a hardware input for as long as it is in the board's memory). So both dialects now
    # send the same: oscillator off; ResetList, the harmless packet, SetEndOfList; the mark
    # time, asked while it is still the chunk's; ExecuteList; outputs off.
    for settings in (EZCAD, GALVO):
        reset, packet, commit, execute = dialect.harmless_list(settings, FIELD)
        assert full_all(dialect.after_last_chunk(settings, FIELD)) == full_all(
            [
                (op.Fiber_SetMo, 0),
                reset,
                packet,
                commit,
                (op.GetMarkTime, 3),
                execute,
                (op.WritePort, 0),
            ]
        )


@pytest.mark.parametrize("settings", [EZCAD, GALVO])
def test_no_sequence_outside_a_mark_chunk_can_emit(settings):
    # The head of a mark chunk is not among them: in the galvoplotter dialect it holds the
    # chunk's oscillator-on (the next test). Nor is chunk_open: since 2026-11-18 it is the
    # ezcad chunk's oscillator-on (test_no_single_command_but_the_ezcad_chunk_open_can_emit).
    sequences = {
        "safe_state": dialect.safe_state(settings),
        "identify": dialect.identify(settings),
        "init": dialect.init(settings, _table()),
        "harmless": dialect.harmless_list(settings, FIELD),
        "exit": dialect.exit_sequence(settings, FIELD),
        "preview_before": dialect.preview_before(settings),
        "preview_head": dialect.preview_head(settings, FIELD),
        "before_first_chunk": dialect.before_first_chunk(settings),
        "after_last_chunk": dialect.after_last_chunk(settings, FIELD),
        "chunk_before": dialect.chunk_before(settings),
        "chunk_arm": dialect.chunk_arm(settings),
        "chunk_after": dialect.chunk_after(settings),
        "chunk_tail": dialect.chunk_tail(settings, (0x8000 + 3, 0x8000 + 4)),
        "oscillator_close": dialect.oscillator_close(settings),
    }
    for name, steps in sequences.items():
        for step in steps:
            commands = records(step)[0] if isinstance(step, bytes) else [full(step)]
            for command in commands:
                assert not op.classify(command[0], command[1:]).emission_capable, (name, command)
                assert not op.classify(command[0], command[1:]).never, (name, command)


def test_only_the_galvoplotter_chunk_before_and_the_ezcad_oscillator_open_can_emit():
    # The name is from when the galvoplotter dialect opened the oscillator with the single
    # command Fiber_SetMo(1) in chunk_before. Ruling 1 of 2026-11-16: no single command
    # ever opens the oscillator. In each dialect exactly one command of a chunk can emit by
    # itself, and it is in the list: listFiberOpenMO(1), at the head in both dialects (in
    # ezcad after the first jump until lmc D1, which moved it and so changed the ezcad line
    # at the end of this test). (The marks are the compiler's, not this module's.)
    #
    # Changed 2026-11-18 (the oscillator, EZCAD2's way): in each dialect still exactly one
    # command of a chunk can emit by itself. In galvoplotter it is listFiberOpenMO(1) at the
    # head of the list, as before. In ezcad it is the host's chunk_open, exactly
    # Fiber_SetMo(1), as EZCAD2 sends it on this B4 (A12), and nothing in the list can emit
    # but the marks. The ezcad list is now looked at whole, its end included, so this is
    # stricter than before.
    params = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=30.0)

    def emitting(steps):
        return full_all(
            step for step in steps if op.classify(step[0], full(step)[1:]).emission_capable
        )

    in_list = full_all([(op.listFiberOpenMO, 1)])
    for settings in (EZCAD, GALVO):
        singles = (
            *dialect.before_first_chunk(settings),
            *dialect.chunk_before(settings),
            *dialect.chunk_arm(settings),
            *dialect.chunk_after(settings),
        )
        assert emitting(singles) == []
        in_the_list = (
            *dialect.chunk_head(params, settings, FIELD),
            *dialect.oscillator_open(settings),
        )
        if settings.dialect == "ezcad":
            whole_list = (
                *in_the_list,
                *dialect.oscillator_close(settings),
                *dialect.chunk_tail(settings, (0x8000 + 3, 0x8000 + 4)),
            )
            assert emitting(whole_list) == []
            assert dialect.chunk_open(settings) == ((op.Fiber_SetMo, 1),)
            assert emitting(dialect.chunk_open(settings)) == full_all([(op.Fiber_SetMo, 1)])
            continue
        assert emitting(in_the_list) == in_list
    assert emitting(dialect.oscillator_open(EZCAD)) == []
    assert emitting(dialect.chunk_head(params, EZCAD, FIELD)) == []
    assert emitting(dialect.chunk_head(params, GALVO, FIELD)) == in_list


def test_no_single_command_but_the_ezcad_chunk_open_can_emit():
    # Added 2026-11-18 (the oscillator, EZCAD2's way). In ezcad the host now opens the
    # oscillator for each chunk with one single command, chunk_open's Fiber_SetMo(1) (A12).
    # It must be the only single command in either dialect that can emit. Every other
    # sequence of single commands this module makes stays free of it in both dialects,
    # Fiber_SetMo with any word but 0 included. (List packets are the tests above.)
    found = []
    for settings in (EZCAD, GALVO):
        sequences = {
            "safe_state": dialect.safe_state(settings),
            "identify": dialect.identify(settings),
            "init": dialect.init(settings, _table()),
            "init without a table": dialect.init(settings, None),
            "harmless": dialect.harmless_list(settings, FIELD),
            "exit": dialect.exit_sequence(settings, FIELD),
            "preview_before": dialect.preview_before(settings),
            "before_first_chunk": dialect.before_first_chunk(settings),
            "chunk_before": dialect.chunk_before(settings),
            "chunk_arm": dialect.chunk_arm(settings),
            "chunk_open": dialect.chunk_open(settings),
            "chunk_after": dialect.chunk_after(settings),
            "after_last_chunk": dialect.after_last_chunk(settings, FIELD),
        }
        for name, steps in sequences.items():
            for step in steps:
                if isinstance(step, bytes):
                    continue
                command = full(step)
                if op.classify(command[0], command[1:]).emission_capable:
                    found.append((settings.dialect, name, command))
    assert found == [("ezcad", "chunk_open", full((op.Fiber_SetMo, 1)))]
