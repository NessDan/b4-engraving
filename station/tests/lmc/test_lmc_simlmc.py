"""Tests for laserstation.lmc.simlmc, the simulated controller.

Every safety test of the station runs against this simulator, so these tests pin down what
it does, number by number, against what the research found on the real board. Values
marked "CAP" are from Balor's recordings of EZCAD2's own USB traffic (research reports 01
to 03), re-checked against that data when the simulator was written. No test here touches
USB: the simulator is a Python object driven on virtual time.
"""

from __future__ import annotations

import math

import pytest

from laserstation.errors import (
    ControllerError,
    ControllerNotFound,
    ControllerProtocolError,
    ControllerTimeout,
)
from laserstation.lmc import opcodes as op
from laserstation.lmc.packets import (
    LIST_COMMANDS,
    STATUS_BUSY,
    STATUS_READY,
    build_packets,
    decode_reply,
    encode_command,
)
from laserstation.lmc.simlmc import (
    DISTANCE_WORD,
    EXECUTE_BEFORE_INIT,
    EXECUTE_WHILE_RUNNING,
    FORBIDDEN_OPCODE,
    LONGEST_DISTANCE_WORD,
    MARK_WITH_MO_OFF,
    MO_ON_AT_IDLE,
    NO_SPEED,
    OVERFLOW,
    REMARK,
    RESET_WHILE_RUNNING,
    STOP_MID_VECTOR,
    WRITE_NOT_READY,
    SimChange,
    SimClock,
    SimFaults,
    SimLmc,
    SimOptions,
    SimRecord,
)
from laserstation.lmc.transport import Transport

C = 0x8000
"""The centre of the field, on both axes."""

PEDAL = 14
"""The input bit these tests wire to the board's ReMark input."""

INIT = (
    (op.EzcadReset,),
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
    (op.Fiber_GetStMO_AP,),
    (op.WritePort, 0),
    (op.EnableZ,),
    (op.WriteAnalogPort1, 0x7FF),
    (op.EnableZ,),
)
"""The init sequence of the contract's ``ezcad`` dialect, with no correction table."""


# ------------------------------------------------------------------------------ helpers


def new_sim(options=None, faults=None):
    clock = SimClock()
    sim = SimLmc(clock, options or SimOptions(), faults or SimFaults())
    sim.open()
    return clock, sim


def send(sim, opcode, *params):
    """One single command and its reply, decoded."""
    sim.write(encode_command(opcode, *params))
    return decode_reply(sim.read())


def initialise(sim):
    for command in INIT:
        send(sim, *command)


def upload(sim, commands):
    """ResetList, then every packet of the list, each committed and given time to settle."""
    send(sim, op.ResetList)
    for packet in build_packets(commands):
        sim.write(packet)
        send(sim, op.SetEndOfList, 0)
        sim.clock.sleep(0.001)


def start(sim, commands):
    """Upload the list and execute it. Returns the virtual time it started."""
    upload(sim, commands)
    started = sim.clock.now()
    send(sim, op.ExecuteList)
    return started


def raw_packet(commands):
    """A packet of exactly 256 commands, with no padding and so no end marker."""
    assert len(commands) == LIST_COMMANDS
    return b"".join(encode_command(*command) for command in commands)


def moves(opcode, start_point, points):
    """Jumps or marks through ``points``, each with angle 0 and its true distance word."""
    commands = []
    previous = start_point
    for x, y in points:
        distance = min(round(math.hypot(x - previous[0], y - previous[1])), 0xFFFF)
        commands.append((opcode, x, y, 0, distance))
        previous = (x, y)
    return commands


def chunk(points):
    """A small mark list that opens and closes the oscillator itself, in the shape the
    ``ezcad`` dialect had until 2026-11-18 (it is EZCAD2's on Balor's board): parameters,
    jump, MO on, wait, marks, end delay, MO off. It starts from the centre."""
    return [
        (op.listReadyMark,),
        (op.listQSwitchPeriod, 667),
        (op.listMarkCurrent, 2048),
        (op.listJumpSpeed, 1000),
        (op.listMarkSpeed, 500),
        (op.listLaserOnDelay, 100, 0x8000),
        (op.listLaserOffDelay, 100),
        (op.listPolygonDelay, 10),
        (op.listJumpDelay, 8),
        *moves(op.listJumpTo, (C, C), points[:1]),
        (op.listFiberOpenMO, 1),
        (op.listDelayTime, 800),
        *moves(op.listMarkTo, points[0], points[1:]),
        (op.listDelayTime, 30),
        (op.listFiberOpenMO, 0),
    ]


SQUARE = [(C, C), (C + 2000, C), (C + 2000, C + 2000), (C, C + 2000), (C, C)]
HARMLESS = [(op.listJumpTo, C, C, 0, 0)]


def kinds(sim, kind):
    return len(sim.flags_of(kind))


# ---------------------------------------------------------------------------- the clock


def test_clock_starts_where_told_and_moves_only_when_it_sleeps():
    clock = SimClock(5.0)
    assert clock.now() == 5.0
    clock.sleep(0.5)
    clock.sleep(0)
    assert clock.now() == 5.5


@pytest.mark.parametrize("bad", [-0.001, math.nan, math.inf, True, "1", None])
def test_clock_refuses_a_sleep_that_is_not_a_finite_non_negative_number(bad):
    clock = SimClock()
    with pytest.raises(ValueError, match="sleep"):
        clock.sleep(bad)
    assert clock.now() == 0.0


def test_clock_refuses_a_start_that_is_not_finite():
    with pytest.raises(ValueError, match="start"):
        SimClock(math.nan)


# ------------------------------------------------------------------- options and faults


@pytest.mark.parametrize(
    "kwargs",
    [
        {"capacity_packets": 0},
        {"capacity_packets": 1.5},
        {"ready_clear_s": -1e-6},
        {"transfer_s": math.nan},
        {"speed_tick_ms": 0},
        {"jump_delay_unit_us": -10.0},
        {"polygon_delay_unit_us": math.inf},
        {"underrun": "loop"},
        {"stop_mid_vector": "maybe"},
        {"serial": (1,)},
        {"serial": (1, 0x10000)},
        {"idle_inputs": 0x10000},
        {"remark_bit": 16},
        {"remark_bit": True},
        {"remark_active_level": 2},
        {"power_on_mo": 1},
        {"power_on_port": -1},
    ],
)
def test_options_refuse_values_that_make_no_sense(kwargs):
    with pytest.raises(ValueError, match="must"):
        SimOptions(**kwargs)


@pytest.mark.parametrize("limit", [0, -1, 1.5, True, "10"])
def test_a_record_limit_that_is_not_a_positive_whole_number_is_refused(limit):
    with pytest.raises(ValueError, match="must"):
        SimOptions(records_limit=limit)


def test_by_default_every_transfer_is_kept_for_ever():
    # Tests read the whole record; the bound is for long-running simulated service only.
    assert SimOptions().records_limit is None
    _clock, sim = new_sim()
    for _ in range(5000):
        send(sim, op.ReadPort)
    assert len(sim.records) == 5000


