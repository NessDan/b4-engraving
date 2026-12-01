"""laserstation.tools.doctor: the commissioning commands, run against the simulated controller.

The contract is station.md ("tools/doctor.py") as changed by station-addendum.md section 5.
Every command here talks to a ``SimLmc`` on virtual time through the doctor's own byte log
and a ``SafeLink``. The tests that matter most are in "nothing can emit": whatever its
arguments, no doctor command makes the simulator record an emission or receive a command
that could cause one, and every byte reaches the simulator through ``SafeLink``'s one write.
"""

from __future__ import annotations

import argparse
import hashlib
import struct
import sys
import threading
import time
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from laserstation.config import StationConfig, station_config_from_dict
from laserstation.lmc import dialect
from laserstation.lmc import opcodes as op
from laserstation.lmc.packets import (
    COMMAND_BYTES,
    LIST_BYTES,
    LIST_COMMANDS,
    decode_command,
    iter_packet,
)
from laserstation.lmc.simlmc import (
    DISTANCE_WORD,
    FORBIDDEN_OPCODE,
    SimClock,
    SimFaults,
    SimLmc,
    SimOptions,
)
from laserstation.lmc.verify import verify_preview
from laserstation.tools import doctor
from laserstation.ui.indicator import Blink, RecordingIndicator

STATION_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = STATION_ROOT / "config" / "station.example.toml"

PEDAL_BIT = 15
RELEASED, PRESSED = 1, 0
IDLE_WORD = 0xFFFA
WHEN = datetime(2026, 11, 16, 9, 30, 0, tzinfo=UTC)

COR_LABEL = b"JCZ_COR_2_1"
COR_BYTES = 33_840  # the last 4 bytes are outside the table (A12)


def cor_bytes() -> bytes:
    """A correction file in the integer layout at its exact size, every entry different."""
    data = bytearray(COR_BYTES)
    data[: len(COR_LABEL)] = COR_LABEL
    struct.pack_into("<d", data, 0x1C, 524.288)
    for index in range(4225):
        struct.pack_into("<ii", data, 0x24 + 8 * index, index % 13 - 6, -(index % 7))
    return bytes(data)


def document(tmp_path: Path, *, learned: bool = True, dialect: str = "ezcad") -> dict:
    """The shipped example in hardware mode, with folders in tmp_path and a correction file."""
    doc = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    doc["mode"] = "hardware"
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        doc[key] = str(folder)
    cor = tmp_path / "jcz11.cor"
    cor.write_bytes(cor_bytes())
    doc["field"]["cor_file"] = str(cor)
    doc["field"]["cor_sha256"] = hashlib.sha256(cor.read_bytes()).hexdigest()
    doc["controller"]["dialect"] = dialect
    if learned:
        doc["controller"]["pedal_bit"] = PEDAL_BIT
        doc["controller"]["pedal_pressed_level"] = PRESSED
        doc["controller"]["idle_input_word"] = IDLE_WORD
    doc["indicator"]["kind"] = "none"
    return doc


def load(doc: dict) -> StationConfig:
    return station_config_from_dict(doc, source="test.toml")


class Bench:
    """One simulated controller on virtual time, and what the doctor printed."""

    def __init__(self, tmp_path: Path, options: SimOptions | None = None) -> None:
        self.clock = SimClock()
        self.sim = SimLmc(self.clock, options or SimOptions(idle_inputs=IDLE_WORD))
        self.lines: list[str] = []
        self.indicator = RecordingIndicator()
        self.usb_root = tmp_path / "usb"
        self.usb_root.mkdir(exist_ok=True)
        self.opened = 0
        self.answer = "n"
        """What the person at the machine types when the doctor asks (``run-dry``)."""
        self.asked: list[str] = []
        self.asked_while: list[int] = []
        self.env = doctor.DoctorEnv(
            ask=self._ask,
            open_transport=self._transport,
            clock=self.clock.now,
            sleep=self.clock.sleep,
            now=lambda: WHEN,
            usb_root=self.usb_root,
            make_indicator=lambda _config: self.indicator,
            out=self.lines.append,
            tap_timeout_s=20.0,
        )

    def _transport(self, _settings: object) -> SimLmc:
        self.opened += 1
        return self.sim

    def _ask(self, question: str) -> str:
        self.asked.append(question)
        # What the board held while the question stood (run-dry asks after its stop).
        self.asked_while.append(len(self.sim.memory))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def tap(self, at: float, bit: int = PEDAL_BIT) -> None:
        self.sim.script_input(bit, [(at, PRESSED), (at + 0.25, RELEASED)])


def run(argv: list[str], config: StationConfig | None, bench: Bench) -> int:
    parser = argparse.ArgumentParser(prog="laserctl doctor")
    doctor.add_arguments(parser)
    args = parser.parse_args(argv)

    def load_config() -> StationConfig:
        assert config is not None
        return config

    return doctor.run(args, load_config, bench.env)


def assert_nothing_could_emit(sim: SimLmc) -> None:
    assert sim.emissions == ()
    for record in sim.records:
        if record.kind == "single":
            assert not op.classify(record.opcode, record.data).emission_capable, record
        else:
            for opcode, params in iter_packet(record.data):
                assert not op.classify(opcode, params).emission_capable, op.opcode_name(opcode)
    assert all(change.value == 0 for change in sim.mo_log)
    assert not sim.mo_on
    assert sim.flags_of(FORBIDDEN_OPCODE) == ()
    assert sim.port_word == 0
    assert not sim.memory_can_emit


def singles(sim: SimLmc, opcode: int) -> list[tuple[int, ...]]:
    return [r.data for r in sim.records if r.kind == "single" and r.opcode == opcode]


def light_word(config: StationConfig) -> int:
    return 1 << config.controller.red_light_bit


@pytest.fixture
def config(tmp_path: Path) -> StationConfig:
    return load(document(tmp_path))


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path)


# --------------------------------------------------------------------------- the parser


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="laserctl doctor")
    doctor.add_arguments(parser)
    return parser.parse_args(argv)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["usb"], {"doctor_command": "usb"}),
        (["connect"], {"doctor_command": "connect"}),
        (["inputs"], {"doctor_command": "inputs", "seconds": 10.0, "watch_attach": False}),
        (
            ["inputs", "--seconds", "60", "--watch-attach", "--wait-seconds", "30"],
            {"seconds": 60.0, "watch_attach": True, "wait_seconds": 30.0},
        ),
        (["pedal-learn"], {"doctor_command": "pedal-learn", "phase_seconds": 4.0}),
        (["pedal-learn", "--phase-seconds", "6"], {"phase_seconds": 6.0}),
        (["redlight", "on"], {"doctor_command": "redlight", "state": "on", "seconds": 30.0}),
        (["redlight", "off"], {"state": "off"}),
        (["redlight", "on", "--seconds", "300"], {"seconds": 300.0}),
        (
            ["square"],
            {"doctor_command": "square", "mm": 20.0, "seconds": 20.0, "at": (0.0, 0.0)},
        ),
        (["square", "--mm", "50", "--seconds", "5"], {"mm": 50.0, "seconds": 5.0}),
        # Added 2026-11-19: the square's centre, in field millimetres.
        (["square", "--at", "5,-3.5"], {"at": (5.0, -3.5), "mm": 20.0}),
        (["square", "--mm", "5", "--at=-31.5,16"], {"at": (-31.5, 16.0), "mm": 5.0}),
        (["square", "--at", " 0 , 0 "], {"at": (0.0, 0.0)}),
        (["arrow"], {"doctor_command": "arrow", "seconds": 20.0}),
        (["timing"], {"doctor_command": "timing"}),
        (["stop-test"], {"doctor_command": "stop-test"}),
        (["remark-test"], {"doctor_command": "remark-test", "seconds": 120.0}),
        (["remark-test", "--seconds", "30"], {"seconds": 30.0}),
        (["cor"], {"doctor_command": "cor", "file": None}),
        (["cor", "x.cor"], {"file": "x.cor"}),
        (["log-summary", "a.log"], {"doctor_command": "log-summary", "file": "a.log"}),
    ],
)
def test_the_parser_reads_every_command(argv: list[str], expected: dict) -> None:
    args = parse(argv)
    for key, value in expected.items():
        assert getattr(args, key) == value


