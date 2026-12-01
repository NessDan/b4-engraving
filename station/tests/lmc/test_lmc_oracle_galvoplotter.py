"""Contract test 2: our ``galvoplotter`` dialect sends what the galvoplotter library sends.

The real library (``galvo.controller.GalvoController``, 0.2.0) is driven against a fake
connection that only records what is written and answers every read with an idle, ready
status. It is injected by setting ``controller.connection`` before the first command, so
the library never opens USB; its mock and its spooler are never used. SafeLink in the
``galvoplotter`` dialect is driven against the simulator for the same logical work.

Both records are decoded into ``(kind, opcode name, parameters)`` entries: one per single
command, one per command inside a list packet, and after each packet one
``("list", END, (padding records,))`` entry, so packet boundaries stay visible. Status
polls are dropped from both: galvoplotter polls with ``GetVersion`` inside ``status()``
(marked here by wrapping that method, which leaves its bytes alone), SafeLink with
``ReadPort``.

The library gets the settings ours uses: galvo units per mm from the field size, the same
speeds, delays and start-up constants, and the red pointer on bit 8. Our speed tick is 1.0
(the simulator's too), which is what galvoplotter assumes. Two fields are used:

* ``B4``: the machine's 125 mm field, 524.288 units per mm. Speeds do not come out whole.
* ``EXACT``: a 128 mm field, 512 units per mm, where every speed here is a whole count.

Every difference between the two records must be on one of these lists, and each test says
which item it applies. Anything else is a defect.

Intended by the contract's test 2 (contract ``lmc.md``, "Tests this package must have", 2):
  C1  the safe state first on connect;
  C2  the final in-list oscillator-off, listFiberOpenMO(0);
  C3  the end delay, listDelayTime(end_delay_us / 10), before it;
  C4  polygon delay units (none in this dialect: both send the raw microseconds);
  C5  the port word values.

Required elsewhere in the contract, though not on test 2's list:
  K1  ``open()`` ends with the harmless list (``open()`` section);
  K2  after the last chunk, the harmless list (dialect table, "after the last chunk");
  K3  a stop is the exit sequence, always with the harmless list's ExecuteList (dialect
      table);
  K4  ExecuteList once, after the chunk's last packet (``pump()`` section); galvoplotter
      starts a long list after its third packet so it can stream the rest.

A SafeLink departure from the contract, made for rule S9:
  L1  WritePort(bit 0) goes after the upload, just before ExecuteList; galvoplotter (and
      the contract's table) send it before the upload.

By the designer's rulings of 2026-11-16 on what the five verifiers found (the contract is
to be amended to match; the numbers are the rulings'):
  R1  the oscillator is opened inside the list: listFiberOpenMO(1) straight after
      listReadyMark, in front of galvoplotter's own opening wait. The single command
      Fiber_SetMo(1), which galvoplotter sends before its upload, is never sent;
  R2  the oscillator-off comes before StopExecute: in the safe state on connect and at the
      start of the exit sequence;
  R4  after a job and on a stop, the harmless list is written over the board's memory as
      the first thing once the oscillator is off. So after the last chunk ours sends
      Fiber_SetMo(0), the harmless list with GetMarkTime(3) before its ExecuteList, then
      WritePort(0), where galvoplotter sends Fiber_SetMo(0), WritePort(0), GetMarkTime(3);
      and the exit sequence has no WritePort(0) before the list;
  R5  every list ends with a jump to the centre: every mark chunk after its
      oscillator-off, every red-light list, and the harmless list, which is that jump
      alone (with its jump speed and delay, saying the longest length there is) where
      galvoplotter's abort() loads a list of padding only. So each list's first jump is
      measured from the centre, where the beam then is.
      Amended 2026-11-19 (owner requirement: the red box must not go back to the centre
      every second): a red-light list no longer ends with that jump. The preview is two
      lists, a lead-in from the centre that ends on the outline's first point and a loop
      list that begins and ends there, and both are galvoplotter's own bytes with nothing
      added: galvoplotter, too, lights on from where its beam is. Every mark chunk and the
      harmless list keep R5, and the harmless list runs before any mark that follows a
      preview, so a mark's first jump is still measured from the centre.

Also intended, from the oracle's own findings:
  D4  a chunk always sets its jump delay in its head and always jumps to its first point,
      also when that is where the beam is believed to be; galvoplotter's goto() does
      neither then. A chunk of ours relies on nothing an earlier list left behind.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

import pytest

pytest.importorskip("galvo")  # first: the oracle is installed on the dev PC only

from galvo.controller import GalvoController

from laserstation.lmc import opcodes as op
from laserstation.lmc.compiler import compile_mark, compile_preview
from laserstation.lmc.corfile import read_cor
from laserstation.lmc.link import SafeLink
from laserstation.lmc.packets import (
    COMMAND_BYTES,
    LIST_BYTES,
    LIST_COMMANDS,
    decode_command,
    iter_packet,
)
from laserstation.lmc.simlmc import (
    DISTANCE_WORD,
    LONGEST_DISTANCE_WORD,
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

PEDAL = 14
IDLE_INPUTS = 0xFFFA
SETTINGS = ControllerSettings(
    dialect="galvoplotter",
    pedal_bit=PEDAL,
    pedal_pressed_level=0,
    idle_input_word=IDLE_INPUTS,
    speed_tick_ms=1.0,
)
B4 = FieldCalibration()  # 125 mm, "galvo 2 is X", no trims
EXACT = FieldCalibration(field_size_mm=128.0)
FIELDS = pytest.mark.parametrize("field", [B4, EXACT], ids=["b4_125mm", "exact_128mm"])
PARAMS = LaserParams(power_pct=50.0, speed_mm_s=500.0, frequency_khz=40.0)
SQUARE = ((-10.0, -10.0), (10.0, -10.0), (10.0, 10.0), (-10.0, 10.0))
# 80 mm round at 3000 mm/s is 26.7 ms: three whole loops fit, 80 ms. (Until 2026-11-19 it
# was 0.06 s and two loops, 53 ms, which is under the 60 ms the compiler now asks of a
# preview list, compiler.MIN_PREVIEW_LIST_S.)
PREVIEW_SECONDS = 0.09
IDLE_REPLY = struct.pack("<4H", 0, 0, 0, 0x0220)  # idle and ready, as recorded
ZEROS = (0, 0, 0, 0, 0)
END = "end of packet"
LASER_BIT = 0x0001
LIGHT = 0x0100

Entry = tuple[str, str, tuple[int, ...]]


def single(name: str, *params: int) -> Entry:
    return ("single", name, (*params, *(0,) * (5 - len(params))))


def listed(name: str, *params: int) -> Entry:
    return ("list", name, (*params, *(0,) * (5 - len(params))))


def end_of_packet(padding: int) -> Entry:
    return ("list", END, (padding,))


# The fixed sequences, written out here as data.
HOME = (0x8000, 0x8000)
SAFE_STATE = [  # C1, with R2: the oscillator-off first
    single("Fiber_SetMo", 0),
    single("StopExecute"),
    single("Fiber_SetMo", 0),
    single("WritePort", 0),
]


def harmless_list(field: FieldCalibration) -> list[Entry]:
    """R5: the harmless list is a jump to the centre that says the longest length there is,
    at the settings' jump speed (cut to a whole count, as galvoplotter cuts speeds) and
    jump delay."""
    speed = math.floor(SETTINGS.jump_speed_mm_s * 65536 / field.field_size_mm / 1000)
    return [
        single("ResetList"),
        listed("listReadyMark"),
        listed("listJumpSpeed", speed),
        listed("listJumpDelay", SETTINGS.jump_delay),
        listed("listJumpTo", *HOME, 0, 0xFFFF),
        end_of_packet(LIST_COMMANDS - 4),
        single("SetEndOfList", 0),
        single("ExecuteList"),
    ]


def exit_sequence(field: FieldCalibration) -> list[Entry]:
    """K3, with R2 (the oscillator-off first) and R4 (the harmless list straight after the
    oscillator is off, the outputs after it)."""
    return [
        single("Fiber_SetMo", 0),
        single("StopExecute"),
        single("Fiber_SetMo", 0),
        *harmless_list(field),
        single("Fiber_SetMo", 0),
        single("WritePort", 0),
    ]


def after_the_last_chunk(field: FieldCalibration) -> list[Entry]:
    """K2 as R4 orders it: oscillator off, the harmless list written over the chunk, the
    mark time before that list is run, and the outputs off last."""
    reset, *packet, commit, execute = harmless_list(field)
    return [
        single("Fiber_SetMo", 0),
        reset,
        *packet,
        commit,
        single("GetMarkTime", 3),
        execute,
        single("WritePort", 0),
    ]


def commands_only(entries: list[Entry]) -> list[Entry]:
    """The list commands of a record, without the END entries: one stream, whatever the
    packet boundaries."""
    return [entry for entry in entries if entry[0] == "list" and entry[1] != END]


def singles_only(entries: list[Entry]) -> list[Entry]:
    return [entry for entry in entries if entry[0] == "single"]


def as_ours(their_commands: list[Entry]) -> list[Entry]:
    """galvoplotter's mark list (its commands as one stream) with the intended differences
    applied: listFiberOpenMO(1) after listReadyMark (R1); and at the end the end delay
    (C3), the oscillator-off (C2) and the jump home from where the list's last move ended
    (R5)."""
    assert their_commands[0] == listed("listReadyMark")
    moves = [entry for entry in their_commands if entry[1] in ("listJumpTo", "listMarkTo")]
    last = (moves[-1][2][0], moves[-1][2][1]) if moves else HOME
    home = math.isqrt((last[0] - HOME[0]) ** 2 + (last[1] - HOME[1]) ** 2)
    return [
        their_commands[0],
        listed("listFiberOpenMO", 1),
        *their_commands[1:],
        listed("listDelayTime", SETTINGS.end_delay_us // 10),
        listed("listFiberOpenMO", 0),
        listed("listJumpTo", *HOME, 0, home),
    ]


# ------------------------------------------------------------------------- decoding


def decode_write(data: bytes) -> list[Entry]:
    """One write as entries: a single command, or every command of a list packet with its
    trailing padding counted in one END entry."""
    if len(data) == COMMAND_BYTES:
        opcode, params = decode_command(data)
        return [("single", op.opcode_name(opcode), tuple(params))]
    assert len(data) == LIST_BYTES, f"a write of {len(data)} bytes"
    commands = list(iter_packet(data))
    padding = 0
    while commands and commands[-1] == (op.listEndOfList, ZEROS):
        commands.pop()
        padding += 1
    body = [("list", op.opcode_name(opcode), tuple(params)) for opcode, params in commands]
    return [*body, end_of_packet(padding)]


def list_entries(entries: list[Entry]) -> list[Entry]:
    return [entry for entry in entries if entry[0] == "list"]


def first_packet(entries: list[Entry]) -> list[Entry]:
    """The commands of the first list packet in a record, with its END entry."""
    lists = list_entries(entries)
    ends = [index for index, entry in enumerate(lists) if entry[1] == END]
    return lists[: ends[0] + 1]


# ------------------------------------------------------------------- the library side


class RecordingConnection:
    """Stands in for galvoplotter's USB connection (the five methods ``send()`` and
    ``connect_if_needed()`` use). Records every write; answers every read idle and ready."""

    def __init__(self) -> None:
        self.opened = False
        self.opens = 0
        self.polling = False  # set while galvoplotter's status() runs
        self.writes: list[tuple[bytes, bool]] = []

    def is_open(self, index=0):
        return self.opened

    def open(self, index=0):
        self.opened = True
        self.opens += 1
        return index

    def close(self, index=0):
        self.opened = False

    def write(self, index=0, packet=None):
        data = bytes(packet)
        assert len(data) in (COMMAND_BYTES, LIST_BYTES)
        self.writes.append((data, self.polling))

    def read(self, index=0):
        return IDLE_REPLY

    def take(self) -> list[Entry]:
        """What was written since the last call, decoded, without the status polls."""
        out = [entry for data, poll in self.writes if not poll for entry in decode_write(data)]
        self.writes = []
        return out


def galvoplotter(field: FieldCalibration, cor_file=None, *, connect: bool = True):
    """A GalvoController with our settings, on a recording connection. With ``connect`` it
    is already connected and initialised, and the record starts empty."""
    s = SETTINGS
    controller = GalvoController(
        galvos_per_mm=65536 / field.field_size_mm,
        mark_speed=PARAMS.speed_mm_s,
        travel_speed=s.jump_speed_mm_s,
        power=PARAMS.power_pct,
        frequency=PARAMS.frequency_khz,
        light_speed=s.preview_speed_mm_s,
        light_pin=s.red_light_bit,
        cor_file=None if cor_file is None else str(cor_file),
        first_pulse_killer=s.first_pulse_killer,
        pwm_pulse_width=s.pwm_pulse_width,
        pwm_half_period=s.pwm_half_period,
        standby_p1=s.standby[0],
        standby_p2=s.standby[1],
        timing_mode=s.timing_mode,
        delay_mode=s.delay_mode,
        laser_mode=s.laser_mode,
        control_mode=s.control_mode,
        fpk_max_voltage=s.fpk_param2[0],
        fpk_min_voltage=s.fpk_param2[1],
        fpk_t1=s.fpk_param2[2],
        fpk_t2=s.fpk_param2[3],
        fly_resolution_1=s.fly_res[0],
        fly_resolution_2=s.fly_res[1],
        fly_resolution_3=s.fly_res[2],
        fly_resolution_4=s.fly_res[3],
        delay_laser_on=s.laser_on_delay_us,
        delay_laser_off=s.laser_off_delay_us,
        delay_polygon=s.polygon_delay_us,
        delay_end=s.end_delay_us,
        delay_open_mo=s.open_mo_delay_ms,
        delay_jump_short=s.jump_delay,
    )
    connection = RecordingConnection()
    controller.connection = connection  # before the first command: never a USB connection
    status = controller.status

    def polled_status():
        connection.polling = True
        try:
            return status()
        finally:
            connection.polling = False

    controller.status = polled_status
    if connect:
        controller.connect_if_needed()
        assert connection.opens == 1
        connection.take()
    return controller, connection


def galvo_words(point: tuple[float, float], field: FieldCalibration) -> tuple[int, int]:
    """FIELD mm to galvo words, worked out here: swap_xy, no flips, no trims."""
    assert field.swap_xy
    assert not field.flip_x
    assert not field.flip_y
    assert (field.scale_x, field.scale_y, field.red_scale) == (1.0, 1.0, (1.0, 1.0))
    u = 65536 / field.field_size_mm
    x, y = point
    return round(0x8000 + y * u), round(0x8000 + x * u)


def galvoplotter_marks(controller, plan: CompiledPlan, field: FieldCalibration) -> None:
    for plan_pass in plan.passes:
        for path in plan_pass.paths:
            words = [galvo_words(point, field) for point in path.points]
            controller.goto(*words[0])
            for word in words[1:]:
                controller.mark(*word)


def galvoplotter_light_loops(
    controller, outline, field: FieldCalibration, loops: int, *, lead_in: bool = True
) -> None:
    """A red-light list of ``loops`` rounds of the outline, as galvoplotter itself lights:
    to the outline's first point from wherever its beam is, then round. With ``lead_in``
    False the beam is already on that point, which is our loop list.

    Changed 2026-11-19: until then the list was ended here with a jump to the centre (R5),
    made with galvoplotter's own call, as every list of ours ended. Our red-light lists
    now end on the outline's first point, so nothing is added."""
    words = [galvo_words(point, field) for point in outline]
    controller.lighting_configuration()
    if lead_in:
        controller.light(*words[0])
    else:
        assert controller.get_last_xy() == words[0]
    for _ in range(loops):
        for word in [*words[1:], words[0]]:
            controller.light(*word)