def test_with_a_record_limit_only_the_last_transfers_are_kept():
    # A bug the station-service builders found (the fourth list of the 2026-11-16 review):
    # the simulator kept every transfer for ever, about 69 MB an hour while the simulated
    # laser is on, so stationd in simulated mode would be killed by its memory limit after
    # about nine hours. records_limit keeps a ring of the last N.
    _clock, sim = new_sim(SimOptions(records_limit=10))
    for step in range(25):
        send(sim, op.WritePort, step)
    assert len(sim.records) == 10
    assert [record.data[0] for record in sim.records] == list(range(15, 25))
    assert sim.write_count == 25
    sim.vanish()
    for _ in range(12):
        with pytest.raises(ControllerError):
            sim.write(encode_command(op.ReadPort))
    assert len(sim.lost_writes) == 10  # the writes that never arrived: the same ring


def test_the_defaults_are_the_researched_values_and_the_harder_unknowns():
    options = SimOptions()
    assert options.capacity_packets == 680
    assert options.ready_clear_s == 0.0005
    assert options.speed_tick_ms == 1.28
    assert options.jump_delay_unit_us == 10.0
    assert options.polygon_delay_unit_us == 10.0
    assert options.underrun == "wait"
    assert options.stop_mid_vector == "finish"
    assert options.serial == (0x0007, 0x0006)
    assert options.idle_inputs == 0xFFFA
    assert options.remark_bit is None
    assert options.transfer_s == 0.0
    assert options.power_on_mo is True
    assert options.power_on_port == 0xFFFF


def test_at_power_on_the_oscillator_is_on_and_every_output_high_unless_told_otherwise():
    # Nobody knows the board's state before the first command (report 10, section 3).
    sim = SimLmc(SimClock())
    assert sim.mo_on
    assert sim.port_word == 0xFFFF
    sim = SimLmc(SimClock(), SimOptions(power_on_mo=False, power_on_port=0))
    assert not sim.mo_on
    assert sim.port_word == 0
    assert sim.mo_log == ()
    assert sim.port_log == ()


# ------------------------------------------------------------------- transport behaviour


def test_simlmc_is_a_transport_and_checks_writes_like_usb_transport():
    sim = SimLmc(SimClock())
    assert isinstance(sim, Transport)
    assert not sim.is_open
    with pytest.raises(ControllerError, match="not open"):
        sim.write(encode_command(op.ReadPort))
    with pytest.raises(ControllerError, match="not open"):
        sim.read()
    sim.open()
    with pytest.raises(ControllerError, match="already open"):
        sim.open()
    for bad in (bytearray(12), bytes(11), bytes(3073), "x" * 12):
        with pytest.raises(ValueError, match="A write"):
            sim.write(bad)
    assert sim.is_open
    assert sim.records == ()
    sim.close()
    sim.close()
    assert not sim.is_open


def test_every_delivered_write_is_recorded_in_order_with_its_virtual_time():
    clock, sim = new_sim()
    send(sim, op.ReadPort)
    clock.sleep(0.25)
    packet = build_packets([(op.listJumpTo, C, C, 0, 0)])[0]
    sim.write(packet)
    send(sim, op.SetEndOfList, 0)
    assert sim.records == (
        SimRecord(0.0, "single", op.ReadPort, (0, 0, 0, 0, 0)),
        SimRecord(0.25, "list", None, packet),
        SimRecord(0.25, "single", op.SetEndOfList, (0, 0, 0, 0, 0)),
    )
    assert sim.write_count == 3
    assert sim.read_count == 2


def test_transfer_time_option_moves_the_clock_on_each_transfer():
    clock, sim = new_sim(SimOptions(transfer_s=0.0001))
    send(sim, op.ReadPort)
    assert clock.now() == pytest.approx(0.0002)


# ---------------------------------------------------------------------- replies (CAP)


def test_idle_status_and_identity_replies_match_the_recording():
    _, sim = new_sim()
    assert send(sim, op.GetSerialNo) == (0, 0x0007, 0x0006, 0x0220)
    assert send(sim, op.GetVersion, 1) == (0, 0x4C02, 0x0009, 0x0220)
    assert send(sim, op.GetVersion, 0) == (0, 0x4C02, 0x0009, 0x0220)
    assert send(sim, op.Fiber_GetStMO_AP) == (0, 0x0241, 0, 0x0220)
    assert send(sim, op.ReadPort) == (0, 0xFFFA, 0, 0x0220)
    assert send(sim, op.GetPositionXY) == (0, C, C, 0x0220)


def test_a_command_with_no_data_repeats_the_previous_data_words():
    # The order and the answers are those of EZCAD2's start-up in CAP.
    _, sim = new_sim()
    assert send(sim, op.Fiber_GetStMO_AP)[1:3] == (0x0241, 0)
    assert send(sim, op.EzcadReset)[1:3] == (0x0241, 0)
    assert send(sim, op.WriteCorTable, 1)[1:3] == (0x0241, 0)
    sim.write(encode_command(op.WriteCorLine, 0, 0, 0))
    assert send(sim, op.EnableLaser)[1:3] == (0x0241, 0)
    assert send(sim, op.Fiber_SetMo, 0)[1:3] == (0x0241, 0)
    assert send(sim, op.GetVersion, 0)[1:3] == (0x4C02, 0x0009)
    assert send(sim, op.SetFpkParam2, 0xFFB, 1, 409, 100)[1:3] == (0x4C02, 0x0009)
    assert send(sim, op.WritePort, 0)[1:3] == (0x4C02, 0x0009)
    assert send(sim, op.EnableZ)[1:3] == (0, 0)
    assert send(sim, op.WriteAnalogPort1, 0x7FF)[1:3] == (0, 0)
    assert send(sim, op.ReadPort)[1:3] == (0xFFFA, 0)
    assert send(sim, op.ResetList)[1:3] == (0xFFFA, 0)


def test_serial_is_configurable_and_the_wrong_serial_fault_changes_it():
    _, sim = new_sim(SimOptions(serial=(0x1234, 0x5678)))
    assert send(sim, op.GetSerialNo)[1:3] == (0x1234, 0x5678)
    sim.faults = SimFaults(wrong_serial=True)
    assert send(sim, op.GetSerialNo)[1:3] not in ((0x1234, 0x5678), (0x0007, 0x0006))


def test_write_cor_line_and_list_packets_get_no_reply():
    _, sim = new_sim()
    sim.write(encode_command(op.WriteCorLine, 1, 2, 0))
    with pytest.raises(ControllerTimeout):
        sim.read()
    assert not sim.is_open
    sim.open()
    sim.write(build_packets([])[0])
    with pytest.raises(ControllerTimeout):
        sim.read()


def test_get_mark_time_reports_the_last_list_in_10_us_counts_low_word_first():
    clock, sim = new_sim()
    assert send(sim, op.GetMarkTime, 3)[1:3] == (0, 0)
    start(sim, [(op.listDelayTime, 22642)])
    clock.sleep(0.3)
    # CAP: 0x5872 counts, 226.42 ms, after a list that kept the board busy that long.
    assert send(sim, op.GetMarkTime, 3) == (0, 0x5872, 0, 0x0220)
    start(sim, [(op.listDelayTime, 60000), (op.listDelayTime, 60000)])
    clock.sleep(1.3)
    assert send(sim, op.GetMarkTime, 3)[1:3] == (0xD4C0, 0x0001)  # 1.2 s = 0x1D4C0
    assert send(sim, op.GetMarkTime, 0)[1:3] == (0, 0)