@pytest.mark.parametrize(
    "argv",
    [
        ["redlight"],
        ["redlight", "blink"],
        ["redlight", "on", "--seconds", "301"],
        ["redlight", "on", "--seconds", "0"],
        ["square", "--mm", "4.9"],
        ["square", "--mm", "101"],
        ["square", "--mm", "nan"],
        ["square", "--seconds", "301"],
        ["square", "--at", "5"],
        ["square", "--at", "5,6,7"],
        ["square", "--at", "5;6"],
        ["square", "--at", "a,b"],
        ["square", "--at", "nan,0"],
        ["square", "--at", "0,inf"],
        ["square", "--at", ""],
        # A negative X needs the "=" form: without it the parser takes the value for an
        # option. The help and the contract say so.
        ["square", "--at", "-31.5,16"],
        ["arrow", "--at", "1,1"],  # only the square can be placed
        ["arrow", "--seconds", "-1"],
        ["inputs", "--seconds", "601"],
        ["pedal-learn", "--phase-seconds", "1.9"],
        ["remark-test", "--seconds", "inf"],
        ["log-summary"],
        ["fire"],
    ],
)
def test_the_parser_refuses_what_is_out_of_range(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        parse(argv)
    assert info.value.code == 2
    assert "Traceback" not in capsys.readouterr().err


# ------------------------------------------------------------------------- refusals


GATED = [
    ["redlight", "on", "--seconds", "1"],
    ["redlight", "off"],
    ["square", "--seconds", "1"],
    ["arrow", "--seconds", "1"],
    ["timing"],
    ["stop-test"],
    ["remark-test", "--seconds", "10"],
]
OPENING = [["connect"], ["inputs", "--seconds", "1"], ["pedal-learn"], *GATED]


@pytest.mark.parametrize("argv", GATED, ids=lambda a: a[0])
def test_before_the_pedal_is_learned_a_command_that_moves_or_switches_does_not_exist(
    argv: list[str], tmp_path: Path, bench: Bench
) -> None:
    config = load(document(tmp_path, learned=False))

    assert run(argv, config, bench) == 1

    assert "pedal-learn" in bench.text
    assert bench.opened == 0
    assert bench.sim.records == ()


@pytest.mark.parametrize("argv", OPENING, ids=lambda a: a[0])
def test_nothing_is_opened_while_the_station_holds_its_lock(
    argv: list[str], config: StationConfig, bench: Bench
) -> None:
    with doctor.hold_station_lock(config.run_dir):
        assert run(argv, config, bench) == 1

    assert "station service" in bench.text
    assert bench.opened == 0


def test_the_lock_is_seen_as_held_and_free(config: StationConfig) -> None:
    assert not doctor.station_lock_held(config.run_dir)
    with doctor.hold_station_lock(config.run_dir):
        assert doctor.station_lock_held(config.run_dir)
        with pytest.raises(doctor.StationLockHeld), doctor.hold_station_lock(config.run_dir):
            pass
    assert not doctor.station_lock_held(config.run_dir)


def test_the_doctor_and_the_station_service_take_the_same_lock(config: StationConfig) -> None:
    from laserstation import stationd  # noqa: PLC0415  (only this test needs the service)

    held = stationd.take_lock(config.run_dir)
    assert held is not None
    try:
        assert doctor.station_lock_held(config.run_dir)
    finally:
        held.release()
    with doctor.hold_station_lock(config.run_dir):
        assert stationd.take_lock(config.run_dir) is None
    assert doctor.LOCK_NAME == stationd.LOCK_NAME


@pytest.mark.parametrize("argv", OPENING, ids=lambda a: a[0])
def test_nothing_is_opened_in_simulated_mode(argv: list[str], tmp_path: Path, bench: Bench) -> None:
    doc = document(tmp_path)
    doc["mode"] = "simulated"

    assert run(argv, load(doc), bench) == 1

    assert "simulated mode" in bench.text
    assert bench.opened == 0


@pytest.mark.parametrize("argv", OPENING, ids=lambda a: a[0])
def test_nothing_is_opened_without_a_correction_file_or_its_waiver(
    argv: list[str], tmp_path: Path, bench: Bench
) -> None:
    doc = document(tmp_path)
    doc["field"]["cor_file"] = "none"
    doc["field"]["cor_sha256"] = "none"

    assert run(argv, load(doc), bench) == 1

    assert "correction file" in bench.text
    assert bench.opened == 0


def test_a_correction_file_changed_since_the_configuration_was_read_is_refused(
    config: StationConfig, bench: Bench
) -> None:
    assert config.field.cor_file is not None
    Path(config.field.cor_file).write_bytes(cor_bytes()[:-8] + struct.pack("<ii", 1, 1))

    assert run(["connect"], config, bench) == 1

    assert "SHA-256" in bench.text
    assert bench.opened == 0


def test_with_the_waiver_the_controller_is_opened_without_a_table(
    tmp_path: Path, bench: Bench
) -> None:
    doc = document(tmp_path)
    doc["field"]["cor_file"] = "none"
    doc["field"]["cor_sha256"] = "none"
    doc["allow_no_correction"] = True

    assert run(["connect"], load(doc), bench) == 0

    assert singles(bench.sim, op.WriteCorTable) == [(0, 0, 0, 0, 0)]


# ------------------------------------------------------------------------------ usb


def fake_device(root: Path, name: str, vendor: str, product: str) -> None:
    folder = root / name
    folder.mkdir()
    (folder / "idVendor").write_text(vendor + "\n", encoding="ascii")
    (folder / "idProduct").write_text(product + "\n", encoding="ascii")


def test_usb_lists_the_makers_devices_and_says_what_each_is(
    config: StationConfig, bench: Bench
) -> None:
    fake_device(bench.usb_root, "1-1", "9588", "9899")
    fake_device(bench.usb_root, "1-2", "9588", "9980")
    fake_device(bench.usb_root, "1-3", "9588", "1234")
    fake_device(bench.usb_root, "1-4", "046d", "c52b")
    (bench.usb_root / "usb1-interface").mkdir()  # a folder with no idVendor, as interfaces are

    assert run(["usb"], config, bench) == 0

    text = bench.text
    assert "9588:9899" in text
    assert "running" in text
    assert "9588:9980" in text
    assert "firmware" in text
    assert "9588:1234" in text
    assert "not open" in text
    assert "046d" not in text
    assert bench.opened == 0


def test_usb_says_when_nothing_from_the_maker_is_there(config: StationConfig, bench: Bench) -> None:
    assert run(["usb"], config, bench) == 0
    assert "No device from vendor 9588" in bench.text


def test_usb_without_a_device_folder_says_it_cannot_look(
    config: StationConfig, bench: Bench
) -> None:
    bench.env.usb_root = bench.usb_root / "missing"
    assert run(["usb"], config, bench) == 1
    assert "cannot" in bench.text


def test_usb_works_before_the_pedal_is_learned_and_while_the_station_runs(
    tmp_path: Path, bench: Bench
) -> None:
    config = load(document(tmp_path, learned=False))
    fake_device(bench.usb_root, "1-1", "9588", "9899")
    with doctor.hold_station_lock(config.run_dir):
        assert run(["usb"], config, bench) == 0
    assert "9588:9899" in bench.text


# -------------------------------------------------------------------------- connect


def test_connect_prints_serial_version_and_status_and_closes_with_the_exit_sequence(
    tmp_path: Path, bench: Bench
) -> None:
    config = load(document(tmp_path, learned=False))

    assert run(["connect"], config, bench) == 0

    text = bench.text
    assert "About to" in bench.lines[0]
    assert "0x0007 0x0006" in text  # the simulator's serial words
    assert "0x4C02 0x0009" in text  # its version words
    assert "0x0220" in text
    assert "ready" in text
    assert "not busy" in text
    assert len(singles(bench.sim, op.WriteCorLine)) == 4225
    assert not bench.sim.is_open
    last = [r for r in bench.sim.records if r.kind == "single"][-2:]
    assert [(r.opcode, r.data[0]) for r in last] == [(op.Fiber_SetMo, 0), (op.WritePort, 0)]
    assert_nothing_could_emit(bench.sim)


def test_a_controller_with_another_serial_is_refused_in_plain_words(
    tmp_path: Path, bench: Bench
) -> None:
    doc = document(tmp_path)
    doc["controller"]["board_serial"] = [0, 9, 9, 0]

    assert run(["connect"], load(doc), bench) == 1

    assert "serial" in bench.text
    assert "Traceback" not in bench.text


# --------------------------------------------------------------------------- byte log


def read_log(config: StationConfig) -> list[tuple[str, bytes]]:
    logs = sorted((config.state_dir / "doctor").glob("*.log"))
    assert len(logs) == 1
    transfers = []
    for line in logs[0].read_text(encoding="ascii").splitlines():
        if line.startswith("#") or line.startswith("!"):
            continue
        _, direction, data = line.split()
        transfers.append((direction, bytes.fromhex(data)))
    return transfers


def test_every_byte_in_both_directions_is_in_the_log(config: StationConfig, bench: Bench) -> None:
    assert run(["connect"], config, bench) == 0

    transfers = read_log(config)
    sent = [data for direction, data in transfers if direction == "OUT"]
    received = [data for direction, data in transfers if direction == "IN"]
    on_board = [
        r.data if r.kind == "list" else _encoded(r.opcode, r.data) for r in bench.sim.records
    ]
    assert sent == on_board
    assert len(received) == bench.sim.read_count
    assert all(len(data) == 8 for data in received)
    assert str(config.state_dir / "doctor") in bench.text


def _encoded(opcode: int | None, params: object) -> bytes:
    return struct.pack("<6H", opcode, *params)  # type: ignore[misc]


def test_the_log_summary_decodes_a_doctor_log_one_command_a_line(
    config: StationConfig, bench: Bench
) -> None:
    assert run(["connect"], config, bench) == 0
    log = next((config.state_dir / "doctor").glob("*.log"))
    summary = Bench(config.state_dir)

    assert run(["log-summary", str(log)], None, summary) == 0

    lines = summary.lines
    assert any("OUT" in line and "StopExecute" in line for line in lines)
    assert any("OUT" in line and "GetSerialNo" in line for line in lines)
    assert sum("WriteCorLine" in line for line in lines) == 4225
    assert any("list packet" in line for line in lines)
    assert any("listJumpTo" in line for line in lines)
    assert any("IN" in line and "ready" in line for line in lines)


def test_the_log_summary_names_a_line_it_cannot_read(tmp_path: Path, bench: Bench) -> None:
    log = tmp_path / "odd.log"
    log.write_text("# a note\n0.000100 OUT 1f00\nnonsense\n", encoding="ascii")

    assert run(["log-summary", str(log)], None, bench) == 1

    assert "line 2" in bench.text
    assert "line 3" in bench.text


def test_every_byte_reaches_the_simulator_through_safelinks_one_write(
    config: StationConfig, tmp_path: Path
) -> None:
    callers: set[tuple[str, str]] = set()

    class Watched(SimLmc):
        def write(self, data: bytes) -> None:
            frame = sys._getframe(2)  # 0: here, 1: the doctor's byte log, 2: who sent it
            callers.add((frame.f_globals["__name__"], frame.f_code.co_name))
            super().write(data)

    bench = Bench(tmp_path)
    bench.sim = Watched(bench.clock, SimOptions(idle_inputs=IDLE_WORD))
    bench.tap(1.0)

    assert run(["square", "--seconds", "2"], config, bench) == 0

    assert callers == {("laserstation.lmc.link", "_write")}


# ------------------------------------------------------------------------- the tap


def test_a_command_that_moves_the_mirrors_waits_for_a_tap_and_says_so(
    config: StationConfig, bench: Bench
) -> None:
    bench.tap(3.0)

    assert run(["square", "--seconds", "1"], config, bench) == 0

    waiting = next(i for i, line in enumerate(bench.lines) if "Waiting for your tap" in line)
    assert any("About to" in line for line in bench.lines[:waiting])
    light_on = [r.time for r in bench.sim.records if r.opcode == op.WritePort and r.data[0]]
    assert light_on
    assert min(light_on) > 3.25


def test_without_a_tap_nothing_is_sent_but_the_connection_and_reads(
    config: StationConfig, bench: Bench
) -> None:
    bench.env.tap_timeout_s = 5.0

    assert run(["square", "--seconds", "1"], config, bench) == 1

    assert "No tap" in bench.text
    assert not [r for r in bench.sim.records if r.opcode == op.WritePort and r.data[0]]
    executes = singles(bench.sim, op.ExecuteList)
    assert len(executes) == 2  # the harmless list at open and again at close
    assert_nothing_could_emit(bench.sim)


def test_a_press_held_from_the_start_is_not_a_tap(config: StationConfig, bench: Bench) -> None:
    bench.env.tap_timeout_s = 5.0
    bench.sim.set_input(PEDAL_BIT, PRESSED)
    bench.sim.script_input(PEDAL_BIT, [(1.0, RELEASED)])

    assert run(["redlight", "on", "--seconds", "1"], config, bench) == 1

    assert "No tap" in bench.text
    assert not [r for r in bench.sim.records if r.opcode == op.WritePort and r.data[0]]


def test_a_tap_on_another_input_is_not_a_tap(config: StationConfig, bench: Bench) -> None:
    bench.env.tap_timeout_s = 5.0
    bench.tap(1.0, bit=14)

    assert run(["arrow", "--seconds", "1"], config, bench) == 1
    assert "No tap" in bench.text


# ------------------------------------------------------------------------ redlight


def test_redlight_on_keeps_the_pointer_on_for_its_time_then_runs_the_exit_sequence(
    config: StationConfig, bench: Bench
) -> None:
    bench.tap(1.0)

    assert run(["redlight", "on", "--seconds", "5"], config, bench) == 0

    light = light_word(config)
    changes = [(c.time, c.value) for c in bench.sim.port_log if c.source == "single"]
    on_at = next(t for t, value in changes if value == light)
    off_at = next(t for t, value in changes if t > on_at and value == 0)
    assert 5.0 <= off_at - on_at < 5.5
    assert any("5" in line and "s" in line for line in bench.lines)  # a countdown
    assert bench.sim.port_word == 0
    assert_nothing_could_emit(bench.sim)


@pytest.mark.parametrize(
    ("argv", "says"),
    [
        (["redlight", "on", "--seconds", "1"], "0x0220 (ready, not busy)"),
        (["redlight", "off"], "0x0220 (ready, not busy)"),
        (["square", "--seconds", "1"], ", busy)"),
        (["arrow", "--seconds", "1"], ", busy)"),
        (["timing"], "GetMarkTime answered 0x0000 0x"),
    ],
)
def test_what_came_back_is_printed_with_its_raw_words(
    config: StationConfig, bench: Bench, argv: list[str], says: str
) -> None:
    bench.tap(1.0)

    assert run(argv, config, bench) == 0

    assert says in bench.text


def test_redlight_off_switches_the_pointer_off(config: StationConfig, bench: Bench) -> None:
    bench.tap(1.0)

    assert run(["redlight", "off"], config, bench) == 0

    after_tap = [r for r in bench.sim.records if r.time > 1.25 and r.opcode == op.WritePort]
    assert after_tap
    assert after_tap[0].data[0] == 0
    assert not [r for r in bench.sim.records if r.opcode == op.WritePort and r.data[0]]


# --------------------------------------------------------------------- square, arrow


def traced_positions(sim: SimLmc) -> list[tuple[int, int]]:
    positions = []
    for record in sim.records:
        if record.kind == "list":
            for opcode, params in iter_packet(record.data):
                if opcode == op.listJumpTo:
                    positions.append((params[0], params[1]))
    return positions


HOME = (0x8000, 0x8000)


def trace_lists(sim: SimLmc, config: StationConfig) -> list[bytes]:
    """The list packets of a trace, in the order sent: everything but the harmless list,
    which the link runs when it connects and in its exit sequence."""
    harmless = dialect.harmless_packet(config.controller, config.field)
    packets = [record.data for record in sim.records if record.kind == "list"]
    assert packets[0] == harmless
    assert packets[-1] == harmless
    assert harmless not in packets[1:-1], "the beam was brought home in the middle of a trace"
    return packets[1:-1]


def jumps_of(packet: bytes) -> list[tuple[int, int]]:
    return [(p[0], p[1]) for opcode, p in iter_packet(packet) if opcode == op.listJumpTo]


def assert_traced_without_going_back_to_the_centre(
    sim: SimLmc, config: StationConfig, corners: list[tuple[int, int]]
) -> None:
    """owner requirement of 2026-11-19: the lead-in once, from the centre to the first
    corner, then the loop list every time, which begins and ends on that corner. No list of
    the trace jumps to the centre, and the board finds every length word true."""
    lists = trace_lists(sim, config)
    lead_in, *loops = lists
    assert len(loops) >= 2
    assert len(set(loops)) == 1
    assert loops[0] != lead_in
    assert jumps_of(lead_in)[0] == corners[0]
    assert jumps_of(lead_in)[-1] == jumps_of(loops[0])[-1] == corners[0]
    for packet in (lead_in, loops[0]):
        assert set(jumps_of(packet)) == set(corners)
        assert HOME not in jumps_of(packet)
    assert sim.flags_of(DISTANCE_WORD) == ()


def test_square_traces_the_square_around_the_centre_for_its_time(
    config: StationConfig, bench: Bench
) -> None:
    bench.tap(1.0)

    assert run(["square", "--mm", "50", "--seconds", "6"], config, bench) == 0

    positions = set(traced_positions(bench.sim))
    half = round(25 * 65536 / config.field.field_size_mm)
    corners = [(0x8000 + dx, 0x8000 + dy) for dx, dy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    corners = [(0x8000 + (x - 0x8000) * half, 0x8000 + (y - 0x8000) * half) for x, y in corners]
    assert set(corners) <= positions
    runs = singles(bench.sim, op.ExecuteList)
    assert len(runs) >= 4  # the list runs again and again for the six seconds
    assert any("traces" in line for line in bench.lines)
    assert "around the centre of the field" in bench.text
    # Since 2026-11-19 the dot stays on the square from one list to the next.
    assert_traced_without_going_back_to_the_centre(bench.sim, config, corners)
    assert "stays on the outline" in bench.text
    assert_nothing_could_emit(bench.sim)


@pytest.mark.parametrize("mm", ["5", "20", "50"])
def test_between_two_lists_of_a_trace_the_dot_waits_on_the_corner_only_a_moment(
    config: StationConfig, bench: Bench, mm: str
) -> None:
    """Between two lists the dot rests on the square's first corner until the doctor has
    read that the list ended and the link has uploaded the next. Read every 50 ms, as the
    doctor read at first, a 5 mm square waited there 37 ms in every 0.41 s (measured here
    on 2026-11-19), which would show as one bright corner on the alignment square; read
    every 10 ms (``TRACE_POLL_S``) it waits about that long at most."""
    bench.tap(1.0)
    assert run(["square", "--mm", mm, "--seconds", "4"], config, bench) == 0

    job = doctor.trace_job(doctor._square_points(float(mm)), config.controller, config.field)
    lead_in, loop = (chunk.est_seconds for chunk in job.chunks)
    # Every ExecuteList but the harmless list's at connect and in the exit sequence.
    began = [
        r.time for r in bench.sim.records if r.kind == "single" and r.opcode == op.ExecuteList
    ][1:-1]
    assert len(began) >= 4
    lasted = [lead_in, *[loop] * (len(began) - 1)]
    waits = [
        later - earlier - took
        for earlier, later, took in zip(began, began[1:], lasted, strict=False)
    ]
    assert doctor.TRACE_POLL_S == 0.01
    assert all(-1e-6 <= wait <= 0.0105 for wait in waits), waits


def square_corners(config: StationConfig, mm: float, at: tuple[float, float]):
    """The wire positions of a square's corners, trimmed for the red pointer, worked out
    here by the contract's own formula (lmc.md, "Coordinates")."""
    field = config.field
    assert not (field.swap_xy)
    assert not (field.flip_x)
    assert not (field.flip_y)
    units = 65536 / field.field_size_mm
    half = mm / 2
    corners = []
    for dx, dy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
        x = (at[0] + dx * half) * field.red_scale[0] + field.red_offset_mm[0]
        y = (at[1] + dy * half) * field.red_scale[1] + field.red_offset_mm[1]
        corners.append(
            (round(0x8000 + x * units * field.scale_x), round(0x8000 + y * units * field.scale_y))
        )
    return corners


@pytest.mark.parametrize(
    ("argv_at", "at"),
    [
        ("--at=-31.5,16", (-31.5, 16.0)),  # the top-left cell of the test grid
        ("--at=0,0", (0.0, 0.0)),
        ("--at=12,-20.25", (12.0, -20.25)),
    ],
)
def test_square_at_traces_the_square_about_that_point(
    tmp_path: Path, bench: Bench, argv_at: str, at: tuple[float, float]
) -> None:
    """Added 2026-11-19, for lining the red dot up with a mark: a 5 mm red square exactly
    over a 5 mm square engraved at a known place. The square is centred on ``--at``, in
    field millimetres, with the red trim applied as for any trace."""
    doc = document(tmp_path)
    doc["field"]["red_offset_mm"] = [-2.0, 2.0]  # the B4's own red offset
    doc["field"]["swap_xy"] = False
    doc["field"]["flip_x"] = False
    doc["field"]["flip_y"] = False
    config = load(doc)
    bench.tap(1.0)

    assert run(["square", "--mm", "5", argv_at, "--seconds", "4"], config, bench) == 0

    corners = square_corners(config, 5.0, at)
    assert_traced_without_going_back_to_the_centre(bench.sim, config, corners)
    for packet in trace_lists(bench.sim, config):
        assert set(jumps_of(packet)) == set(corners)
    if at == (0.0, 0.0):
        assert "around the centre of the field" in bench.text
    else:
        assert f"with its centre at ({at[0]:g}, {at[1]:g}) mm in the field" in bench.text
    assert_nothing_could_emit(bench.sim)


def test_square_at_the_top_left_cell_is_where_the_grid_cell_is(
    config: StationConfig, bench: Bench
) -> None:
    # The cell at x -34..-29, y 13.5..18.5 mm: its centre is (-31.5, 16). With no red trim
    # (the example configuration) the red square's corners are the cell's own.
    bench.tap(1.0)
    assert run(["square", "--mm", "5", "--at=-31.5,16", "--seconds", "2"], config, bench) == 0

    cell = [(-34.0, 13.5), (-29.0, 13.5), (-29.0, 18.5), (-34.0, 18.5)]
    expected = [dialect.to_galvo(point, config.field) for point in cell]
    assert jumps_of(trace_lists(bench.sim, config)[0])[: len(cell)] == expected
    # The byte log's first line names the command as it was given.
    (log,) = (config.state_dir / "doctor").glob("*.log")
    assert "laserctl doctor square at=-31.5,16 mm=5.0 seconds=2.0" in log.read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("argv", "red_offset"),
    [
        (["square", "--mm", "20", "--at=36,0"], [0.0, 0.0]),  # reaches x = 46
        (["square", "--mm", "5", "--at=0,-43"], [0.0, 0.0]),  # reaches y = -45.5
        (["square", "--mm", "5", "--at=200,200"], [0.0, 0.0]),
        # Inside the window as asked for, outside it once trimmed for the red pointer.
        (["square", "--mm", "10", "--at=-39,0"], [-2.0, 2.0]),
        (["square", "--mm", "10", "--at=0,39"], [-2.0, 2.0]),
    ],
)
def test_a_square_placed_outside_the_field_window_is_refused_before_anything_is_sent(
    tmp_path: Path, bench: Bench, argv: list[str], red_offset: list[float]
) -> None:
    doc = document(tmp_path)
    doc["field"]["red_offset_mm"] = red_offset

    assert run(argv, load(doc), bench) == 1

    # The doctor's own check, of the square where it was placed, with its own sentence.
    assert "A square of" in bench.text
    assert " mm at (" in bench.text
    assert "does not fit inside the field window" in bench.text
    assert bench.opened == 0
    assert bench.sim.records == ()


def test_a_square_placed_at_the_edge_of_the_window_after_the_red_trim_is_traced(
    tmp_path: Path, bench: Bench
) -> None:
    # x from -43 to -33 as asked; -45 to -35 once trimmed 2 mm left: the window's edge.
    doc = document(tmp_path)
    doc["field"]["red_offset_mm"] = [-2.0, 2.0]
    config = load(doc)
    bench.tap(1.0)

    assert run(["square", "--mm", "10", "--at=-38,0", "--seconds", "2"], config, bench) == 0

    assert bench.opened == 1
    # The trimmed corners: x -45 and -35, y -3 and 7.
    jumps = jumps_of(trace_lists(bench.sim, config)[0])
    assert jumps[0] == dialect.to_galvo((-45.0, -3.0), config.field)
    assert set(jumps) == {
        dialect.to_galvo(point, config.field)
        for point in ((-45.0, -3.0), (-35.0, -3.0), (-35.0, 7.0), (-45.0, 7.0))
    }


def test_a_square_that_leaves_the_field_window_is_refused_before_anything_is_sent(
    tmp_path: Path, bench: Bench
) -> None:
    doc = document(tmp_path)
    doc["field"]["window_mm"] = [-20.0, -20.0, 20.0, 20.0]
    doc["jig"]["face_width_mm"] = 30.0
    doc["jig"]["face_height_mm"] = 30.0
    doc["jig"]["engrave_window_mm"] = [2.0, 2.0, 28.0, 28.0]

    assert run(["square", "--mm", "50"], load(doc), bench) == 1

    assert "field window" in bench.text
    assert bench.opened == 0


def test_arrow_traces_a_shape_with_no_symmetry(config: StationConfig, bench: Bench) -> None:
    bench.tap(1.0)

    assert run(["arrow", "--seconds", "4"], config, bench) == 0

    # Since 2026-11-19 the F is traced as the square is: the lead-in once, then the loop
    # list, with no list of the trace jumping to the centre.
    lead_in, *loops = trace_lists(bench.sim, config)
    assert len(loops) >= 1
    assert len(set(loops)) == 1
    assert HOME not in jumps_of(lead_in)
    assert HOME not in jumps_of(loops[0])
    assert jumps_of(lead_in)[-1] == jumps_of(loops[0])[-1] == jumps_of(lead_in)[0]
    assert bench.sim.flags_of(DISTANCE_WORD) == ()
    positions = set(traced_positions(bench.sim))
    mirrored_first = {(0x10000 - a, b) for a, b in positions}
    mirrored_second = {(a, 0x10000 - b) for a, b in positions}
    assert positions != mirrored_first
    assert positions != mirrored_second
    assert "F" in bench.text
    assert_nothing_could_emit(bench.sim)


# --------------------------------------------------------------------------- inputs


def test_inputs_prints_each_sample_with_its_time_and_names_the_bits_that_change(
    config: StationConfig, bench: Bench
) -> None:
    bench.sim.script_input(PEDAL_BIT, [(1.0, PRESSED), (2.0, RELEASED)])
    bench.sim.script_input(4, [(2.5, 0)])

    assert run(["inputs", "--seconds", "3"], config, bench) == 0

    samples = [line for line in bench.lines if "0x" in line and " s " in line]
    assert 55 <= len(samples) <= 62  # 20 a second
    text = bench.text
    assert "bit 15" in text
    assert "bit 4" in text
    assert "pedal" in text
    assert "shortest" in text
    assert "median" in text
    assert "longest" in text
    assert "longest gap" in text
    assert_nothing_could_emit(bench.sim)


def test_inputs_works_before_the_pedal_is_learned(tmp_path: Path, bench: Bench) -> None:
    config = load(document(tmp_path, learned=False))
    bench.sim.script_input(PEDAL_BIT, [(0.5, PRESSED)])

    assert run(["inputs", "--seconds", "1"], config, bench) == 0
    assert "bit 15" in bench.text


def test_inputs_watch_attach_waits_for_the_controller_to_appear(
    config: StationConfig, bench: Bench
) -> None:
    clock_sleep = bench.clock.sleep

    def sleep(seconds: float) -> None:
        clock_sleep(seconds)
        folder = bench.usb_root / "1-1"
        if bench.clock.now() >= 3.0 and not folder.exists():
            fake_device(bench.usb_root, "1-1", "9588", "9899")

    bench.env.sleep = sleep

    assert run(["inputs", "--seconds", "1", "--watch-attach"], config, bench) == 0

    text = bench.text
    assert "appeared" in text
    first_open = bench.sim.records[0].time
    assert first_open >= 3.0
    assert "0xFFFA" in text


def test_inputs_watch_attach_gives_up_in_plain_words(config: StationConfig, bench: Bench) -> None:
    assert (
        run(["inputs", "--seconds", "1", "--watch-attach", "--wait-seconds", "2"], config, bench)
        == 1
    )
    assert "did not appear" in bench.text
    assert bench.opened == 0


# ---------------------------------------------------------------------- pedal-learn


def learn(bench: Bench, config: StationConfig, script: list[tuple[float, int]]) -> int:
    bench.sim.script_input(PEDAL_BIT, script)
    return run(["pedal-learn"], config, bench)


def test_pedal_learn_prints_the_four_lines_for_the_configuration(
    tmp_path: Path, bench: Bench
) -> None:
    config = load(document(tmp_path, learned=False))

    assert learn(bench, config, [(4.4, PRESSED), (7.6, RELEASED)]) == 0

    text = bench.text
    assert "pedal_bit = 15" in text
    assert "pedal_pressed_level = 0" in text
    assert "idle_input_word = 0xFFFA" in text
    assert "board_serial = [0, 7, 6, " in text
    assert_nothing_could_emit(bench.sim)


def test_pedal_learn_ignores_the_first_and_last_part_of_each_phase(
    tmp_path: Path, bench: Bench
) -> None:
    config = load(document(tmp_path, learned=False))
    # Pressed late and let go early, both inside the ignored 0.75 s at the phase edges.
    assert learn(bench, config, [(4.6, PRESSED), (7.4, RELEASED)]) == 0
    assert "pedal_bit = 15" in bench.text


def test_pedal_learn_refuses_a_press_that_is_not_steady(tmp_path: Path, bench: Bench) -> None:
    config = load(document(tmp_path, learned=False))

    code = learn(bench, config, [(4.4, PRESSED), (5.5, RELEASED), (5.6, PRESSED), (7.6, RELEASED)])

    assert code == 1
    assert "steady" in bench.text
    assert "pedal_bit =" not in bench.text


def test_pedal_learn_refuses_when_no_bit_moves(tmp_path: Path, bench: Bench) -> None:
    config = load(document(tmp_path, learned=False))
    assert learn(bench, config, []) == 1
    assert "No input bit" in bench.text


def test_pedal_learn_refuses_when_two_bits_move(tmp_path: Path, bench: Bench) -> None:
    config = load(document(tmp_path, learned=False))
    bench.sim.script_input(13, [(4.4, 0), (7.6, 1)])
    assert learn(bench, config, [(4.4, PRESSED), (7.6, RELEASED)]) == 1
    assert "bits 13 and 15" in bench.text


def test_pedal_learn_announces_each_phase_on_the_lamps_as_well(
    tmp_path: Path, bench: Bench
) -> None:
    config = load(document(tmp_path, learned=False))

    learn(bench, config, [(4.4, PRESSED), (7.6, RELEASED)])

    frames = bench.indicator.frames
    lit = [frame.ok is Blink.ON for frame in frames]
    assert lit[:3] == [False, True, False]
    assert all(frame.beep for frame in frames[:3])
    assert bench.indicator.closed
    phases = [line for line in bench.lines if "Phase" in line]
    assert len(phases) == 3
    assert "OFF" in phases[0]
    assert "HOLD" in phases[1]
    assert "LET GO" in phases[2]


# ---------------------------------------------------------------------- remark-test


def test_remark_test_says_no_when_nothing_replays(config: StationConfig, bench: Bench) -> None:
    bench.tap(1.0)
    bench.sim.script_input(PEDAL_BIT, [(5.0, PRESSED), (6.0, RELEASED)])

    assert run(["remark-test", "--seconds", "10"], config, bench) == 0

    assert bench.lines[-1] == "The controller replayed the list by itself: NO"
    assert "bit 15" in bench.text
    # The trace ran once, then nothing was sent but status and input reads.
    trace_run = singles(bench.sim, op.ExecuteList)
    assert len(trace_run) == 3  # open, the trace, close
    watching = [r for r in bench.sim.records if 2.0 < r.time < 11.0]
    assert {r.opcode for r in watching} == {op.ReadPort}
    assert_nothing_could_emit(bench.sim)


def test_remark_test_says_yes_when_the_controller_replays_by_itself(
    config: StationConfig, tmp_path: Path
) -> None:
    bench = Bench(tmp_path, SimOptions(idle_inputs=IDLE_WORD, remark_bit=14))
    bench.tap(1.0)
    bench.sim.script_input(14, [(5.0, 0), (6.0, 1)])

    assert run(["remark-test", "--seconds", "10"], config, bench) == 1

    assert bench.lines[-1] == "The controller replayed the list by itself: YES"
    assert "bit 14" in bench.text
    assert_nothing_could_emit(bench.sim)


def test_remark_test_leaves_the_list_and_the_light_in_the_controller_while_it_watches(
    config: StationConfig, bench: Bench
) -> None:
    bench.tap(1.0)
    # About 200 reads open the link, wait for the tap and run the trace; then 20 a second.
    bench.sim.faults = SimFaults(vanish_at_read=800)

    assert run(["remark-test", "--seconds", "60"], config, bench) == 1

    text = bench.text
    assert "lost" in text
    assert "nothing was sent but status reads" in text
    assert bench.lines[-1].startswith("The controller replayed the list by itself: NOT KNOWN")
    last_written = [r for r in bench.sim.records if r.opcode != op.ReadPort][-1]
    assert last_written.opcode == op.ExecuteList
    assert bench.sim.port_word == light_word(config)
    assert bench.sim.emissions == ()


# ------------------------------------------------------------------- timing, stop-test


@pytest.mark.parametrize(("tick", "unit_us"), [(1.28, 10.0), (1.0, 10.0), (1.28, 1.0)])
def test_timing_measures_the_speed_unit_and_the_jump_delay_unit(
    config: StationConfig, tmp_path: Path, tick: float, unit_us: float
) -> None:
    bench = Bench(
        tmp_path, SimOptions(idle_inputs=IDLE_WORD, speed_tick_ms=tick, jump_delay_unit_us=unit_us)
    )
    bench.tap(1.0)

    assert run(["timing"], config, bench) == 0

    text = bench.text
    assert f"Speed unit: {tick:.2f}" in text
    assert f"Jump-delay unit: {unit_us:.1f}" in text
    assert "controller's own clock" in text
    assert_nothing_could_emit(bench.sim)


def test_stop_test_reports_when_the_stop_was_sent_and_when_the_controller_stopped(
    config: StationConfig, bench: Bench
) -> None:
    bench.tap(1.0)

    assert run(["stop-test"], config, bench) == 0

    text = bench.text
    assert "stop was sent at" in text
    assert "stopped being busy at" in text
    assert "0x0220" in text
    stops = [r.time for r in bench.sim.records if r.opcode == op.StopExecute]
    assert len(stops) >= 3  # open, the stop, close
    assert_nothing_could_emit(bench.sim)


# ------------------------------------------------------------------------------- cor


def test_cor_prints_layout_scale_hash_and_the_corner_and_centre_entries(
    config: StationConfig, bench: Bench
) -> None:
    assert run(["cor"], config, bench) == 0

    text = bench.text
    assert "int" in text
    assert "524.288" in text
    assert hashlib.sha256(cor_bytes()).hexdigest() in text
    assert "matches" in text
    for row, column in ((0, 0), (0, 64), (64, 0), (64, 64), (32, 32)):
        assert f"row {row}, column {column}" in text
    centre = 32 * 65 + 32
    assert f"dx {centre % 13 - 6}, dy {-(centre % 7)}" in text
    assert bench.opened == 0


def test_cor_reads_a_file_named_on_the_command_line_before_the_pedal_is_learned(
    tmp_path: Path, bench: Bench
) -> None:
    config = load(document(tmp_path, learned=False))
    other = tmp_path / "other.cor"
    other.write_bytes(cor_bytes())

    assert run(["cor", str(other)], config, bench) == 0
    assert "524.288" in bench.text


def test_cor_refuses_a_file_it_cannot_read_in_plain_words(tmp_path: Path, bench: Bench) -> None:
    config = load(document(tmp_path))
    bad = tmp_path / "bad.cor"
    bad.write_bytes(b"not a correction file")

    assert run(["cor", str(bad)], config, bench) == 1
    assert "label" in bench.text


# -------------------------------------------------------------------- nothing can emit


EVERY_RUN = [
    (["connect"], 0),
    (["inputs", "--seconds", "1"], 0),
    (["pedal-learn", "--phase-seconds", "2"], 1),  # only a tap: no bit held, nothing learned
    (["redlight", "on", "--seconds", "1"], 0),
    (["redlight", "on", "--seconds", "300"], 0),
    (["redlight", "off"], 0),
    (["square", "--mm", "5", "--seconds", "1"], 0),
    (["square", "--mm", "90", "--seconds", "3"], 0),
    (["square", "--mm", "5", "--at=-31.5,16", "--seconds", "3"], 0),
    (["square", "--mm", "5", "--at", "40,-40", "--seconds", "2"], 0),
    (["arrow", "--seconds", "1"], 0),
    (["timing"], 0),
    (["stop-test"], 0),
    (["remark-test", "--seconds", "10"], 1),  # the simulated replay input fires at 4 s: YES
]


@pytest.mark.parametrize("dialect", ["ezcad", "galvoplotter"])
@pytest.mark.parametrize(
    ("argv", "code"), EVERY_RUN, ids=lambda a: " ".join(a) if isinstance(a, list) else f"exit{a}"
)
def test_no_doctor_command_can_make_the_simulator_emit(
    argv: list[str], code: int, dialect: str, tmp_path: Path
) -> None:
    config = load(document(tmp_path, dialect=dialect))
    bench = Bench(tmp_path, SimOptions(idle_inputs=IDLE_WORD, remark_bit=14))
    bench.tap(1.0)
    bench.sim.script_input(14, [(4.0, 0), (4.5, 1)])

    assert run(argv, config, bench) == code, bench.text

    assert bench.opened == 1
    assert_nothing_could_emit(bench.sim)


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    command=st.sampled_from(["square", "arrow", "redlight", "remark-test", "inputs"]),
    mm=st.floats(min_value=5, max_value=60),
    # Mostly inside the window, so that most squares are traced (2026-11-19, review: a
    # sixth of the examples were misplaced and opened nothing); some anywhere.
    at=st.one_of(
        st.tuples(st.floats(min_value=-12, max_value=12), st.floats(min_value=-12, max_value=12)),
        st.tuples(st.floats(min_value=-12, max_value=12), st.floats(min_value=-12, max_value=12)),
        st.tuples(st.floats(min_value=-50, max_value=50), st.floats(min_value=-50, max_value=50)),
    ),
    seconds=st.floats(min_value=1, max_value=12),
    tap_at=st.floats(min_value=0.0, max_value=3.0),
    dialect=st.sampled_from(["ezcad", "galvoplotter"]),
)
def test_no_arguments_make_any_doctor_command_emit(
    tmp_path_factory: pytest.TempPathFactory,
    command: str,
    mm: float,
    at: tuple[float, float],
    seconds: float,
    tap_at: float,
    dialect: str,
) -> None:
    tmp_path = tmp_path_factory.mktemp("doctor")
    config = load(document(tmp_path, dialect=dialect))
    bench = Bench(tmp_path, SimOptions(idle_inputs=IDLE_WORD, remark_bit=14))
    bench.tap(tap_at)
    bench.sim.script_input(14, [(tap_at + 2, 0), (tap_at + 3, 1)])
    argv = {
        # Placed anywhere, inside the window or out of it (then nothing is opened).
        "square": [
            "square",
            "--mm",
            repr(mm),
            f"--at={at[0]!r},{at[1]!r}",
            "--seconds",
            repr(seconds),
        ],
        "arrow": ["arrow", "--seconds", repr(seconds)],
        "redlight": ["redlight", "on", "--seconds", repr(seconds)],
        "remark-test": ["remark-test", "--seconds", repr(max(10.0, seconds))],
        "inputs": ["inputs", "--seconds", repr(seconds)],
    }[command]

    code = run(argv, config, bench)

    if bench.opened == 0:
        # Only a square placed outside the field window: refused before anything is opened,
        # so the board was sent nothing at all (and is as power-on left it).
        assert command == "square"
        assert code == 1
        assert bench.sim.records == ()
        return
    assert_nothing_could_emit(bench.sim)
    if command != "remark-test":  # there the board runs a list again by itself, on purpose
        assert bench.sim.flags_of(DISTANCE_WORD) == ()