# --------------------------------------------------------------------------- our side


def make_plan(paths, preview=SQUARE) -> CompiledPlan:
    return CompiledPlan(
        job_id="oracle",
        attempt=1,
        material="gold",
        passes=(PlanPass("fill", PARAMS, tuple(MarkPath(tuple(p)) for p in paths)),),
        preview=tuple(preview),
        bounds_mm=(-45.0, -45.0, 45.0, 45.0),
        mark_length_mm=0.0,
        jump_length_mm=0.0,
        est_seconds=0.0,
        digest="0a" * 32,
    )


@dataclass
class Ours:
    """SafeLink in the galvoplotter dialect on the simulator, open, with the plan prepared."""

    field: FieldCalibration
    plan: CompiledPlan
    cor: object = None

    def __post_init__(self) -> None:
        self.clock = SimClock()
        self.sim = SimLmc(self.clock, SimOptions(speed_tick_ms=1.0))
        self.link = SafeLink(
            self.sim,
            SETTINGS,
            self.field,
            cor=self.cor,
            redeem=lambda permit, digest, now: True,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )
        self.mark = compile_mark(self.plan, self.field, SETTINGS)
        self.preview = compile_preview(self.plan, self.field, SETTINGS, seconds=PREVIEW_SECONDS)
        self.seen = 0

    def ready(self) -> Ours:
        self.link.open()
        self.link.prepare(self.mark, self.preview, self.plan, MarkLimits())
        self.take()
        return self

    def take(self) -> list[Entry]:
        """What the board received since the last call, decoded, without ReadPort polls."""
        out: list[Entry] = []
        for record in self.sim.records[self.seen :]:
            if record.kind == "list":
                out += decode_write(record.data)
            elif record.opcode != op.ReadPort:
                out.append(("single", op.opcode_name(record.opcode), tuple(record.data)))
        self.seen = len(self.sim.records)
        return out

    def engrave(self) -> None:
        # The foot has lifted after the completed hold (the owner's decision of 2026-11-16:
        # the start's own pedal reading must show the pedal released; it read pressed).
        self.sim.set_input(PEDAL, 1)
        permit = Permit(job_digest=self.mark.digest, issued_at=self.clock.now(), nonce="n")
        self.link.start_engrave(permit)

    def finish(self) -> None:
        for _ in range(500):
            if self.link.pump().finished:
                return
            self.clock.sleep(0.01)
        raise AssertionError("the mark job did not finish")