def test_get_position_reports_where_the_list_left_the_mirrors():
    clock, sim = new_sim()
    start(sim, [(op.listJumpSpeed, 1000), *moves(op.listJumpTo, (C, C), [(0x9B9C, 0x6617)])])
    clock.sleep(0.1)
    assert send(sim, op.GetPositionXY)[1:3] == (0x9B9C, 0x6617)
    assert sim.position == (0x9B9C, 0x6617)


# --------------------------------------------------------------------- READY and BUSY


def test_ready_is_clear_for_half_a_millisecond_after_each_commit():
    clock, sim = new_sim()
    send(sim, op.ResetList)
    sim.write(build_packets(HARMLESS)[0])
    assert send(sim, op.SetEndOfList, 0)[3] == 0x0200
    clock.sleep(0.00049)
    assert send(sim, op.ReadPort)[3] == 0x0200
    assert not sim.ready
    clock.sleep(0.00002)
    assert send(sim, op.ReadPort)[3] == 0x0220
    assert sim.ready


def test_execute_list_shows_busy_in_its_own_reply_and_the_list_ends_at_its_end_marker():
    clock, sim = new_sim()
    send(sim, op.ResetList)
    sim.write(build_packets([(op.listDelayTime, 100)])[0])  # 1 ms
    send(sim, op.SetEndOfList, 0)
    assert send(sim, op.ExecuteList)[3] == 0x0204  # READY still clear, as in CAP
    clock.sleep(0.0006)
    assert send(sim, op.ReadPort)[3] == 0x0224
    clock.sleep(0.0003)
    assert sim.running
    clock.sleep(0.0002)
    assert send(sim, op.ReadPort)[3] == 0x0220
    assert not sim.running
    assert not sim.busy


def test_stop_execute_clears_busy_in_its_own_reply():
    clock, sim = new_sim()
    start(sim, [(op.listDelayTime, 60000)])
    clock.sleep(0.1)
    assert sim.busy
    assert send(sim, op.StopExecute)[3] == 0x0220
    clock.sleep(1.0)
    assert not sim.running
    assert send(sim, op.GetMarkTime, 3)[1] == 10000  # stopped after 0.1 s


# ------------------------------------------------------------------------ list memory


def test_only_committed_commands_run():
    clock, sim = new_sim()
    send(sim, op.ResetList)
    sim.write(build_packets([(op.listJumpSpeed, 1000), *moves(op.listJumpTo, (C, C), [(C, 0)])])[0])
    assert sim.pending_packets == 1
    assert sim.memory == ()
    started = clock.now()
    send(sim, op.ExecuteList)
    clock.sleep(0.01)
    assert sim.position == (C, C)
    assert sim.underruns == (started,)
    send(sim, op.SetEndOfList, 0)
    clock.sleep(0.1)
    assert sim.position == (C, 0)
    assert not sim.running


def test_more_packets_may_be_committed_while_a_list_runs():
    clock, sim = new_sim()
    first = [(op.listJumpSpeed, 1000), (op.listJumpDelay, 10)] + [(op.listJumpTo, C, C, 0, 0)] * 254
    send(sim, op.ResetList)
    sim.write(raw_packet(first))
    send(sim, op.SetEndOfList, 0)
    clock.sleep(0.001)
    send(sim, op.ExecuteList)
    clock.sleep(0.001)
    sim.write(build_packets(moves(op.listJumpTo, (C, C), [(C + 100, C)]))[0])
    send(sim, op.SetEndOfList, 0)
    clock.sleep(0.1)
    assert sim.position == (C + 100, C)
    assert not sim.running
    assert sim.underruns == ()


def test_list_memory_has_a_capacity_and_ready_stays_clear_while_it_is_full():
    clock, sim = new_sim(SimOptions(capacity_packets=2))
    send(sim, op.ResetList)
    for _ in range(2):
        sim.write(build_packets(HARMLESS)[0])
        send(sim, op.SetEndOfList, 0)
        clock.sleep(0.01)
    assert not send(sim, op.ReadPort)[3] & STATUS_READY
    sim.write(build_packets(HARMLESS)[0])
    assert kinds(sim, OVERFLOW) == 1
    assert sim.pending_packets == 0
    assert len(sim.memory) == 2 * LIST_COMMANDS
    send(sim, op.ResetList)
    assert send(sim, op.ReadPort)[3] & STATUS_READY


def test_a_packet_written_while_ready_is_clear_is_flagged_and_kept():
    _, sim = new_sim()
    send(sim, op.ResetList)
    sim.write(build_packets(HARMLESS)[0])
    send(sim, op.SetEndOfList, 0)
    sim.write(build_packets(HARMLESS)[0])
    assert kinds(sim, WRITE_NOT_READY) == 1
    assert sim.pending_packets == 1


def test_reset_list_empties_memory():
    _, sim = new_sim()
    upload(sim, chunk(SQUARE))
    sim.write(build_packets(HARMLESS)[0])
    assert sim.memory_can_emit
    send(sim, op.ResetList)
    assert sim.memory == ()
    assert sim.pending_packets == 0
    assert not sim.memory_can_emit


def test_execute_list_runs_the_list_in_memory_again_from_its_start():
    clock, sim = new_sim()
    start(sim, chunk(SQUARE))
    clock.sleep(0.5)
    assert len(sim.emissions) == 4
    send(sim, op.ExecuteList)
    clock.sleep(0.5)
    assert len(sim.emissions) == 8


def test_execute_list_while_a_list_runs_is_ignored_and_flagged():
    clock, sim = new_sim()
    start(sim, [(op.listDelayTime, 1000)])
    clock.sleep(0.005)
    send(sim, op.ExecuteList)
    assert kinds(sim, EXECUTE_WHILE_RUNNING) == 1
    clock.sleep(0.006)
    assert not sim.running
    assert sim.last_list_s == pytest.approx(0.010)


def test_reset_list_while_a_list_runs_is_flagged():
    clock, sim = new_sim()
    start(sim, [(op.listDelayTime, 1000)])
    clock.sleep(0.005)
    send(sim, op.ResetList)
    assert kinds(sim, RESET_WHILE_RUNNING) == 1


# --------------------------------------------------------------------------- underrun


def endless_packet():
    """MO on, then 253 jumps of 100 µs each: 25.3 ms, and no end marker."""
    head = [(op.listJumpSpeed, 1000), (op.listJumpDelay, 10), (op.listFiberOpenMO, 1)]
    return raw_packet(head + [(op.listJumpTo, C, C, 0, 0)] * 253)


def start_endless(clock, sim):
    send(sim, op.ResetList)
    sim.write(endless_packet())
    send(sim, op.SetEndOfList, 0)
    clock.sleep(0.001)
    started = clock.now()
    send(sim, op.ExecuteList)
    return started