@pytest.mark.parametrize("dialect", ["ezcad", "galvoplotter"])
def test_every_list_the_doctor_builds_is_jump_only_and_passes_the_preview_verifier(
    tmp_path: Path, dialect: str
) -> None:
    config = load(document(tmp_path, dialect=dialect))
    jobs = doctor.doctor_lists(config.controller, config.field)
    # The square (also the remark-test's trace), the F, the two timing lists and the stop
    # list. The timing list that only moved the dot to its start is gone: the timing lists
    # and the stop list start and end at the centre of the field (lmc.verify), so each
    # makes its own way out and back. Since 2026-11-19 the two traces are two lists each,
    # the lead-in from the centre and the loop list that begins and ends on the outline.
    assert len(jobs) == 5
    assert [len(job.chunks) for job in jobs] == [2, 2, 1, 1, 1]
    centre = (0x8000, 0x8000)
    for job in jobs:
        assert job.kind == "preview"
        report = verify_preview(job, config.field, config.controller)
        assert report.list_starts[0] == centre
        if len(job.chunks) == 1:
            assert report.list_ends == (centre,)
        else:
            assert report.list_starts[1] == report.list_ends[0] == report.list_ends[1] != centre
        for chunk in job.chunks:
            for packet in chunk.packets:
                assert len(packet) == LIST_BYTES
                for opcode, params in iter_packet(packet):
                    assert opcode in op.LIST_PREVIEW
                    assert not op.classify(opcode, params).emission_capable