SMALL_PLAN = make_plan(
    [
        ((1.0, 2.0), (10.0, 2.0), (10.0, 7.0)),
        ((-5.0, -5.0), (5.0, -5.0)),
    ]
)


# ===================================================================== connect and init


def write_cor(path, layout: str) -> None:
    """A synthetic correction file of the given layout at its exact size, with positive,
    negative, rounding-half and near-zero offsets."""
    values = []
    for index in range(4225):
        dx = (index % 41) - 20 + (0.5 if index % 7 == 0 else 0.0)
        dy = -((index % 23) * 3.25) + (0.4 if index % 5 == 0 else 0.0)
        values.append((dx, dy))
    if layout == "float":
        head = bytearray(0x210)
        label = "LMC1COR_1.0".encode("utf-16-le")
        head[: len(label)] = label
        struct.pack_into("<d", head, 0x170, 524.288)
        table = b"".join(struct.pack("<dd", dx, dy) for dx, dy in values)
    else:
        head = bytearray(0x24)
        head[:11] = b"JCZ_COR_2_1"
        struct.pack_into("<d", head, 0x1C, 524.288)
        table = b"".join(struct.pack("<ii", round(dx), round(dy)) for dx, dy in values)
        table += struct.pack("<i", 7)  # the 4 bytes after the B4's table (A12)
    path.write_bytes(bytes(head) + table)