def test_underrun_waits_by_default_and_the_list_carries_on_when_more_is_committed():
    clock, sim = new_sim()
    started = start_endless(clock, sim)
    clock.sleep(0.05)
    assert sim.underruns == pytest.approx((started + 0.0253,))
    assert sim.running
    assert sim.busy
    assert sim.mo_on
    sim.write(build_packets([])[0])
    send(sim, op.SetEndOfList, 0)
    clock.sleep(0.001)
    assert not sim.running
    assert sim.last_list_s == pytest.approx(0.05)
    assert len(sim.underruns) == 1


def test_underrun_option_end_ends_the_list_where_the_data_ran_out():
    clock, sim = new_sim(SimOptions(underrun="end"))
    started = start_endless(clock, sim)
    clock.sleep(0.05)
    assert sim.underruns == pytest.approx((started + 0.0253,))
    assert not sim.running
    assert not sim.busy
    assert sim.last_list_s == pytest.approx(0.0253)
    assert sim.mo_on
    assert kinds(sim, MO_ON_AT_IDLE) == 1


# ----------------------------------------------------------------------------- timing


@pytest.mark.parametrize(("tick_ms", "counts"), [(1.28, 1215), (1.0, 963)])
def test_timing_follows_speeds_delays_and_the_configurable_speed_tick(tick_ms, counts):
    # tick 1.28: jump 1000/500 x 1.28 = 2.56 ms + jump delay 8 x 10 us = 2.64 ms; first
    # mark |-100| us + 3000/1000 x 1.28 = 3.94 ms; second mark 4000/1000 x 1.28 = 5.12 ms;
    # laser-off delay 0.15 ms; end delay 0.30 ms. 12.15 ms in all. tick 1.0: 9.63 ms.
    clock, sim = new_sim(SimOptions(speed_tick_ms=tick_ms))
    start(sim, timed_list())
    clock.sleep(0.1)
    assert send(sim, op.GetMarkTime, 3)[1] == counts


def timed_list():
    return [
        (op.listJumpSpeed, 500),
        (op.listMarkSpeed, 1000),
        (op.listJumpDelay, 8),
        (op.listLaserOnDelay, 100, 0x8000),
        (op.listLaserOffDelay, 150),
        (op.listMarkCurrent, 2048),
        (op.listQSwitchPeriod, 667),
        (op.listFiberOpenMO, 1),
        (op.listJumpTo, C + 1000, C, 0, 1000),
        (op.listMarkTo, C + 4000, C, 0, 3000),
        (op.listMarkTo, C + 4000, C + 4000, 0, 4000),
        (op.listDelayTime, 30),
        (op.listFiberOpenMO, 0),
    ]


def test_each_executed_mark_is_logged_with_its_times_positions_and_parameters():
    clock, sim = new_sim()
    started = start(sim, timed_list())
    clock.sleep(0.1)
    first, second = sim.emissions
    assert first.start_time == pytest.approx(started + 0.00264)
    assert first.end_time == pytest.approx(started + 0.00658)
    assert (first.start, first.end) == ((C + 1000, C), (C + 4000, C))
    assert (first.power, first.q_switch_period, first.speed) == (2048, 667, 1000)
    assert first.frequency_khz == pytest.approx(20000 / 667)
    assert first.mo_on
    assert first.kind == "mark"
    # The laser-off delay belongs to the last mark of a run: the gate is still on.
    assert second.start_time == pytest.approx(started + 0.00658)
    assert second.end_time == pytest.approx(started + 0.01185)
    assert sim.laser_params.laser_on_delay_us == -100
    assert sim.laser_params.laser_off_delay_us == 150
    assert sim.flags_of(MARK_WITH_MO_OFF) == ()


@pytest.mark.parametrize(
    ("angle", "counts"), [(0, 256), (0x4000, 261), (0x8000, 266), (0xFFFF, 266)]
)
def test_polygon_delay_is_scaled_by_the_angle_word(angle, counts):
    clock, sim = new_sim()
    commands = [
        (op.listMarkSpeed, 1000),
        (op.listPolygonDelay, 10),
        (op.listFiberOpenMO, 1),
        (op.listMarkTo, C + 1000, C, 0, 1000),
        (op.listMarkTo, C + 1000, C + 1000, angle, 1000),
        (op.listFiberOpenMO, 0),
    ]
    start(sim, commands)
    clock.sleep(0.1)
    assert send(sim, op.GetMarkTime, 3)[1] == counts


def test_a_move_with_no_speed_set_is_flagged_and_timed_at_the_slowest_speed():
    clock, sim = new_sim()
    start(sim, moves(op.listJumpTo, (C, C), [(C + 10, C)]))
    clock.sleep(0.1)
    assert kinds(sim, NO_SPEED) == 1
    assert sim.last_list_s == pytest.approx(10 * 1.28e-3)


def test_a_wrong_distance_word_is_flagged():
    clock, sim = new_sim()
    commands = [
        (op.listJumpSpeed, 1000),
        (op.listJumpTo, C + 3000, C + 4000, 0, 5000),
        (op.listJumpTo, C, C, 0, 4000),
    ]
    start(sim, commands)
    clock.sleep(0.1)
    assert kinds(sim, DISTANCE_WORD) == 1


@pytest.mark.parametrize(("word", "flagged"), [(4997, 0), (5003, 0), (4996, 1), (5004, 1)])
def test_a_distance_word_within_three_units_is_not_flagged(word, flagged):
    # The verifier lets a length word be up to 3 units from the true distance, and EZCAD2's
    # own recorded words are 2 short on 22 of its 305 marks. The simulator's tolerance is
    # the same 3, so what the verifier passes raises no flag here.
    clock, sim = new_sim()
    start(sim, [(op.listJumpSpeed, 1000), (op.listJumpTo, C + 3000, C + 4000, 0, word)])
    clock.sleep(0.1)
    assert kinds(sim, DISTANCE_WORD) == flagged


def test_a_jump_longer_than_a_word_can_say_is_not_flagged_at_the_longest_word():
    clock, sim = new_sim()
    far = [(op.listJumpSpeed, 1000), (op.listJumpTo, 0, 0, 0, 0xFFFF)]
    back = [(op.listJumpTo, 0xFFFF, 0xFFFF, 0, 0xFFFF)]  # 92,680 units, corner to corner
    start(sim, [*far, *back])
    clock.sleep(1.0)
    # The first jump is 46,341 units and says 65,535. That is not a wrong word: it is what
    # a sender says who does not rely on where the beam is (SafeLink's harmless list). It
    # has a flag of its own.
    assert kinds(sim, DISTANCE_WORD) == 0
    assert kinds(sim, LONGEST_DISTANCE_WORD) == 1


def test_a_jump_that_says_the_longest_length_takes_that_long():
    # What the board does with a jump's length word is not known. The harder guess is
    # modelled: a jump takes the time of the longer of its word and its true distance. Here
    # 5,000 units are said to be 65,535, at 1,000 units a tick of 1.28 ms.
    clock, sim = new_sim()
    start(sim, [(op.listJumpSpeed, 1000), (op.listJumpTo, C + 3000, C + 4000, 0, 0xFFFF)])
    clock.sleep(0.5)
    assert sim.last_list_s == pytest.approx(65535 * 1.28e-3 / 1000)
    assert sim.position == (C + 3000, C + 4000)
    assert kinds(sim, LONGEST_DISTANCE_WORD) == 1