def test_the_byte_log_format_is_one_transfer_a_line(tmp_path: Path) -> None:
    clock = SimClock()
    log = doctor.ByteLog.create(tmp_path, "unit", now=WHEN, clock=clock.now, title="test")
    command = struct.pack("<6H", op.ReadPort, 0, 0, 0, 0, 0)
    log.transfer("OUT", command)
    clock.sleep(0.5)
    log.transfer("IN", b"\x00" * 8)
    log.close()

    lines = log.path.read_text(encoding="ascii").splitlines()
    assert lines[0].startswith("#")
    assert lines[1] == f"0.000000 OUT {command.hex()}"
    assert lines[2] == f"0.500000 IN {'00' * 8}"
    assert decode_command(bytes.fromhex(lines[1].split()[2]))[0] == op.ReadPort
    assert len(command) == COMMAND_BYTES


def test_the_byte_log_bounds_memory_while_keeping_every_line_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = SimClock()
    monkeypatch.setattr(doctor.ByteLog, "MAX_RECORDS", 20)
    log = doctor.ByteLog.create(tmp_path, "cap", now=WHEN, clock=clock.now, title="cap")
    for n in range(35):
        log.transfer("OUT", bytes([n]))
        if n == 29:
            mark = log.mark()
    log.close()
    assert len(log.records) <= 20
    assert log.dropped_since(mark) == 0
    assert [data[0] for _dir, data in log.records_since(mark)] == [30, 31, 32, 33, 34]
    assert len(log.path.read_text(encoding="ascii").splitlines()) == 36