@pytest.mark.parametrize("layout", [None, "float", "int"])
def test_connect_and_init_equals_galvoplotter(tmp_path, layout):
    cor_path = None
    if layout is not None:
        cor_path = tmp_path / f"{layout}.cor"
        write_cor(cor_path, layout)
    controller, connection = galvoplotter(B4, cor_path, connect=False)
    controller.connect_if_needed()  # opens the fake connection, then runs init_laser()
    theirs = connection.take()
    assert connection.opens == 1

    ours = Ours(B4, SMALL_PLAN, cor=None if cor_path is None else read_cor(cor_path))
    ours.link.open()

    lines = sum(1 for entry in theirs if entry[1] == "WriteCorLine")
    assert lines == (0 if layout is None else 4225)
    assert theirs[:3] == [single("GetSerialNo"), single("GetVersion", 0), single("Reset")]
    assert ours.take() == [*SAFE_STATE, *theirs, *harmless_list(B4)]  # C1 before, K1 after


# ======================================================================== red light


@FIELDS
def test_red_light_list_of_a_square_traced_three_times_equals_galvoplotter(field):
    ours = Ours(field, make_plan([((0.0, 0.0), (1.0, 0.0))])).ready()
    (packet,), (loop_packet,) = (chunk.packets for chunk in ours.preview.chunks)

    def jumps_in(list_packet: bytes) -> int:
        return sum(1 for opcode, _ in iter_packet(list_packet) if opcode == op.listJumpTo)

    # The square, traced three times, in each list; the lead-in's jump from the centre first.
    # (Until 2026-11-19: one list, with a jump home at its end, R5.)
    assert jumps_in(packet) == 1 + 3 * len(SQUARE)
    assert jumps_in(loop_packet) == 3 * len(SQUARE)

    controller, connection = galvoplotter(field)
    galvoplotter_light_loops(controller, SQUARE, field, loops=3)
    controller.initial_configuration()
    theirs = connection.take()
    leaves_lighting = [
        single("Fiber_SetMo", 0),
        single("WritePort", LIGHT),
        single("GetMarkTime", 3),
    ]

    ours.link.start_preview()
    ours.link.pump()
    upload = ours.take()
    ours.clock.sleep(0.2)  # the list has run to its end
    assert not ours.sim.running

    # The whole upload, list bytes included, is galvoplotter's, with nothing added (until
    # 2026-11-19 its list was ended with a jump home by galvoplotter's own call, R5).
    assert upload == theirs[: len(upload)]
    # galvoplotter leaves lighting with these three; SafeLink leaves a preview by its stop
    # (K3), which writes the port to 0 where galvoplotter keeps the red pointer on (C5).
    assert theirs[len(upload) :] == leaves_lighting

    # Added 2026-11-19: the next list, our loop list, is what galvoplotter writes when it
    # lights the square again from where its beam rests, on the square's first corner.
    galvoplotter_light_loops(controller, SQUARE, field, loops=3, lead_in=False)
    controller.initial_configuration()
    theirs = connection.take()
    ours.link.pump()  # the lead-in is seen to have ended: the loop list goes up
    upload = ours.take()
    assert any(entry[1] == "listJumpTo" for entry in upload)
    assert upload == theirs[: len(upload)]
    assert theirs[len(upload) :] == leaves_lighting
    ours.clock.sleep(0.2)
    assert not ours.sim.running
    assert ours.sim.flags_of(DISTANCE_WORD) == ()

    ours.link.stop("preview over")
    ending = ours.take()
    assert ending == exit_sequence(field)