def test_a_mark_that_says_the_longest_length_is_a_wrong_word_and_is_timed_by_its_distance():
    clock, sim = new_sim()
    sim.write(encode_command(op.Fiber_SetMo, 1))
    sim.read()
    commands = [
        (op.listJumpSpeed, 1000),
        (op.listMarkSpeed, 1000),
        (op.listMarkTo, C + 3000, C + 4000, 0, 0xFFFF),
    ]
    start(sim, commands)
    clock.sleep(0.5)
    assert kinds(sim, DISTANCE_WORD) == 1
    assert kinds(sim, LONGEST_DISTANCE_WORD) == 0
    (emission,) = sim.emissions
    assert emission.end_time - emission.start_time == pytest.approx(5000 * 1.28e-3 / 1000)


# ------------------------------------------------------------ oscillator, port, flags


def test_the_oscillator_follows_the_realtime_and_the_in_list_command():
    clock, sim = new_sim()
    send(sim, op.Fiber_SetMo, 1)
    assert sim.mo_on
    send(sim, op.Fiber_SetMo, 0)
    assert not sim.mo_on
    send(sim, op.Fiber_SetMo, 0, 1)  # any non-zero word counts as on
    assert sim.mo_on
    send(sim, op.Fiber_SetMo, 0)
    started = start(
        sim, [(op.listFiberOpenMO, 1), (op.listDelayTime, 100), (op.listFiberOpenMO, 0)]
    )
    assert not sim.mo_on  # nothing runs until the clock moves
    clock.sleep(0.0005)
    assert sim.mo_on
    clock.sleep(0.001)
    assert not sim.mo_on
    assert [(change.value, change.source) for change in sim.mo_log] == [
        (1, "single"),
        (0, "single"),
        (1, "single"),
        (0, "single"),
        (1, "list"),
        (0, "list"),
    ]
    assert sim.mo_log[-1] == SimChange(pytest.approx(started + 0.001), 0, "list")


def test_the_output_port_follows_the_realtime_and_the_in_list_command():
    clock, sim = new_sim()
    send(sim, op.WritePort, 0x0100)
    assert sim.port_word == 0x0100
    start(sim, [(op.listDelayTime, 100), (op.listWritePort, 0x0001)])
    assert sim.port_word == 0x0100
    clock.sleep(0.01)
    assert sim.port_word == 0x0001
    assert [(change.value, change.source) for change in sim.port_log] == [
        (0x0100, "single"),
        (0x0001, "list"),
    ]


def test_a_mark_with_the_oscillator_off_is_flagged():
    clock, sim = new_sim()
    send(sim, op.Fiber_SetMo, 0)
    start(sim, [(op.listMarkSpeed, 1000), *moves(op.listMarkTo, (C, C), [(C + 100, C)])])
    clock.sleep(0.1)
    (emission,) = sim.emissions
    assert not emission.mo_on
    assert kinds(sim, MARK_WITH_MO_OFF) == 1


def test_a_list_that_ends_with_the_oscillator_on_is_flagged():
    clock, sim = new_sim()
    commands = [(op.listMarkSpeed, 1000), (op.listFiberOpenMO, 1)]
    start(sim, commands + moves(op.listMarkTo, (C, C), [(C + 100, C)]))
    clock.sleep(0.1)
    assert not sim.running
    assert sim.mo_on
    assert kinds(sim, MO_ON_AT_IDLE) == 1


def test_a_list_that_closes_the_oscillator_itself_raises_no_flag():
    clock, sim = new_sim()
    initialise(sim)
    start(sim, chunk(SQUARE))
    clock.sleep(0.5)
    assert len(sim.emissions) == 4
    assert all(emission.mo_on for emission in sim.emissions)
    assert not sim.mo_on
    assert sim.flags == ()


def test_stop_execute_leaves_the_oscillator_as_it_was():
    clock, sim = new_sim()
    start(sim, [(op.listFiberOpenMO, 1), (op.listDelayTime, 60000), (op.listFiberOpenMO, 0)])
    clock.sleep(0.01)
    send(sim, op.StopExecute)
    clock.sleep(1.0)
    assert sim.mo_on
    assert sim.flags_of(MO_ON_AT_IDLE) == ()  # stopped by the host, not ended by itself


# Added 2026-11-18, when the ezcad dialect took EZCAD2's way of switching the oscillator on
# this B4 (A12): Fiber_SetMo(1) from the host just before each list, Fiber_SetMo(0) once the
# list has ended, and no oscillator command in the list.

HOST_CHUNK_WAIT = 800
"""The open-oscillator wait at the head of a host-opened list, in 10 us: 8 ms, as on the B4."""


def host_chunk(points):
    """A mark list in the ``ezcad`` dialect's shape since 2026-11-18 (EZCAD2's on this B4):
    the wait first, then the parameters, jump, marks, end delay and the jump home; no
    oscillator command. It starts from the centre."""
    return [
        (op.listReadyMark,),
        (op.listDelayTime, HOST_CHUNK_WAIT),
        (op.listQSwitchPeriod, 667),
        (op.listMarkCurrent, 2048),
        (op.listJumpSpeed, 1000),
        (op.listMarkSpeed, 500),
        (op.listLaserOnDelay, 100, 0x8000),
        (op.listLaserOffDelay, 100),
        (op.listPolygonDelay, 10),
        (op.listJumpDelay, 8),
        *moves(op.listJumpTo, (C, C), points[:1]),
        *moves(op.listMarkTo, points[0], points[1:]),
        (op.listDelayTime, 30),
        *moves(op.listJumpTo, points[-1], [(C, C)]),
    ]


def test_a_list_that_ends_with_the_hosts_oscillator_on_is_not_flagged_but_measured():
    """EZCAD2's way: the host opens the oscillator just before ExecuteList and closes it once
    it sees the list has ended. The list ends with the oscillator on, which is not a fault of
    the list (``MO_ON_AT_IDLE`` stays clear); ``mo_idle_spans`` shows the two moments it was
    on with nothing running, before ExecuteList and until the host's oscillator-off."""
    clock, sim = new_sim(SimOptions(power_on_mo=False))
    initialise(sim)
    upload(sim, host_chunk(SQUARE))
    opened = clock.now()
    send(sim, op.Fiber_SetMo, 1)
    assert (sim.mo_on, sim.mo_source) == (True, "single")
    clock.sleep(0.0001)  # one transfer of the host's
    started = clock.now()
    send(sim, op.ExecuteList)
    clock.sleep(0.5)
    assert not sim.running
    ended = sim.last_list_s + started
    assert sim.mo_on
    assert sim.flags_of(MO_ON_AT_IDLE) == ()
    assert len(sim.emissions) == 4
    assert all(emission.mo_on for emission in sim.emissions)
    # The wait comes first: no mark begins sooner than 8 ms after the oscillator came on.
    assert min(e.start_time for e in sim.emissions) - opened >= HOST_CHUNK_WAIT * 1e-5
    closed = clock.now()
    send(sim, op.Fiber_SetMo, 0)
    assert (sim.mo_on, sim.mo_source) == (False, None)
    assert sim.mo_idle_spans == (
        (opened, pytest.approx(started)),
        (pytest.approx(ended), closed),
    )
    assert [(change.value, change.source) for change in sim.mo_log[-2:]] == [
        (1, "single"),
        (0, "single"),
    ]