# ------------------------------------------------- the streamed trace (2026-11-20)
#
# ``square --stream`` and ``run-dry``: the first runs of the streamed preview on the
# machine, red only, after a tap, through the same ``pump()`` as the station's. What the
# board does when a fed list runs dry is in no recording, so ``run-dry`` is run here under
# each of the simulator's three guesses.

UNDERRUNS = ("wait", "end", "replay")


def stream_bench(tmp_path: Path, underrun: str = "wait") -> Bench:
    return Bench(tmp_path, SimOptions(idle_inputs=IDLE_WORD, underrun=underrun))


def test_the_parser_reads_the_stream_flag_and_run_dry() -> None:
    assert parse(["square"]).stream is False
    assert parse(["square", "--stream", "--mm", "30"]).stream is True
    args = parse(["run-dry"])
    assert (args.mm, args.at, args.feed_seconds) == (20.0, (0.0, 0.0), 10.0)
    assert args.dot is None
    args = parse(["run-dry", "--mm", "35", "--at=-3,4", "--feed-seconds", "300", "--dot", "m"])
    assert (args.mm, args.at, args.feed_seconds) == (35.0, (-3.0, 4.0), 300.0)
    assert args.dot == "m"


@pytest.mark.parametrize(
    "argv",
    [
        ["run-dry", "--feed-seconds", "301"],
        ["run-dry", "--feed-seconds", "0"],
        ["run-dry", "--mm", "4"],
        ["run-dry", "--seconds", "5"],
        ["run-dry", "--dot", "x"],
        ["run-dry", "--dot", "K"],
        ["square", "--dot", "s"],
        ["arrow", "--stream"],
    ],
)
def test_the_parser_refuses_stream_arguments_out_of_range(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        parse(argv)
    assert info.value.code == 2
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("underrun", UNDERRUNS)
def test_square_stream_traces_one_fed_list_with_no_pause(
    config: StationConfig, tmp_path: Path, underrun: str
) -> None:
    bench = stream_bench(tmp_path, underrun)
    bench.tap(1.0)

    assert run(["square", "--stream", "--seconds", "6"], config, bench) == 0, bench.text

    harmless = dialect.harmless_packet(config.controller, config.field)
    packets = [record.data for record in bench.sim.records if record.kind == "list"]
    # The harmless list at connect, in the stop that ends the trace, and when the link closes.
    assert packets[0] == harmless
    assert packets[-2:] == [harmless, harmless]
    lead_in, *fed = packets[1:-2]
    assert harmless not in fed
    # One lead-in, then the same continuation every time; nothing else, and no harmless
    # list in between: the beam never went home while it traced.
    assert len(fed) >= 4
    assert len(set(fed)) == 1
    assert len(lead_in) == len(fed[0]) == LIST_BYTES
    for packet in (lead_in, fed[0]):
        assert all(opcode != op.listEndOfList for opcode, _ in iter_packet(packet))
        assert HOME not in jumps_of(packet)[1:]
    # ExecuteList four times in all: the harmless list at connect, the stream's ONE, the
    # stop's harmless list and the closing exit sequence's.
    assert len(singles(bench.sim, op.ExecuteList)) == 4
    assert bench.sim.underruns == ()
    assert bench.sim.flags_of(DISTANCE_WORD) == ()
    assert "as ONE list that is fed while it runs" in bench.text
    assert f"{len(fed) + 1} packets were fed in 6 s." in bench.text
    assert "never seen to stop" in bench.text
    assert bench.asked == []
    assert_nothing_could_emit(bench.sim)


def test_square_stream_of_a_square_that_cannot_be_streamed_opens_nothing(
    config: StationConfig, bench: Bench
) -> None:
    # 5 mm at the example configuration's 3000 mm/s: a packet of it lasts 0.43 s.
    assert run(["square", "--stream", "--mm", "5"], config, bench) == 1
    assert "cannot be traced as a stream" in bench.text
    assert "0.7 to 20 s" in bench.text
    assert bench.opened == 0


def test_square_stream_is_the_ezcad_dialects_only(tmp_path: Path, bench: Bench) -> None:
    config = load(document(tmp_path, dialect="galvoplotter"))
    assert run(["square", "--stream"], config, bench) == 1
    assert run(["run-dry"], config, bench) == 1
    assert bench.text.count("ezcad dialect's only") == 2
    assert bench.opened == 0


def test_a_stall_of_the_doctor_during_a_stream_stops_the_trace_and_is_said(
    config: StationConfig, tmp_path: Path
) -> None:
    bench = stream_bench(tmp_path)
    bench.tap(1.0)
    calls = {"n": 0}

    def sleep(seconds: float) -> None:
        calls["n"] += 1
        # One long pause in the middle of the trace: 0.4 s, over the link's stall limit.
        bench.clock.sleep(0.4 if calls["n"] == 400 else seconds)

    bench.env = replace(bench.env, sleep=sleep)

    assert run(["square", "--stream", "--seconds", "8"], config, bench) == 1

    assert "stalled while showing the red outline" in bench.text
    assert "The trace was stopped and the beam brought home." in bench.text
    bench.clock.sleep(0.2)
    assert not bench.sim.running
    assert bench.sim.position == HOME
    assert_nothing_could_emit(bench.sim)


DRY = "When the feed ran dry the list: "


@pytest.mark.parametrize(
    ("underrun", "answer", "last"),
    [
        ("end", "s", "ENDED (the dot stopped and stayed still)"),
        ("end", "n", "ENDED (what the dot did was not seen)"),
        # A list that ended cannot have kept tracing: that answer counts as not seen.
        ("end", "k", "ENDED (what the dot did was not seen)"),
        ("wait", "s", "STAYED BUSY (the dot stopped and stayed still)"),
        ("replay", "K", "STAYED BUSY (the dot kept tracing)"),
        ("wait", "", "STAYED BUSY (what the dot did was not seen)"),
        ("replay", "what?", "STAYED BUSY (what the dot did was not seen)"),
    ],
)
def test_run_dry_reports_what_the_controller_does_when_the_feed_runs_out(
    config: StationConfig, tmp_path: Path, underrun: str, answer: str, last: str
) -> None:
    bench = stream_bench(tmp_path, underrun)
    bench.answer = answer
    bench.tap(1.0)

    assert run(["run-dry", "--feed-seconds", "5"], config, bench) == 0, bench.text

    assert bench.lines[-1] == DRY + last, bench.text
    assert "RUN THIS ONLY AFTER A FRESH POWER CYCLE OF THE LASER, WITH NOTHING MARKED SINCE" in (
        bench.text
    )
    # The timed list ends by itself; on the simulator it takes what the station counts.
    assert "The timed list ran for" in bench.text
    assert "the controller runs 0.00 % " in bench.text
    assert "No more are sent from now." in bench.text
    assert "Status words read since the feed was stopped: " in bench.text
    if underrun == "end":
        assert "The controller stopped being busy" in bench.text
        assert "the station's count said it would run out" in bench.text
    else:
        assert "still showed busy 10 s after" in bench.text
    # The status cannot tell what the dot did, whether the list ended or not: it asks, once,
    # and only after the stop: while the question stands the board holds the harmless list
    # and nothing else, so nothing traces however long the answer takes.
    assert len(bench.asked) == 1
    assert "What did the red dot do once the feed ran out" in bench.asked[0]
    assert ("k (it kept tracing the square)" in bench.asked[0]) is (underrun != "end")
    assert "m (it left the square, or drew anything else)" in bench.asked[0]
    assert bench.asked_while == [LIST_COMMANDS]
    stop_line = bench.lines.index(
        "The stop was taken: the controller is not busy and the beam is home."
    )
    assert stop_line < len(bench.lines) - 2
    if answer.strip() == "":
        assert "Nobody answered, so what the dot did counts as not seen." in bench.text
    # It ran dry, and the stop that followed left the board as every stop does.
    assert len(bench.sim.underruns) >= 1
    bench.clock.sleep(0.2)  # the exit sequence's harmless list, to its end
    assert not bench.sim.running
    assert bench.sim.position == HOME
    assert len(bench.sim.memory) == LIST_COMMANDS  # the harmless list alone
    # Nothing was asked of the board about its position.
    assert singles(bench.sim, op.GetPositionXY) == []
    assert "MUST NOT" not in bench.text
    assert_nothing_could_emit(bench.sim)


@pytest.mark.parametrize(("underrun", "state"), [("wait", "STAYED BUSY"), ("end", "ENDED")])
@pytest.mark.parametrize("how", ["typed", "--dot"])
def test_run_dry_says_loudly_that_a_dot_that_left_the_square_forbids_stream_mode(
    config: StationConfig, tmp_path: Path, underrun: str, state: str, how: str
) -> None:
    # The one sight that would break "red pointer and mirrors only": the board ran past
    # what it was fed, into whatever its memory held before. The simulator never does it;
    # this is what the doctor says when the person at the machine reports it.
    bench = stream_bench(tmp_path, underrun)
    bench.answer = " M "
    bench.tap(1.0)
    argv = ["run-dry", "--feed-seconds", "3", *(["--dot", "m"] if how == "--dot" else [])]

    assert run(argv, config, bench) == 1, bench.text

    assert bench.lines[-1] == (
        f"{DRY}{state} (THE DOT LEFT THE SQUARE). STREAM MODE MUST NOT BE USED ON THIS MACHINE."
    )
    assert "THE CONTROLLER RAN PAST WHAT IT WAS FED, INTO OLDER MEMORY." in bench.text
    assert 'DO NOT SET controller.preview_mode = "stream" ON THIS MACHINE.' in bench.text
    assert len(bench.asked) == (0 if how == "--dot" else 1)
    bench.clock.sleep(0.2)  # the exit sequence's harmless list, to its end
    assert not bench.sim.running
    assert bench.sim.position == HOME
    assert_nothing_could_emit(bench.sim)


@pytest.mark.parametrize("underrun", UNDERRUNS)
@pytest.mark.parametrize(
    ("letter", "told"),
    [
        ("s", "the dot stopped and stayed still"),
        ("k", "the dot kept tracing"),
        ("n", "what the dot did was not seen"),
    ],
)
def test_run_dry_takes_the_answer_as_an_option_and_then_asks_nobody(
    config: StationConfig, tmp_path: Path, underrun: str, letter: str, told: str
) -> None:
    bench = stream_bench(tmp_path, underrun)
    bench.answer = RuntimeError("nobody is there to ask")
    bench.tap(1.0)

    assert run(["run-dry", "--feed-seconds", "3", "--dot", letter], config, bench) == 0, bench.text

    assert bench.asked == []
    assert f"What the dot did was given on the command line: --dot {letter}." in bench.text
    if underrun == "end" and letter == "k":
        told = "the dot kept tracing"  # as given: the option is not second-guessed
    state = "ENDED" if underrun == "end" else "STAYED BUSY"
    assert bench.lines[-1] == f"{DRY}{state} ({told})"


@pytest.mark.parametrize("underrun", UNDERRUNS)
@pytest.mark.parametrize("failure", [EOFError(), OSError("no terminal")])
def test_run_dry_with_nobody_to_answer_still_stops_and_gives_its_verdict(
    config: StationConfig, tmp_path: Path, underrun: str, failure: BaseException
) -> None:
    # Before the review of 2026-11-20 the question was plain input(): with stdin closed
    # (a script, ssh without a terminal) EOFError ended the command before its verdict.
    bench = stream_bench(tmp_path, underrun)
    bench.answer = failure
    bench.tap(1.0)

    assert run(["run-dry", "--feed-seconds", "3"], config, bench) == 0, bench.text

    state = "ENDED" if underrun == "end" else "STAYED BUSY"
    assert bench.lines[-1] == f"{DRY}{state} (what the dot did was not seen)"
    assert "Nobody answered, so what the dot did counts as not seen." in bench.text
    assert bench.asked_while == [LIST_COMMANDS]
    assert len(bench.sim.memory) == LIST_COMMANDS
    assert_nothing_could_emit(bench.sim)


def test_the_doctors_question_gives_up_without_a_terminal_at_the_end_of_input_and_in_time() -> None:
    assert doctor.DoctorEnv().ask is doctor.ask_at_terminal
    assert doctor.ASK_TIMEOUT_S == 120.0

    def never(_question: str) -> str:
        raise AssertionError("asked without a terminal")

    # No terminal: nothing is read at all.
    assert doctor.ask_at_terminal("?", read=never, is_terminal=lambda: False) == ""

    def ended(_question: str) -> str:
        raise EOFError

    assert doctor.ask_at_terminal("?", read=ended, is_terminal=lambda: True) == ""
    # Somebody answers.
    asked: list[str] = []
    assert (
        doctor.ask_at_terminal(
            "What?", read=lambda q: asked.append(q) or " k ", is_terminal=lambda: True
        )
        == " k "
    )
    assert asked == ["What?"]
    # Nobody types: it gives up after the time-out and does not wait for the reader.
    release = threading.Event()

    def silent(_question: str) -> str:
        release.wait(30.0)
        return "s"

    began = time.monotonic()
    try:
        answer = doctor.ask_at_terminal("?", timeout_s=0.05, read=silent, is_terminal=lambda: True)
    finally:
        release.set()
    assert answer == ""
    assert time.monotonic() - began < 5.0


def test_the_doctors_question_reads_no_terminal_from_a_closed_or_missing_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Closed:
        def isatty(self) -> bool:
            raise ValueError("I/O operation on closed file")

    def never(_question: str) -> str:
        raise AssertionError("asked without a terminal")

    for stdin in (None, Closed()):
        monkeypatch.setattr(sys, "stdin", stdin)
        assert doctor.ask_at_terminal("?", read=never) == ""


def test_run_dry_says_how_far_the_controllers_clock_is_from_the_stations_count(
    config: StationConfig, tmp_path: Path
) -> None:
    # A board whose tick is 1.2824 ms where the configuration says 1.28, as A12's cadence
    # suggests of the B4: 0.19 % slower than the station counts.
    bench = Bench(tmp_path, SimOptions(idle_inputs=IDLE_WORD, underrun="end", speed_tick_ms=1.2824))
    bench.answer = "s"
    bench.tap(1.0)

    assert run(["run-dry", "--feed-seconds", "3"], config, bench) == 0, bench.text

    assert "the controller runs 0.19 % slower than the station counts." in bench.text
    assert "the controller ends up holding one more." in bench.text
    assert (
        bench.lines[-1]
        == "When the feed ran dry the list: ENDED (the dot stopped and stayed still)"
    )


def test_run_dry_refuses_a_square_outside_the_window_or_too_small_to_stream(
    config: StationConfig, bench: Bench
) -> None:
    assert run(["run-dry", "--mm", "20", "--at=40,0"], config, bench) == 1
    assert "does not fit inside the field window" in bench.text
    assert run(["run-dry", "--mm", "5"], config, bench) == 1
    assert "cannot be traced as a stream" in bench.text
    assert bench.opened == 0