def test_red_light_jump_speed_word_is_galvoplotters_in_the_b4_field():
    """The smallest reproduction of the speed-word difference: one preview list on the
    machine's own 125 mm field. 3000 mm/s at 524.288 units per mm is 1572.864 counts."""
    ours = Ours(B4, make_plan([((0.0, 0.0), (1.0, 0.0))]))
    (packet,) = ours.preview.chunks[0].packets
    ours_speed = [params[0] for opcode, params in iter_packet(packet) if opcode == op.listJumpSpeed]

    controller, connection = galvoplotter(B4)
    galvoplotter_light_loops(controller, SQUARE, B4, loops=1)
    controller.initial_configuration()
    theirs_speed = [p[0] for kind, name, p in connection.take() if name == "listJumpSpeed"]

    assert theirs_speed == [math.floor(3000 * 65536 / 125 / 1000)] == [1572]
    assert ours_speed == theirs_speed


# ============================================================================== mark


@FIELDS
def test_mark_of_a_plan_that_fits_one_chunk_equals_galvoplotter(field):
    ours = Ours(field, SMALL_PLAN).ready()
    assert [len(chunk.packets) for chunk in ours.mark.chunks] == [1]

    controller, connection = galvoplotter(field)
    controller.marking_configuration()
    galvoplotter_marks(controller, SMALL_PLAN, field)
    controller.initial_configuration()
    theirs = connection.take()
    assert theirs[:3] == [
        single("ResetList"),
        single("WritePort", LASER_BIT),
        single("Fiber_SetMo", 1),  # R1: ours never sends this
    ]
    assert theirs[-5:] == [
        single("SetEndOfList", 0),
        single("ExecuteList"),
        single("Fiber_SetMo", 0),
        single("WritePort", 0),
        single("GetMarkTime", 3),
    ]
    their_list = commands_only(theirs)
    assert len(theirs) == 3 + len(their_list) + 1 + 5  # and one END entry: one packet

    ours.engrave()
    ours.finish()
    assert len(ours.sim.emissions) == 3
    our_list = as_ours(their_list)  # R1, C3, C2, R5
    assert ours.take() == [
        single("ResetList"),
        *our_list,
        end_of_packet(LIST_COMMANDS - len(our_list)),
        single("SetEndOfList", 0),
        single("WritePort", LASER_BIT),  # L1: after the upload
        single("ExecuteList"),
        *after_the_last_chunk(field),  # K2, R4
    ]
    assert all(change.source == "list" for change in ours.sim.mo_log if change.value == 1)