def test_a_list_that_ends_with_its_own_oscillator_on_is_still_flagged_after_a_host_on():
    # The host's oscillator-on does not excuse a list that switches the oscillator on itself
    # and ends with it so: the source is the list's, and the flag is raised.
    clock, sim = new_sim(SimOptions(power_on_mo=False))
    send(sim, op.Fiber_SetMo, 1)
    commands = [(op.listMarkSpeed, 1000), (op.listFiberOpenMO, 1)]
    start(sim, commands + moves(op.listMarkTo, (C, C), [(C + 100, C)]))
    clock.sleep(0.1)
    assert (sim.mo_on, sim.mo_source) == (True, "list")
    assert kinds(sim, MO_ON_AT_IDLE) == 1


def test_the_oscillator_on_from_power_on_is_measured_as_on_with_nothing_running():
    clock, sim = new_sim()  # the default: on at power-on
    assert (sim.mo_on, sim.mo_source) == (True, "power-on")
    clock.sleep(0.25)
    assert sim.mo_idle_spans == ((0.0, 0.25),)
    send(sim, op.Fiber_SetMo, 0)
    assert sim.mo_idle_spans == ((0.0, 0.25),)
    assert sim.mo_source is None
    quiet = SimLmc(SimClock(), SimOptions(power_on_mo=False))
    assert (quiet.mo_on, quiet.mo_source, quiet.mo_idle_spans) == (False, None, ())


def test_a_host_lost_while_its_oscillator_is_open_leaves_it_on_after_the_list():
    """The accepted trade-off on 2026-11-18, as the simulator shows it: the board runs the
    list to its end by itself and marks nothing more, and the oscillator the host opened
    stays on, with nothing running, for as long as nobody closes it."""
    clock, sim = new_sim(SimOptions(power_on_mo=False))
    initialise(sim)
    upload(sim, host_chunk(SQUARE))
    send(sim, op.Fiber_SetMo, 1)
    send(sim, op.ExecuteList)
    sim.vanish()
    clock.sleep(10.0)
    assert not sim.running
    assert len(sim.emissions) == 4
    assert sim.mo_on
    assert sim.flags_of(MO_ON_AT_IDLE) == ()
    (_, (since, until)) = sim.mo_idle_spans
    assert until - since > 9.0


# ------------------------------------------------------------------ StopExecute mid-vector

LONG_MARK = [
    (op.listMarkSpeed, 10),
    (op.listLaserOffDelay, 500),
    (op.listFiberOpenMO, 1),
    (op.listMarkTo, C + 10000, C, 0, 10000),  # 10000 / 10 x 1.28 ms = 1.28 s
    (op.listFiberOpenMO, 0),
]


def test_stop_mid_vector_finishes_the_vector_by_default():
    clock, sim = new_sim()
    started = start(sim, LONG_MARK)
    clock.sleep(0.64)
    assert not send(sim, op.StopExecute)[3] & STATUS_BUSY
    (emission,) = sim.emissions
    assert emission.end_time == pytest.approx(started + 1.28 + 0.0005)  # and the off delay
    assert emission.end == (C + 10000, C)
    assert sim.position == (C + 10000, C)
    assert sim.mo_on  # the in-list close never ran
    (flag,) = sim.flags_of(STOP_MID_VECTOR)
    assert "finish" in flag.detail


def test_stop_mid_vector_option_cut_ends_the_vector_at_the_stop():
    clock, sim = new_sim(SimOptions(stop_mid_vector="cut"))
    started = start(sim, LONG_MARK)
    clock.sleep(0.64)
    send(sim, op.StopExecute)
    (emission,) = sim.emissions
    assert emission.end_time == pytest.approx(started + 0.64)
    assert emission.end == (C + 5000, C)
    assert sim.position == (C + 5000, C)
    (flag,) = sim.flags_of(STOP_MID_VECTOR)
    assert "cut" in flag.detail


# ---------------------------------------------------------- virtual time and a gone host


def test_nothing_runs_and_no_time_passes_without_the_clock():
    clock, sim = new_sim()
    started = start(sim, chunk(SQUARE))
    for _ in range(1000):
        send(sim, op.ReadPort)
    assert clock.now() == started
    assert sim.emissions == ()
    assert sim.mo_log == ()
    assert sim.busy
    clock.sleep(1.0)
    assert len(sim.emissions) == 4


def test_a_list_runs_to_its_end_with_the_host_gone():
    clock, sim = new_sim()
    started = start(sim, chunk(SQUARE))
    sim.vanish()
    with pytest.raises(ControllerError):
        sim.write(encode_command(op.StopExecute))
    with pytest.raises(ControllerNotFound):
        sim.open()
    clock.sleep(0.5)
    assert len(sim.emissions) == 4
    assert sim.emissions[0].start_time > started
    assert not sim.running
    assert not sim.mo_on
    assert sim.mo_log[-1].source == "list"
    assert sim.records[-1].opcode == op.ExecuteList
    assert sim.lost_writes[-1].opcode == op.StopExecute


# ---------------------------------------------------------------------------- inputs


def test_set_input_changes_the_read_port_word():
    _, sim = new_sim()
    sim.set_input(15, 0)
    assert send(sim, op.ReadPort)[1] == 0x7FFA
    assert sim.inputs == 0x7FFA
    sim.set_input(15, 1)
    assert send(sim, op.ReadPort)[1] == 0xFFFA


def test_script_input_applies_each_step_at_its_time():
    clock, sim = new_sim()
    sim.script_input(PEDAL, [(0.010, 0), (0.020, 1)])
    clock.sleep(0.009)
    assert send(sim, op.ReadPort)[1] == 0xFFFA
    clock.sleep(0.002)
    assert send(sim, op.ReadPort)[1] == 0xBFFA
    clock.sleep(0.010)
    assert send(sim, op.ReadPort)[1] == 0xFFFA


@pytest.mark.parametrize(
    ("bit", "steps"),
    [
        (16, [(1.0, 0)]),
        (-1, [(1.0, 0)]),
        (PEDAL, [(1.0, 2)]),
        (PEDAL, [(-1.0, 0)]),
        (PEDAL, [(2.0, 0), (1.0, 1)]),
        (PEDAL, [(math.nan, 0)]),
    ],
)
def test_script_input_refuses_the_past_bad_bits_and_bad_levels(bit, steps):
    _, sim = new_sim()
    with pytest.raises(ValueError, match="input"):
        sim.script_input(bit, steps)
    assert sim.inputs == 0xFFFA