@FIELDS
def test_mark_that_starts_at_the_centre_equals_galvoplotter(field):
    """A path whose first point is where the beam already is (the centre, as both sides
    believe after connecting) is marked without a jump to it by galvoplotter, and without
    the jump delay, which galvoplotter then sets before its first real jump. Ours always
    sets the jump delay in the chunk's head and always jumps to the first point, here with
    a length of 0 (D4): a chunk relies on nothing an earlier list left behind."""
    plan = make_plan([((0.0, 0.0), (5.0, 0.0)), ((5.0, 3.0), (0.0, 3.0))])
    ours = Ours(field, plan).ready()

    controller, connection = galvoplotter(field)
    controller.marking_configuration()
    galvoplotter_marks(controller, plan, field)
    controller.initial_configuration()
    theirs = commands_only(connection.take())
    delay = listed("listJumpDelay", SETTINGS.jump_delay)
    first_mark = next(index for index, entry in enumerate(theirs) if entry[1] == "listMarkTo")
    assert theirs.count(delay) == 1
    assert theirs.index(delay) > first_mark  # galvoplotter: only before its first real jump
    assert all(entry[1] != "listJumpTo" for entry in theirs[:first_mark])
    without_delay = [entry for entry in theirs if entry != delay]
    as_d4 = [
        *without_delay[:first_mark],
        delay,  # D4: in the head
        listed("listJumpTo", *HOME, 0, 0),  # D4: the jump to the first point, of no length
        *without_delay[first_mark:],
    ]

    ours.engrave()
    ours.finish()
    assert commands_only(first_packet(ours.take())) == as_ours(as_d4)


@FIELDS
def test_mark_with_two_points_on_one_galvo_word_equals_galvoplotter(field):
    """A path with a step shorter than half a galvo unit: both points round to the same
    word. galvoplotter's mark() skips a mark to where the beam already is, and so does
    ours (the defect D3, fixed): a mark of no length would hold the gate open on one spot."""
    plan = make_plan([((1.0, 2.0), (1.0, 2.0005), (6.0, 2.0005))])
    ours = Ours(field, plan).ready()

    controller, connection = galvoplotter(field)
    controller.marking_configuration()
    galvoplotter_marks(controller, plan, field)
    controller.initial_configuration()
    theirs = commands_only(connection.take())
    assert sum(1 for entry in theirs if entry[1] == "listMarkTo") == 1

    ours.engrave()
    ours.finish()
    assert commands_only(first_packet(ours.take())) == as_ours(theirs)


# ========================================================================== abort


ZIGZAG = tuple((0.02 * step, 1.0 + 0.02 * (step % 2)) for step in range(900))


@FIELDS
def test_abort_in_the_middle_of_a_mark_equals_galvoplotter(field):
    """A one-chunk mark of four packets, stopped while it runs. galvoplotter starts a list
    after its third packet, so it is running there while the fourth is still being built."""
    plan = make_plan([ZIGZAG])
    ours = Ours(field, plan).ready()
    assert [len(chunk.packets) for chunk in ours.mark.chunks] == [4]

    controller, connection = galvoplotter(field)
    controller.marking_configuration()
    galvoplotter_marks(controller, plan, field)
    assert controller._list_executing  # galvoplotter's own flag: its list is running
    # Read only, from the oracle: the fourth packet galvoplotter was still building.
    building = decode_write(bytes(controller._active_list))
    running = connection.take()
    controller.abort()
    aborting = connection.take()

    ends = [index for index, entry in enumerate(running) if entry[1] == END]
    assert len(ends) == 3
    assert running[:3] == [
        single("ResetList"),
        single("WritePort", LASER_BIT),
        single("Fiber_SetMo", 1),  # R1: ours never sends this
    ]
    assert running[-1] == single("ExecuteList")
    assert singles_only(running[3:-1]) == [single("SetEndOfList", 0)] * 3
    their_list = [*commands_only(running), *commands_only(building)]

    ours.engrave()
    ours.clock.sleep(0.05)
    assert ours.sim.running
    assert ours.sim.emissions
    started = ours.take()
    ours.link.stop("abort")
    stopped = ours.take()

    # The same commands in the same order, with the listed differences (R1 at the head
    # moves every packet boundary by one command, so the lists are compared as streams).
    assert commands_only(started) == as_ours(their_list)  # R1, C3, C2, R5
    assert singles_only(started) == [
        single("ResetList"),
        *[single("SetEndOfList", 0)] * 4,  # K4: the whole chunk first
        single("WritePort", LASER_BIT),  # L1
        single("ExecuteList"),  # K4: once, after the last packet
    ]
    packet_ends = [index for index, entry in enumerate(started) if entry[1] == END]
    assert len(packet_ends) == 4
    assert all(started[index + 1] == single("SetEndOfList", 0) for index in packet_ends)
    assert aborting == [
        single("StopExecute"),
        single("Fiber_SetMo", 0),
        single("ResetList"),
        end_of_packet(LIST_COMMANDS),  # one listEndOfList and padding
        single("SetEndOfList", 0),
        # no ExecuteList: galvoplotter believed a list was running
        single("Fiber_SetMo", 0),
        single("WritePort", 0),
    ]
    assert stopped == exit_sequence(field)  # K3, R2, R4, R5
    assert ours.sim.mo_on is False


# =================================================================== a whole session