def test_set_input_refuses_bad_bits_and_levels():
    _, sim = new_sim()
    for bit, level in ((16, 0), (0, 2), (True, 0)):
        with pytest.raises(ValueError, match="An input"):
            sim.set_input(bit, level)


# ----------------------------------------------------------------------------- ReMark


def remark_sim():
    return new_sim(SimOptions(remark_bit=PEDAL, remark_active_level=0))


def test_remark_runs_the_list_in_memory_again_with_no_host_command():
    clock, sim = remark_sim()
    start(sim, chunk(SQUARE))
    clock.sleep(0.5)
    records = len(sim.records)
    sim.set_input(PEDAL, 0)
    clock.sleep(0.5)
    assert len(sim.emissions) == 8
    assert len(sim.records) == records
    (flag,) = sim.flags_of(REMARK)
    assert "runs again" in flag.detail


def test_remark_after_a_harmless_list_emits_nothing():
    clock, sim = remark_sim()
    start(sim, chunk(SQUARE))
    clock.sleep(0.5)
    start(sim, HARMLESS)
    clock.sleep(0.5)
    assert not sim.memory_can_emit
    sim.set_input(PEDAL, 0)
    clock.sleep(0.5)
    assert len(sim.emissions) == 4
    assert kinds(sim, REMARK) == 1


def test_remark_is_ignored_while_a_list_runs_and_with_nothing_in_memory():
    clock, sim = remark_sim()
    sim.set_input(PEDAL, 0)
    sim.set_input(PEDAL, 1)
    start(sim, [(op.listDelayTime, 1000)])
    clock.sleep(0.001)
    sim.set_input(PEDAL, 0)
    details = [flag.detail for flag in sim.flags_of(REMARK)]
    assert len(details) == 2
    assert "nothing" in details[0]
    assert "running" in details[1]


def test_remark_needs_an_edge_to_the_active_level():
    clock, sim = remark_sim()
    start(sim, chunk(SQUARE))
    clock.sleep(0.5)
    sim.set_input(PEDAL, 1)  # already at rest
    sim.set_input(15, 0)  # another input
    clock.sleep(0.5)
    assert len(sim.emissions) == 4
    assert sim.flags_of(REMARK) == ()


def test_a_scripted_waveform_triggers_remark_at_its_time_with_the_host_silent():
    clock, sim = remark_sim()
    start(sim, chunk(SQUARE))
    clock.sleep(0.5)
    pressed = clock.now() + 0.1
    sim.script_input(PEDAL, [(pressed, 0), (pressed + 0.1, 1)])
    clock.sleep(1.0)
    assert len(sim.emissions) == 8
    assert sim.emissions[4].start_time > pressed
    assert sim.inputs == 0xFFFA


# ---------------------------------------------------------------------------- faults


def test_a_failed_write_loses_the_command_and_closes_the_transport():
    _, sim = new_sim(faults=SimFaults(fail_write=2))
    send(sim, op.ReadPort)
    with pytest.raises(ControllerTimeout):
        sim.write(encode_command(op.Fiber_SetMo, 1))
    assert not sim.is_open
    assert sim.mo_log == ()
    assert [record.opcode for record in sim.records] == [op.ReadPort]
    assert [record.opcode for record in sim.lost_writes] == [op.Fiber_SetMo]
    with pytest.raises(ControllerError, match="not open"):
        sim.write(encode_command(op.ReadPort))
    sim.open()
    assert send(sim, op.ReadPort)[1] == 0xFFFA


KEEPS_REPLIES = SimOptions(open_drains=False)
"""A transport whose open() does not discard replies left unread. The board itself keeps
them; the default models what ``UsbTransport.open()`` does, which reads them away."""


def test_a_failed_write_can_still_reach_the_board():
    _, sim = new_sim(KEEPS_REPLIES, SimFaults(fail_write=1, fail_write_delivered=True))
    with pytest.raises(ControllerTimeout):
        sim.write(encode_command(op.Fiber_SetMo, 1))
    assert sim.mo_log == (SimChange(0.0, 1, "single"),)
    assert [record.opcode for record in sim.records] == [op.Fiber_SetMo]
    sim.open()
    assert decode_reply(sim.read()) == (0, 0, 0, 0x0220)  # its reply is still waiting


def test_a_failed_read_leaves_the_reply_waiting_so_later_replies_are_one_behind():
    _, sim = new_sim(KEEPS_REPLIES, SimFaults(fail_read=1))
    sim.write(encode_command(op.ReadPort))
    with pytest.raises(ControllerTimeout):
        sim.read()
    assert not sim.is_open
    sim.open()
    assert send(sim, op.GetVersion)[1] == 0xFFFA  # ReadPort's late reply
    assert decode_reply(sim.read())[1] == 0x4C02


def test_open_discards_replies_left_unread_as_a_transport_must():
    # The same two left-overs, on a transport that drains at open() (the default, as
    # UsbTransport does): the first reply read after reopening is the first command's own.
    _, sim = new_sim(faults=SimFaults(fail_read=1))
    sim.write(encode_command(op.ReadPort))
    with pytest.raises(ControllerTimeout):
        sim.read()
    sim.open()
    assert send(sim, op.GetVersion)[1] == 0x4C02
    with pytest.raises(ControllerTimeout):
        sim.read()  # nothing is left over

    _, sim = new_sim(faults=SimFaults(fail_write=1, fail_write_delivered=True))
    with pytest.raises(ControllerTimeout):
        sim.write(encode_command(op.Fiber_SetMo, 1))
    sim.open()
    assert sim.mo_on  # the board did get the command; only its reply was discarded
    assert send(sim, op.GetVersion)[1] == 0x4C02


def test_open_drains_must_be_true_or_false():
    with pytest.raises(ValueError, match="open_drains"):
        SimOptions(open_drains=1)


def test_vanishing_at_a_write_loses_it_and_every_later_call_raises():
    clock, sim = new_sim(faults=SimFaults(vanish_at_write=3))
    initialise_until = 2
    for _ in range(initialise_until):
        sim.write(encode_command(op.ReadPort))
    with pytest.raises(ControllerError):
        sim.write(encode_command(op.ExecuteList))
    assert [record.opcode for record in sim.records] == [op.ReadPort, op.ReadPort]
    assert not sim.is_open
    with pytest.raises(ControllerNotFound):
        sim.open()
    with pytest.raises(ControllerError):
        sim.read()
    sim.close()
    clock.sleep(1.0)


def test_vanishing_at_a_read():
    _, sim = new_sim(faults=SimFaults(vanish_at_read=2))
    send(sim, op.ReadPort)
    sim.write(encode_command(op.ReadPort))
    with pytest.raises(ControllerError):
        sim.read()
    with pytest.raises(ControllerNotFound):
        sim.open()


def test_never_ready_keeps_ready_clear_and_flags_every_packet():
    clock, sim = new_sim(faults=SimFaults(never_ready=True))
    assert not send(sim, op.ReadPort)[3] & STATUS_READY
    clock.sleep(10.0)
    assert not send(sim, op.ReadPort)[3] & STATUS_READY
    sim.write(build_packets(HARMLESS)[0])
    assert kinds(sim, WRITE_NOT_READY) == 1