def test_first_jump_of_a_mark_after_a_preview_has_galvoplotters_distance_word():
    """Preview, then engrave, as an operator does. The fourth word of a jump is the distance
    from the previous point (contract, dialect table), and galvoplotter measures the first
    jump of the mark from where its red-light list left the beam.

    DEFECT D1, fixed by ruling 5: ours measured that jump from the centre, while its own
    red-light list had left the beam on the outline. From ruling 5 until 2026-11-19 every
    list of ours ended with a jump to the centre. Since 2026-11-19 a red-light list ends on
    the outline again (owner requirement), on purpose this time, and what brings the
    beam to the centre before the mark is the harmless list, which SafeLink always runs
    between a preview and the first chunk. Driven the same way (a jump to the centre
    between its red light and its mark, by galvoplotter's own call), galvoplotter measures
    the mark's first jump from the centre too, and the two words are the same. The
    simulator, which knows where the beam really is, flags no wrong length word anywhere
    in the session: the defect has not come back."""
    plan = make_plan([((20.0, 5.0), (30.0, 5.0))])
    ours = Ours(EXACT, plan).ready()

    controller, connection = galvoplotter(EXACT)
    galvoplotter_light_loops(controller, SQUARE, EXACT, loops=3)
    controller.light(*HOME)  # what our harmless list does before the mark
    controller.initial_configuration()
    connection.take()
    controller.marking_configuration()
    galvoplotter_marks(controller, plan, EXACT)
    controller.initial_configuration()
    their_jumps = [entry for entry in connection.take() if entry[1] == "listJumpTo"]

    ours.link.start_preview()
    ours.link.pump()
    ours.clock.sleep(0.2)  # the preview list has run to its end
    assert not ours.sim.running
    # On the outline's first corner (it was the centre until 2026-11-19).
    assert ours.sim.position == galvo_words(SQUARE[0], EXACT)
    ours.take()
    ours.engrave()
    ours.finish()
    # From a preview SafeLink always sends StopExecute first, also when the list has
    # ended, and then cannot know where the beam is: the harmless list's jump home comes
    # before the chunk. Leave that jump out; it says the longest length there is.
    our_jumps = [
        entry for entry in ours.take() if entry[1] == "listJumpTo" and entry[2][3] != 0xFFFF
    ]

    assert our_jumps[0] == their_jumps[0]
    assert our_jumps[0][2][3] == math.isqrt((20 * 512) ** 2 + (5 * 512) ** 2)  # from the centre
    assert ours.sim.flags_of(DISTANCE_WORD) == ()


def test_first_jump_of_a_mark_after_a_stopped_preview_starts_from_the_centre_too():
    """The same, with the red-light list stopped part-way round, as it is when the operator
    holds the pedal during the preview. Nobody knows then where the beam is. SafeLink runs
    the harmless list first, whose jump home says the longest length there is (R5), and
    only then the chunk, whose first jump is measured from the centre. No length word in
    the session is wrong, and the only one that is longer than its move is that jump's."""
    plan = make_plan([((20.0, 5.0), (30.0, 5.0))])
    ours = Ours(EXACT, plan).ready()

    ours.link.start_preview()
    ours.link.pump()
    ours.clock.sleep(0.011)  # part-way round the square
    assert ours.sim.running
    ours.take()
    ours.engrave()
    start = ours.take()
    ours.finish()
    ours.clock.sleep(0.2)  # the harmless list after the job has run too

    assert start[:2] == [single("StopExecute"), single("ResetList")]
    assert start[: 1 + len(harmless_list(EXACT))] == [
        single("StopExecute"),
        *harmless_list(EXACT),
    ]
    first_jump = next(entry for entry in start[9:] if entry[1] == "listJumpTo")
    assert first_jump[2][3] == math.isqrt((20 * 512) ** 2 + (5 * 512) ** 2)
    assert ours.sim.flags_of(DISTANCE_WORD) == ()
    longest = ours.sim.flags_of(LONGEST_DISTANCE_WORD)
    assert len(longest) == 3  # the harmless lists of open(), of this start, and after the job
    assert len(ours.sim.emissions) == 1


def test_first_jump_of_a_second_job_has_galvoplotters_distance_word():
    """Two jobs in one session, no preview.

    DEFECT D1, fixed by ruling 5: this dialect's harmless list held no jump and its chunks
    did not jump home, so the beam stayed where a job's last mark ended, while the next
    job's first jump was measured from the centre. Now every chunk ends with a jump to the
    centre (and the harmless list is one). Driven the same way, with that jump at each
    job's end by its own goto(), galvoplotter measures the second job's first jump from
    the centre as well."""
    plan = make_plan([((20.0, 5.0), (30.0, 5.0))])
    ours = Ours(EXACT, plan).ready()

    controller, connection = galvoplotter(EXACT)
    for _ in range(2):
        controller.marking_configuration()
        galvoplotter_marks(controller, plan, EXACT)
        controller.goto(*HOME)  # R5, by galvoplotter's own call
        controller.initial_configuration()
    their_jumps = [entry for entry in connection.take() if entry[1] == "listJumpTo"]

    ours.engrave()
    ours.finish()
    ours.link.prepare(ours.mark, ours.preview, ours.plan, MarkLimits())
    ours.engrave()
    ours.finish()
    # Ours has the harmless list's jump home after each job as well; leave those out.
    our_jumps = [
        entry for entry in ours.take() if entry[1] == "listJumpTo" and entry[2][3] != 0xFFFF
    ]

    assert len(our_jumps) == len(their_jumps) == 4  # out and home, twice
    assert our_jumps == their_jumps
    assert ours.sim.flags_of(DISTANCE_WORD) == ()