def test_busy_forever_shows_busy_after_the_list_has_ended_and_after_a_stop():
    clock, sim = new_sim(faults=SimFaults(busy_forever=True))
    assert not send(sim, op.ReadPort)[3] & STATUS_BUSY
    start(sim, [(op.listDelayTime, 100)])
    clock.sleep(0.1)
    assert not sim.running
    assert send(sim, op.ReadPort)[3] & STATUS_BUSY
    assert send(sim, op.StopExecute)[3] & STATUS_BUSY


def test_a_short_reply_is_handed_over_as_it_is():
    _, sim = new_sim(faults=SimFaults(short_reply_at=1))
    sim.write(encode_command(op.ReadPort))
    reply = sim.read()
    assert len(reply) == 4
    assert sim.is_open
    with pytest.raises(ControllerProtocolError):
        decode_reply(reply)


def test_an_all_ones_reply():
    _, sim = new_sim(faults=SimFaults(all_ones_reply_at=2))
    send(sim, op.ReadPort)
    assert send(sim, op.ReadPort) == (0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF)


def test_faults_can_be_injected_in_the_middle_of_a_session():
    _, sim = new_sim()
    send(sim, op.ReadPort)
    sim.faults = SimFaults(fail_write=sim.write_count + 1)
    with pytest.raises(ControllerTimeout):
        sim.write(encode_command(op.ReadPort))


# ------------------------------------------------------------- init and forbidden opcodes


def test_init_completes_only_with_every_step_and_the_whole_correction_table():
    _, sim = new_sim()
    assert not sim.init_complete
    send(sim, op.EzcadReset)
    send(sim, op.WriteCorTable, 1)
    for _ in range(100):
        sim.write(encode_command(op.WriteCorLine, 0, 0, 1))
    for command in INIT[2:]:
        send(sim, *command)
    assert sim.cor_mode == 1
    assert sim.cor_lines == 100
    assert not sim.init_complete
    for _ in range(4125):
        sim.write(encode_command(op.WriteCorLine, 0, 0, 1))
    assert sim.cor_lines == 4225
    assert sim.init_complete


def test_init_without_a_table_completes_and_a_new_reset_starts_it_again():
    _, sim = new_sim()
    initialise(sim)
    assert sim.cor_mode == 0
    assert sim.init_complete
    send(sim, op.Reset)
    assert not sim.init_complete


def test_a_list_started_before_init_is_flagged():
    _, sim = new_sim()
    start(sim, HARMLESS)
    assert kinds(sim, EXECUTE_BEFORE_INIT) == 1


def test_forbidden_and_unknown_opcodes_are_flagged():
    clock, sim = new_sim()
    send(sim, op.LaserSignalOn)
    send(sim, 0x0099)
    send(sim, op.listJumpTo, C, C)
    assert kinds(sim, FORBIDDEN_OPCODE) == 3
    send(sim, op.Fiber_SetMo, 0)
    start(sim, [(op.listLaserOnPoint, 100)])
    assert kinds(sim, FORBIDDEN_OPCODE) == 4
    clock.sleep(0.1)
    (dwell,) = sim.emissions
    assert dwell.kind == "dwell"
    assert dwell.start == dwell.end == (C, C)
    assert dwell.end_time - dwell.start_time == pytest.approx(0.001)
    assert kinds(sim, MARK_WITH_MO_OFF) == 1


def test_laser_params_report_what_is_in_force():
    clock, sim = new_sim()
    start(sim, chunk(SQUARE))
    clock.sleep(0.5)
    params = sim.laser_params
    assert (params.jump_speed, params.mark_speed) == (1000, 500)
    assert (params.power, params.q_switch_period) == (2048, 667)
    assert (params.laser_on_delay_us, params.laser_off_delay_us) == (-100, 100)
    assert (params.polygon_delay, params.jump_delay) == (10, 8)


# ------------------------------------------------------------------------ determinism


def scenario():
    clock = SimClock()
    sim = SimLmc(clock, SimOptions(remark_bit=PEDAL), SimFaults(fail_read=60))
    sim.open()
    initialise(sim)
    start(sim, chunk(SQUARE))
    sim.script_input(PEDAL, [(0.7, 0), (0.8, 1)])
    try:
        for _ in range(100):
            send(sim, op.ReadPort)
            clock.sleep(0.01)
    except ControllerTimeout:
        pass
    clock.sleep(1.0)
    return (
        sim.records,
        sim.lost_writes,
        sim.emissions,
        sim.flags,
        sim.underruns,
        sim.mo_log,
        sim.port_log,
        clock.now(),
    )


def test_two_identical_runs_give_identical_records():
    first = scenario()
    second = scenario()
    assert first == second
    assert len(first[2]) == 8  # the run did mark, and ReMark ran it again


# ----------------------------------------------------------------------------- render


def test_render_draws_exactly_the_marked_pixels():
    clock, sim = new_sim()
    unit = 4096  # one pixel of a 16 mm field drawn at 1 px/mm
    commands = [
        (op.listJumpSpeed, 1000),
        (op.listMarkSpeed, 1000),
        (op.listFiberOpenMO, 1),
        *moves(op.listJumpTo, (C, C), [(2 * unit, 3 * unit)]),
        *moves(op.listMarkTo, (2 * unit, 3 * unit), [(10 * unit, 3 * unit)]),
        *moves(op.listJumpTo, (10 * unit, 3 * unit), [(5 * unit, 6 * unit)]),
        *moves(op.listMarkTo, (5 * unit, 6 * unit), [(5 * unit, 12 * unit)]),
        (op.listFiberOpenMO, 0),
        *moves(op.listJumpTo, (5 * unit, 12 * unit), [(12 * unit, 14 * unit)]),
        *moves(op.listMarkTo, (12 * unit, 14 * unit), [(14 * unit, 14 * unit)]),
    ]
    start(sim, commands)
    clock.sleep(1.0)
    image = sim.render(px_per_mm=1.0, field_size_mm=16.0)
    assert image.size == (16, 16)
    drawn = {}
    for x in range(16):
        for y in range(16):
            colour = image.getpixel((x, y))
            if colour != (255, 255, 255):
                drawn[(x, y)] = colour
    black = {(x, 3) for x in range(2, 11)} | {(5, y) for y in range(6, 13)}
    red = {(x, 14) for x in range(12, 15)}
    assert set(drawn) == black | red
    assert all(drawn[pixel] == (0, 0, 0) for pixel in black)
    assert all(drawn[pixel] == (255, 0, 0) for pixel in red)


@pytest.mark.parametrize(("px_per_mm", "field_size_mm"), [(0, 16.0), (1.0, -1.0), (math.nan, 1.0)])
def test_render_refuses_a_size_that_makes_no_sense(px_per_mm, field_size_mm):
    _, sim = new_sim()
    with pytest.raises(ValueError, match="above 0"):
        sim.render(px_per_mm, field_size_mm)


def test_render_refuses_an_image_too_large_to_look_at():
    _, sim = new_sim()
    with pytest.raises(ValueError, match="pixels wide"):
        sim.render(1000.0, 125.0)
