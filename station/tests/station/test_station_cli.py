"""laserstation.cli: ``laserctl``, the command-line tool.

The contract is station.md ("laserctl") with station-addendum.md sections 1, 6 and 9.
laserctl talks to a running station only through the journal (jobs and commands),
``run_dir/answers`` and ``run_dir/status.json``. Here a "running station" is the station's lock
held by the test, and, where a command needs an answer, a thread that answers it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import sqlite3
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from laserstation import cli
from laserstation.commands import CommandAnswer, decode_command, write_answer
from laserstation.config import JOURNAL_MARKER_NAME, StationConfig, load_station_config
from laserstation.jobs.store import BUSY, JobStore
from laserstation.jobs.testgrid import (
    GridAxis,
    GridSpec,
    grid_spec_from_json,
    grid_spec_to_json,
    make_test_grid,
)
from laserstation.model import Job, JobState, PassSpec
from laserstation.tools import doctor

STATION_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = STATION_ROOT / "config" / "station.example.toml"
NOW = datetime(2026, 11, 16, 9, 30, 0, tzinfo=UTC)

HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n'
ROOT = (
    'xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90" '
    'data-engraving-profile="1"'
)
SMALL = f'{HEADER}<svg {ROOT}><path d="M30 25 L40 25 L40 30 L30 30 Z"/></svg>\n'
"""A 10 x 5 mm rectangle inside the engrave window, in the engraving profile."""

RICH = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90">'
    '<g transform="translate(30 25)"><rect width="10" height="5" fill="#000000"/></g>'
    '<line x1="0" y1="0" x2="90" y2="90" stroke="#2f7de1" stroke-width="0.2"/>'
    "</svg>"
)
"""Artwork as a drawing program writes it: a group with a transform, and a guide line."""


# ------------------------------------------------------------------------------ set-up


class Station:
    """A temporary station: its configuration file, folders and journal."""

    def __init__(self, tmp_path: Path, *, mode: str = "simulated", journal: bool = True) -> None:
        self.state_dir = tmp_path / "state"
        self.spool_dir = tmp_path / "spool"
        self.run_dir = tmp_path / "run"
        for folder in (self.state_dir, self.spool_dir, self.run_dir):
            folder.mkdir()
        text = EXAMPLE.read_text(encoding="utf-8")
        for key, folder in (
            ("state_dir", self.state_dir),
            ("spool_dir", self.spool_dir),
            ("run_dir", self.run_dir),
        ):
            default = tomllib.loads(text)[key]
            text = text.replace(f'{key} = "{default}"', f'{key} = "{folder.as_posix()}"')
        text = text.replace('mode = "simulated"', f'mode = "{mode}"')
        self.config_path = tmp_path / "station.toml"
        self.config_path.write_text(text, encoding="utf-8")
        self.config: StationConfig = load_station_config(self.config_path)
        if journal:
            JobStore(self.config.journal_path).close()
            self.config.journal_marker_path.write_text("made by the test\n", encoding="ascii")
        self.lines: list[str] = []
        self.errors: list[str] = []
        self.safeoff_calls: list[list[str]] = []
        self.env = cli.CliEnv(
            environ={},
            out=self.lines.append,
            err=self.errors.append,
            wall=lambda: NOW,
            answer_timeout_s=3.0,
            run_safeoff=self._safeoff,
        )

    def _safeoff(self, argv: list[str]) -> int:
        self.safeoff_calls.append(argv)
        return 0

    def run(self, *argv: str) -> int:
        self.lines.clear()
        self.errors.clear()
        return cli.main(["--config", str(self.config_path), *argv], env=self.env)

    @property
    def text(self) -> str:
        return "\n".join([*self.lines, *self.errors])

    def store(self) -> JobStore:
        return JobStore(self.config.journal_path)

    def jobs(self) -> list[Job]:
        store = self.store()
        try:
            return store.list_jobs()
        finally:
            store.close()

    def write_status(self, written_at: datetime = NOW, **fields: object) -> None:
        document = {
            "mode": "laser_off",
            "message": "Load a gold blank, then switch the laser on.",
            "problem": None,
            "written_at": written_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "queue_length": 1,
            "laser_connected": False,
        }
        document.update(fields)
        self.config.status_path.write_text(json.dumps(document), encoding="ascii")


@pytest.fixture
def station(tmp_path: Path) -> Station:
    return Station(tmp_path)


@pytest.fixture
def svg_file(tmp_path: Path) -> Path:
    path = tmp_path / "small.svg"
    path.write_text(SMALL, encoding="ascii")
    return path


class Answerer:
    """The station's side of local commands: takes them from the journal and answers."""

    def __init__(
        self, station: Station, answer: Callable[[str, dict], tuple[bool, str]] | None = None
    ) -> None:
        self.station = station
        self.answer = answer or (lambda name, args: (True, f"Done: {name}."))
        self.seen: list[tuple[str, dict]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        store = self.station.store()
        try:
            while not self._stop.is_set():
                for command_id, name, args in store.take_commands():
                    decode_command(name, args)
                    self.seen.append((name, args))
                    ok, message = self.answer(name, args)
                    path = None
                    if name == "sim_render":
                        picture = self.station.run_dir / args["file_name"]
                        Image.new("RGB", (4, 4), (255, 255, 255)).save(picture)
                        path = str(picture)
                    write_answer(
                        self.station.run_dir,
                        CommandAnswer(command_id, name, ok, message, path),
                    )
                time.sleep(0.02)
        finally:
            store.close()

    def __enter__(self) -> Answerer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


@pytest.fixture
def running(station: Station) -> Iterator[Station]:
    """The station service is running: it holds its lock."""
    with doctor.hold_station_lock(station.run_dir):
        yield station


# ------------------------------------------------------------------------ the parser

TESTGRID_ARGS = [
    "testgrid", "--material", "gold", "--grid-id", "G1", "--rows", "power_pct=20",
    "--columns", "speed_mm_s=500",
]  # fmt: skip
"""A testgrid command line the parser reads, for the cases that add one bad option."""


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["status"], {"command": "status", "json": False}),
        (["status", "--json"], {"json": True}),
        (["jobs"], {"command": "jobs", "limit": 30}),
        (["jobs", "--limit", "5"], {"limit": 5}),
        (["job", "j_1"], {"command": "job", "job_id": "j_1", "attempt": None}),
        (["job", "j_1", "--attempt", "2"], {"attempt": 2}),
        (["audit"], {"command": "audit", "n": 20}),
        (["audit", "-n", "5"], {"n": 5}),
        (["cancel", "j_1"], {"command": "cancel", "job_id": "j_1", "all_waiting": False}),
        (["cancel", "j_1", "--attempt", "3"], {"attempt": 3}),
        (["cancel", "--all-waiting"], {"job_id": None, "all_waiting": True}),
        (["arm"], {"command": "arm"}),
        (["normalize", "a.svg", "b.svg"], {"command": "normalize", "input": "a.svg"}),
        (
            ["enqueue", "--svg", "a.svg", "--material", "gold", "--label", "T1"],
            {"command": "enqueue", "svg": "a.svg", "normalize": False},
        ),
        (
            ["enqueue", "--svg", "a.svg", "--material", "gold", "--label", "T", "--normalize"],
            {"normalize": True},
        ),
        (
            [
                "testgrid",
                "--material",
                "gold",
                "--grid-id",
                "G1-GOLD-A",
                "--rows",
                "power_pct=20,40",
                "--columns",
                "speed_mm_s=500,800",
            ],
            {
                "command": "testgrid",
                "grid_id": "G1-GOLD-A",
                "power_pct": None,
                "cell_mm": None,
                "gap_mm": None,
                "origin_mm": None,
            },
        ),
        ([*TESTGRID_ARGS, "--origin-mm", "20,30.5"], {"origin_mm": (20.0, 30.5)}),
        (
            [
                "testgrid",
                "--material",
                "gold",
                "--grid-id",
                "G1",
                "--rows",
                "power_pct=20,40",
                "--columns",
                "frequency_khz=30,60",
                "--cell-mm",
                "2.5",
                "--gap-mm",
                "0.5",
            ],
            {"cell_mm": 2.5, "gap_mm": 0.5},
        ),
        (
            [
                "testgrid",
                "--material",
                "gold",
                "--grid-id",
                "G2",
                "--rows",
                "line_spacing_mm=0.02,0.03",
                "--columns",
                "frequency_khz=30,40",
                "--power-pct",
                "40",
                "--speed-mm-s",
                "1200",
                "--frequency-khz",
                "45",
                "--line-spacing-mm",
                "0.05",
            ],
            {
                "power_pct": 40.0,
                "speed_mm_s": 1200.0,
                "frequency_khz": 45.0,
                "line_spacing_mm": 0.05,
            },
        ),
        (["render", "j_1", "out.png"], {"command": "render", "job_id": "j_1", "out": "out.png"}),
        (["sim", "power", "on"], {"command": "sim", "sim_command": "power", "state": "on"}),
        (["sim", "power", "off"], {"state": "off"}),
        (["sim", "tap"], {"sim_command": "tap"}),
        (["sim", "hold"], {"sim_command": "hold", "seconds": None}),
        (["sim", "hold", "--seconds", "3"], {"seconds": 3.0}),
        (["sim", "render", "x.png"], {"sim_command": "render", "out": "x.png"}),
        (["doctor", "square", "--mm", "50"], {"command": "doctor", "mm": 50.0}),
        (["doctor", "usb"], {"doctor_command": "usb"}),
        (["ezcad-import", "f"], {"command": "ezcad-import", "folder": "f"}),
        (["safe-off"], {"command": "safe-off"}),
        (["journal-reset"], {"command": "journal-reset", "yes_i_checked_the_blanks": False}),
        (["journal-reset", "--yes-i-checked-the-blanks"], {"yes_i_checked_the_blanks": True}),
        (["--config", "x.toml", "status"], {"config": "x.toml"}),
    ],
)
def test_the_parser_reads_every_command(argv: list[str], expected: dict) -> None:
    args = cli.build_parser().parse_args(argv)
    for key, value in expected.items():
        assert getattr(args, key) == value


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["fire"],
        ["status", "--yaml"],
        ["audit", "-n", "0"],
        ["jobs", "--limit", "x"],
        ["sim", "power"],
        ["sim", "power", "maybe"],
        ["sim", "hold", "--seconds", "31"],
        ["sim", "hold", "--seconds", "0"],
        ["render", "j_1"],
        ["enqueue", "--svg", "a.svg", "--material", "gold"],
        ["testgrid", "--material", "gold", "--grid-id", "G1", "--rows", "power_pct=20"],
        [*TESTGRID_ARGS, "--cell-mm", "0"],
        [*TESTGRID_ARGS, "--cell-mm", "-2.5"],
        [*TESTGRID_ARGS, "--cell-mm", "nan"],
        [*TESTGRID_ARGS, "--cell-mm", "two"],
        [*TESTGRID_ARGS, "--gap-mm", "0"],
        [*TESTGRID_ARGS, "--gap-mm", "inf"],
        [*TESTGRID_ARGS, "--origin-mm", "20"],
        [*TESTGRID_ARGS, "--origin-mm", "20,30,40"],
        # With "=": written after a space, argparse takes "-1,5" for an option and never
        # reaches the sign check.
        [*TESTGRID_ARGS, "--origin-mm=-1,5"],
        [*TESTGRID_ARGS, "--origin-mm", "nan,5"],
        [*TESTGRID_ARGS, "--origin-mm", "5,inf"],
        [*TESTGRID_ARGS, "--origin-mm", "x,5"],
        ["doctor"],
    ],
)
def test_the_parser_refuses_what_it_cannot_read(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as info:
        cli.build_parser().parse_args(argv)
    assert info.value.code == 2


def test_the_configuration_path_is_the_option_then_the_environment_then_the_default() -> None:
    assert cli.config_path("a.toml", {"LASERSTATION_CONFIG": "b.toml"}) == "a.toml"
    assert cli.config_path(None, {"LASERSTATION_CONFIG": "b.toml"}) == "b.toml"
    assert cli.config_path(None, {}) == "/etc/laser-station/station.toml"


def test_the_environment_names_the_configuration(station: Station) -> None:
    station.env.environ = {"LASERSTATION_CONFIG": str(station.config_path)}
    assert cli.main(["jobs"], env=station.env) == 0


def test_a_configuration_that_cannot_be_read_is_one_sentence_and_exit_one(
    tmp_path: Path, station: Station
) -> None:
    code = cli.main(["--config", str(tmp_path / "missing.toml"), "jobs"], env=station.env)
    assert code == 1
    assert station.errors == [f"The configuration file {tmp_path / 'missing.toml'} does not exist."]


# --------------------------------------------------------------------------- status


def test_status_says_what_the_station_wants_in_plain_words(running: Station) -> None:
    running.write_status(written_at=NOW - timedelta(seconds=2))

    assert running.run("status") == 0

    text = running.text
    assert "Load a gold blank, then switch the laser on." in text
    assert "laser off" in text.lower()
    assert "not running" not in text
    assert "out of date" not in text


def test_status_says_which_mode_the_configuration_is_in(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    simulated = Station(tmp_path / "a")
    hardware = Station(tmp_path / "b", mode="hardware")

    simulated.run("status")
    hardware.run("status")

    assert "simulated mode" in simulated.text
    assert "hardware mode, not yet commissioned" in hardware.text


def test_status_names_a_problem_with_its_sentence_and_cure(running: Station) -> None:
    running.write_status(mode="laser_off", problem="laser_link", problem_detail="USB went away.")

    assert running.run("status") == 0

    text = running.text
    assert "The station lost contact with the laser." in text
    assert "Check the USB cable" in text
    assert "USB went away." in text


def test_status_says_when_the_service_is_not_running(station: Station) -> None:
    station.write_status(written_at=NOW - timedelta(minutes=10))

    assert station.run("status") == 0

    assert "The station service is not running." in station.text
    assert "10 min" in station.text


def test_status_says_how_old_a_stale_status_is(running: Station) -> None:
    running.write_status(written_at=NOW - timedelta(seconds=95))

    assert running.run("status") == 0

    assert "95 s old" in running.text


def test_status_without_a_status_file_says_so(running: Station) -> None:
    assert running.run("status") == 1
    assert "has not written its status" in running.text


def test_status_of_a_stopped_service_that_removed_its_status_file(station: Station) -> None:
    assert station.run("status") == 0

    assert "The station service is not running." in station.text
    assert "no status file" in station.text
    assert "has not written" not in station.text


def test_status_reads_the_status_file_the_station_writes(running: Station) -> None:
    running.write_status(
        mode="marking",
        message="Engraving.",
        job={
            "job_id": "j_3kQ9",
            "attempt": 1,
            "state": "marking",
            "material": "gold",
            "kind": "order",
            "source": "backend",
        },
        progress=0.4,
        warming_up=False,
        seconds_left=12.5,
        last_outcome=None,
        problem_detail="",
        station_id="garage",
        version="0.1.0",
    )

    assert running.run("status") == 0

    text = running.text
    assert "j_3kQ9" in text
    assert "marking" in text
    assert "40 %" in text


def test_status_counts_the_waiting_jobs_from_the_journal(running: Station, svg_file: Path) -> None:
    running.write_status()
    running.run("enqueue", "--svg", str(svg_file), "--material", "gold", "--label", "T1")

    assert running.run("status") == 0

    assert "1 job is waiting" in running.text


def test_status_gives_the_configured_warm_up_not_a_fixed_one(running: Station) -> None:
    running.write_status(mode="armed", message="Warming up: wait 40 s, then tap.", warming_up=True)

    assert running.run("status") == 0

    warm_up = running.config.gate.warmup_s
    assert f"Warming up: engraving waits until {warm_up:g} s after the laser came on." in (
        running.lines
    )


def test_status_json_prints_the_status_file_as_it_is(running: Station) -> None:
    running.write_status()

    assert running.run("status", "--json") == 0

    assert running.lines == [running.config.status_path.read_text(encoding="ascii")]


def test_status_json_without_a_status_file_fails(running: Station) -> None:
    assert running.run("status", "--json") == 1


# --------------------------------------------------------------------- the journal


def test_no_command_makes_a_journal_that_is_not_there(tmp_path: Path) -> None:
    station = Station(tmp_path, journal=False)

    assert station.run("jobs") == 1

    assert "does not exist yet" in station.text
    assert not station.config.journal_path.exists()


def test_a_journal_that_disappeared_is_not_made_again(tmp_path: Path) -> None:
    station = Station(tmp_path, journal=False)
    station.config.journal_marker_path.write_text("x", encoding="ascii")

    assert station.run("jobs") == 1

    assert "The job database is missing. Do not engrave until someone has looked." in station.text
    assert not station.config.journal_path.exists()


def test_journal_reset_needs_the_flag(tmp_path: Path) -> None:
    station = Station(tmp_path, journal=False)
    station.config.journal_marker_path.write_text("x", encoding="ascii")

    assert station.run("journal-reset") == 1

    assert "--yes-i-checked-the-blanks" in station.text
    assert station.config.journal_marker_path.exists()


def test_journal_reset_removes_only_the_marker(tmp_path: Path) -> None:
    station = Station(tmp_path, journal=False)
    station.config.journal_marker_path.write_text("x", encoding="ascii")
    other = station.state_dir / "keep.txt"
    other.write_text("x", encoding="ascii")

    assert station.run("journal-reset", "--yes-i-checked-the-blanks") == 0

    assert not station.config.journal_marker_path.exists()
    assert other.exists()
    assert not station.config.journal_path.exists()
    assert sorted(p.name for p in station.state_dir.iterdir()) == ["keep.txt"]


def test_journal_reset_refuses_while_the_journal_is_there(station: Station) -> None:
    assert station.run("journal-reset", "--yes-i-checked-the-blanks") == 1

    assert station.config.journal_marker_path.exists()
    assert "is there" in station.text
    assert station.config.journal_marker_path.name == JOURNAL_MARKER_NAME


# ------------------------------------------------------------------- jobs, job, audit


def add_job(station: Station, job_id: str, *, attempt: int = 1, source: str = "local") -> Job:
    import hashlib  # noqa: PLC0415

    art = SMALL.encode("ascii")
    job = Job(
        id=job_id,
        attempt=attempt,
        source=source,  # type: ignore[arg-type]
        kind="test" if source == "local" else "order",
        label="NESSDAN",
        order_ref="" if source == "local" else "#1042",
        material="gold",
        artwork_sha256=hashlib.sha256(art).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )
    store = station.store()
    try:
        store.add_job(job, art)
    finally:
        store.close()
    return job


def test_jobs_lists_the_jobs_oldest_first(station: Station) -> None:
    add_job(station, "first")
    add_job(station, "second", source="backend")

    assert station.run("jobs") == 0

    text = station.text
    assert text.index("first") < text.index("second")
    assert "queued" in text
    assert "NESSDAN" in text
    assert "#1042" in text


def test_jobs_says_when_there_are_none(station: Station) -> None:
    assert station.run("jobs") == 0
    assert "No jobs" in station.text


def test_jobs_shows_only_the_newest_and_says_how_many_are_left_out(station: Station) -> None:
    for index in range(5):
        add_job(station, f"j{index}")

    assert station.run("jobs", "--limit", "2") == 0

    assert "j4" in station.text
    assert "j3" in station.text
    assert "j0 " not in station.text
    assert "3 older jobs" in station.text


def test_job_shows_one_job_with_its_events(station: Station) -> None:
    add_job(station, "b1", source="backend")

    assert station.run("job", "b1") == 0

    text = station.text
    assert "b1" in text
    assert "queued" in text
    assert "gold" in text
    assert "received" in text


def test_job_that_does_not_exist_fails_in_plain_words(station: Station) -> None:
    assert station.run("job", "nope") == 1
    assert "no job nope" in station.text


def test_audit_prints_the_last_records(station: Station) -> None:
    store = station.store()
    for index in range(30):
        store.audit("tap", job_id="j1", index=index)
    store.close()

    assert station.run("audit", "-n", "5") == 0

    assert len([line for line in station.lines if "tap" in line]) == 5
    assert "index=29" in station.text
    assert "index=24" not in station.text


# -------------------------------------------------------------------------- enqueue


def test_enqueue_adds_a_local_test_job_through_the_journal(
    station: Station, svg_file: Path
) -> None:
    assert (
        station.run("enqueue", "--svg", str(svg_file), "--material", "gold", "--label", "T1") == 0
    )

    (job,) = station.jobs()
    assert (job.source, job.kind, job.material, job.label) == ("local", "test", "gold", "T1")
    assert job.state is JobState.QUEUED
    assert job.id in station.text
    store = station.store()
    try:
        assert store.pending_events() == []
        assert store.get_artwork(job.artwork_sha256) == svg_file.read_bytes()
    finally:
        store.close()


def test_enqueue_refuses_a_file_outside_the_profile_with_its_reason(
    station: Station, tmp_path: Path
) -> None:
    rich = tmp_path / "rich.svg"
    rich.write_text(RICH, encoding="ascii")

    assert station.run("enqueue", "--svg", str(rich), "--material", "gold", "--label", "T1") == 1

    assert station.jobs() == []
    assert "rule" in station.text


def needs_svgelements() -> None:
    """Skip where normalize cannot run: it reads SVG with svgelements, which the Pi lacks."""
    svgelements = pytest.importorskip(
        "svgelements", reason="normalize needs svgelements, which is not installed here"
    )
    version = svgelements.SVGELEMENTS_VERSION
    if tuple(int(n) for n in re.findall(r"\d+", version)[:3]) < (1, 9, 6):
        pytest.skip(f"normalize needs svgelements 1.9.6 or later, not {version}")


def test_enqueue_normalize_converts_a_rich_file_first(station: Station, tmp_path: Path) -> None:
    needs_svgelements()
    rich = tmp_path / "rich.svg"
    rich.write_text(RICH, encoding="ascii")

    code = station.run(
        "enqueue", "--svg", str(rich), "--material", "gold", "--label", "T1", "--normalize"
    )

    assert code == 0, station.text
    (job,) = station.jobs()
    assert "stroke #2f7de1" in station.text  # what was ignored
    store = station.store()
    try:
        assert b"data-engraving-profile" in store.get_artwork(job.artwork_sha256)
    finally:
        store.close()


@pytest.mark.parametrize(
    ("argv", "says"),
    [
        (["--material", "silver", "--label", "T1"], "silver"),
        (["--material", "gold", "--label", ""], "label"),
        (["--material", "gold", "--label", "x" * 81], "label"),
    ],
)
def test_enqueue_refuses_an_unknown_material_or_a_bad_label(
    station: Station, svg_file: Path, argv: list[str], says: str
) -> None:
    assert station.run("enqueue", "--svg", str(svg_file), *argv) == 1
    assert says in station.text
    assert station.jobs() == []


def test_enqueue_refuses_a_file_that_is_not_there(station: Station, tmp_path: Path) -> None:
    missing = tmp_path / "missing.svg"
    assert station.run("enqueue", "--svg", str(missing), "--material", "gold", "--label", "T") == 1
    assert "cannot be read" in station.text


def test_normalize_writes_the_profile_file_and_says_what_was_ignored(
    station: Station, tmp_path: Path
) -> None:
    needs_svgelements()
    rich = tmp_path / "rich.svg"
    rich.write_text(RICH, encoding="ascii")
    out = tmp_path / "out.svg"

    assert station.run("normalize", str(rich), str(out)) == 0

    assert b"data-engraving-profile" in out.read_bytes()
    assert "stroke #2f7de1" in station.text
    assert "fits the engrave window" in station.text


# ------------------------------------------------------------------------- testgrid


GRID = ["--rows", "power_pct=40,50", "--columns", "speed_mm_s=1200,1500"]


def test_testgrid_adds_a_local_test_job_with_its_grid(station: Station) -> None:
    assert station.run("testgrid", "--material", "gold", "--grid-id", "C-FIRST", *GRID) == 0

    (job,) = station.jobs()
    assert (job.source, job.kind, job.material) == ("local", "test", "gold")
    store = station.store()
    try:
        spec = grid_spec_from_json(store.get_test_spec(job.id, job.attempt) or "")
        assert store.pending_events() == []
    finally:
        store.close()
    gold = station.config.materials["gold"].passes[0]
    assert spec.grid_id == "C-FIRST"
    assert (spec.rows.name, spec.rows.values) == ("power_pct", (40.0, 50.0))
    assert (spec.columns.name, spec.columns.values) == ("speed_mm_s", (1200.0, 1500.0))
    assert spec.base == gold
    assert "4 cells" in station.text


def test_testgrid_base_pass_options_change_the_materials_first_pass(station: Station) -> None:
    code = station.run(
        "testgrid",
        "--material",
        "black",
        "--grid-id",
        "G2-BLACK-B",
        "--rows",
        "frequency_khz=30,40",
        "--columns",
        "line_spacing_mm=0.05,0.07",
        "--power-pct",
        "30",
        "--speed-mm-s",
        "1000",
        "--frequency-khz",
        "50",
        "--line-spacing-mm",
        "0.06",
    )

    assert code == 0, station.text
    (job,) = station.jobs()
    store = station.store()
    spec = grid_spec_from_json(store.get_test_spec(job.id, job.attempt) or "")
    store.close()
    assert spec.base.params.power_pct == 30.0
    assert spec.base.params.speed_mm_s == 1000.0
    assert spec.base.params.frequency_khz == 50.0
    assert spec.base.line_spacing_mm == 0.06
    assert spec.base.angle_deg == station.config.materials["black"].passes[0].angle_deg


def _stored_spec(station: Station) -> GridSpec:
    (job,) = station.jobs()
    store = station.store()
    try:
        return grid_spec_from_json(store.get_test_spec(job.id, job.attempt) or "")
    finally:
        store.close()


def test_testgrid_keeps_the_grids_own_cell_and_gap_when_they_are_not_given(
    station: Station,
) -> None:
    assert station.run("testgrid", "--material", "gold", "--grid-id", "C-FIRST", *GRID) == 0

    spec = _stored_spec(station)
    assert (spec.cell_mm, spec.gap_mm) == (GridSpec.cell_mm, GridSpec.gap_mm) == (5.0, 1.0)
    assert spec.origin_face_mm == GridSpec.origin_face_mm == (6.0, 12.0)


def _first_cell_corner(station: Station, spec: GridSpec) -> tuple[float, float]:
    plan = make_test_grid(
        station.jobs()[0], spec, station.config.jig, station.config.field,
        station.config.plan_limits,
    )  # fmt: skip
    (cell,) = (p for p in plan.passes if p.name == "cell r1 c1")
    xs = [x for path in cell.paths for x, _ in path.points]
    ys = [y for path in cell.paths for _, y in path.points]
    return min(xs), min(ys)


def test_testgrid_origin_option_moves_the_grid_on_the_face(station: Station) -> None:
    """2026-11-28, for several grids side by side on one part: the first cell's top-left
    corner goes where --origin-mm puts it, and the stored spec keeps it."""
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "G4", *SMALL_GRID, "--speed-mm-s", "500",
        "--origin-mm", "30,20",
    )  # fmt: skip

    assert code == 0, station.text
    spec = _stored_spec(station)
    assert spec.origin_face_mm == (30.0, 20.0)
    moved = _first_cell_corner(station, spec)
    default = _first_cell_corner(station, replace(spec, origin_face_mm=GridSpec.origin_face_mm))
    assert abs(moved[0] - default[0]) == pytest.approx(24.0, abs=0.1)
    assert abs(moved[1] - default[1]) == pytest.approx(8.0, abs=0.1)


def test_testgrid_refuses_an_origin_that_takes_the_grid_out_of_the_engrave_window(
    station: Station,
) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "G5", *SMALL_GRID, "--speed-mm-s", "500",
        "--origin-mm", "80,80",
    )  # fmt: skip

    assert code == 1
    assert "engrave window" in station.text
    assert station.jobs() == []


SMALL_GRID = ["--rows", "power_pct=20,60,100", "--columns", "frequency_khz=30,60"]
"""Rows whose labels sit to the right, and column labels narrow enough for 2.5 mm cells."""


def test_testgrid_cell_and_gap_options_size_the_grid(station: Station) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "G3", *SMALL_GRID,
        "--speed-mm-s", "500", "--cell-mm", "2.5", "--gap-mm", "0.5",
    )  # fmt: skip

    assert code == 0, station.text
    spec = _stored_spec(station)
    assert (spec.cell_mm, spec.gap_mm) == (2.5, 0.5)
    gold = station.config.materials["gold"].passes[0]
    assert spec.base == replace(gold, params=replace(gold.params, speed_mm_s=500.0))
    assert "6 cells" in station.text
    # The stored spec makes 2.5 mm cells 3.0 mm apart.
    plan = make_test_grid(
        station.jobs()[0], spec, station.config.jig, station.config.field,
        station.config.plan_limits,
    )  # fmt: skip
    lows = []
    for name in ("cell r1 c1", "cell r1 c2"):
        (cell,) = (p for p in plan.passes if p.name == name)
        xs = [x for path in cell.paths for x, _ in path.points]
        ys = [y for path in cell.paths for _, y in path.points]
        assert max(xs) - min(xs) == pytest.approx(2.5, abs=0.1)
        assert max(ys) - min(ys) == pytest.approx(2.5, abs=0.1)
        lows.append(min(xs))
    assert lows[1] - lows[0] == pytest.approx(3.0, abs=0.1)


@pytest.mark.parametrize(
    ("option", "value", "name", "least"),
    [("--cell-mm", "0.9", "cell_mm", "1.0 mm"), ("--gap-mm", "0.4", "gap_mm", "0.5 mm")],
)
def test_testgrid_refuses_a_cell_or_gap_under_its_least_size(
    station: Station, option: str, value: str, name: str, least: str
) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "G1", *SMALL_GRID, option, value,
    )  # fmt: skip

    assert code == 1
    assert name in station.text
    assert least in station.text
    assert station.jobs() == []


def test_testgrid_refuses_cells_too_narrow_for_their_column_labels(station: Station) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "G1", *GRID,
        "--cell-mm", "2.5", "--gap-mm", "0.5",
    )  # fmt: skip

    assert code == 1
    assert "too wide for columns 3.0 mm apart" in station.text
    assert station.jobs() == []


def test_testgrid_refuses_an_unknown_axis(station: Station) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "G1", "--rows", "pulse_ns=1,2",
        "--columns", "speed_mm_s=500",
    )  # fmt: skip
    assert code == 1
    assert "pulse_ns" in station.text
    assert "power_pct" in station.text
    assert station.jobs() == []


@pytest.mark.parametrize("value", ["power_pct", "power_pct=", "power_pct=a,b", "power_pct=nan"])
def test_testgrid_refuses_an_axis_it_cannot_read(station: Station, value: str) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "G1", "--rows", value,
        "--columns", "speed_mm_s=500",
    )  # fmt: skip
    assert code == 1
    assert station.jobs() == []


def test_testgrid_refuses_a_cell_over_the_limits_and_names_it(station: Station) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "G1", "--rows", "power_pct=100",
        "--columns", "speed_mm_s=10",
    )  # fmt: skip
    assert code == 1
    assert "Cell row 1, column 1" in station.text
    assert station.jobs() == []


def test_testgrid_refuses_an_unknown_material(station: Station) -> None:
    assert station.run("testgrid", "--material", "silver", "--grid-id", "G1", *GRID) == 1
    assert "silver" in station.text


# -------------------------------------------------------------------- cancel and arm


def test_cancel_sends_the_command_and_prints_the_stations_answer(running: Station) -> None:
    add_job(running, "j1")
    with Answerer(running) as answerer:
        assert running.run("cancel", "j1") == 0

    assert answerer.seen == [("cancel", {"job_id": "j1", "attempt": 1})]
    assert "Done: cancel." in running.text
    assert list((running.run_dir / "answers").glob("*.json")) == []


def test_cancel_finds_the_attempt_that_has_not_finished(running: Station) -> None:
    add_job(running, "j1", attempt=1)
    add_job(running, "j1", attempt=2)
    store = running.store()
    store.transition("j1", 1, JobState.CANCELLED)
    store.close()

    with Answerer(running) as answerer:
        assert running.run("cancel", "j1") == 0

    assert answerer.seen == [("cancel", {"job_id": "j1", "attempt": 2})]


def test_cancel_with_two_waiting_attempts_asks_which(running: Station) -> None:
    add_job(running, "j1", attempt=1)
    add_job(running, "j1", attempt=2)
    assert running.run("cancel", "j1") == 1
    assert "--attempt" in running.text


def test_cancel_of_a_job_that_is_not_waiting_sends_nothing(running: Station) -> None:
    with Answerer(running) as answerer:
        assert running.run("cancel", "nope") == 1
    assert answerer.seen == []
    assert "nope" in running.text


def test_cancel_all_waiting(running: Station) -> None:
    with Answerer(running) as answerer:
        assert running.run("cancel", "--all-waiting") == 0
    assert answerer.seen == [("cancel_all_waiting", {})]


def test_cancel_needs_a_job_or_all_waiting_but_not_both(running: Station) -> None:
    assert running.run("cancel") == 1
    assert running.run("cancel", "j1", "--all-waiting") == 1


def test_a_refused_command_exits_one_with_the_stations_sentence(running: Station) -> None:
    def refuse(name: str, args: dict) -> tuple[bool, str]:
        return False, "Nothing is waiting to be armed."

    with Answerer(running, refuse):
        assert running.run("arm") == 1
    assert "Nothing is waiting to be armed." in running.text


def test_arm_sends_nothing_when_the_service_is_not_running(station: Station) -> None:
    assert station.run("arm") == 1

    assert "not running" in station.text
    store = station.store()
    try:
        assert store.take_commands() == []
    finally:
        store.close()


@pytest.mark.slow
def test_arm_is_written_within_seconds_of_being_asked_for_or_not_at_all(
    running: Station,
) -> None:
    """Added after the review of 2026-11-18. The journal's own wait for another writer is
    30 s, and sending a command makes three writes (the open's two, then the command's row),
    so ``laserctl arm`` could make the pedal live long after it was asked for (AGENTS.md rule
    1, "in that moment"). Writing a command now waits ``COMMAND_WRITE_WAIT_S`` in all: with
    the journal held longer, nothing is sent and laserctl says why."""
    holder = sqlite3.connect(running.config.journal_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        began = time.monotonic()
        assert running.run("arm") == 1
        took = time.monotonic() - began
    finally:
        holder.execute("COMMIT")
        holder.close()

    assert took < cli.COMMAND_WRITE_WAIT_S + 1.0, f"laserctl waited {took:.1f} s"
    assert BUSY in running.text
    store = running.store()
    try:
        assert store.take_commands() == []
    finally:
        store.close()


def test_a_command_the_station_does_not_answer_says_so(running: Station) -> None:
    running.env.answer_timeout_s = 0.3

    assert running.run("arm") == 1

    assert "did not answer" in running.text


# -------------------------------------------------------------------- sim commands


@pytest.mark.parametrize(
    ("argv", "name", "args"),
    [
        (["sim", "power", "on"], "sim_power", {"on": True}),
        (["sim", "power", "off"], "sim_power", {"on": False}),
        (["sim", "tap"], "sim_tap", {}),
        (["sim", "hold", "--seconds", "3"], "sim_hold", {"seconds": 3.0}),
        (["sim", "hold"], "sim_hold", {"seconds": 2.5}),
    ],
)
def test_the_sim_commands_go_to_the_station(
    running: Station, argv: list[str], name: str, args: dict
) -> None:
    with Answerer(running) as answerer:
        assert running.run(*argv) == 0
    assert answerer.seen == [(name, args)]


@pytest.mark.parametrize(
    ("argv", "seconds"),
    [(["screen-test"], 60), (["screen-test", "--seconds", "600"], 600)],
)
def test_screen_test_asks_the_station_for_the_test_pattern(
    running: Station, argv: list[str], seconds: int
) -> None:
    with Answerer(running, lambda name, args: (True, "The screen shows it.")) as answerer:
        assert running.run(*argv) == 0
    assert answerer.seen == [("screen_test", {"seconds": seconds})]
    assert "The screen shows it." in running.text


@pytest.mark.parametrize("seconds", ["0", "3601", "1.5", "x"])
def test_screen_test_refuses_a_time_it_cannot_send(running: Station, seconds: str) -> None:
    with pytest.raises(SystemExit) as code:
        running.run("screen-test", "--seconds", seconds)
    assert code.value.code == 2


def test_screen_test_works_in_hardware_mode_too(tmp_path: Path) -> None:
    station = Station(tmp_path, mode="hardware")
    with doctor.hold_station_lock(station.run_dir), Answerer(station) as answerer:
        assert station.run("screen-test", "--seconds", "5") == 0
    assert answerer.seen == [("screen_test", {"seconds": 5})]


def test_screen_test_sends_nothing_when_the_service_is_not_running(station: Station) -> None:
    assert station.run("screen-test") == 1
    assert "not running" in station.text


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        ("1.5", "Released before the 2 s hold was done, so nothing is engraved."),
        ("2.5", "Released 0.5 s after the 2 s hold was done: if the red dot was on, that "),
        ("4.9", "Released 2.9 s after the 2 s hold was done: if the red dot was on, that "),
        ("5", "Held 5 s: past the 2 s hold and the 3 s after it in which lifting engraves"),
        ("8", "Held 8 s: past the 2 s hold and the 3 s after it in which lifting engraves"),
    ],
)
def test_sim_hold_says_whether_its_release_engraves(
    running: Station, seconds: str, said: str
) -> None:
    """The owner's decision of 2026-11-16: ``sim hold --seconds N`` presses for N s and then
    releases, and the release after the completed 2 s hold is what engraves, within the 3 s
    release window: 2.5 engraves and 8 does not."""
    with Answerer(running):
        assert running.run("sim", "hold", "--seconds", seconds) == 0
    assert said in running.text


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (2.0, "Released before the 2 s hold was done, so nothing is engraved."),
        (2.005, "Released just as the 2 s hold was done: that release may not engrave"),
        (2.03, "Released just as the 2 s hold was done: that release may not engrave"),
        (2.06, "Released 0.06 s after the 2 s hold was done: if the red dot was on, that "),
        (4.95, "at the end of the 3 s in which lifting engraves: that release may not engrave"),
        (4.99, "at the end of the 3 s in which lifting engraves: that release may not engrave"),
        (5.0, "Held 5 s: past the 2 s hold and the 3 s after it in which lifting engraves"),
        (9.99, "Held 9.99 s: past the 2 s hold and the 3 s after it in which lifting"),
        (10.0, "the pedal reads stuck after 10 s"),
        (12.0, "the laser must be switched off and on"),
    ],
)
def test_sim_hold_tells_the_edges_and_the_stuck_pedal_as_they_are(
    seconds: float, said: str
) -> None:
    """Added for the verifiers' start attack D7 of 2026-11-17 (probe_simhold.py). At 2.0 s
    the text said the release engraves, but the HOLD needs a reading down at the end of the two
    seconds, so it did not; at 4.99 s it said engraves, but the window counts from the
    reported hold and the release is reported debounce_s after the contact opens, so it was
    held too long; at 12 s it left out that the pedal faults as stuck at 10 s and the job is
    spent until the laser is switched off and on. Near both edges it now says it may not
    engrave."""
    text = cli.sim_hold_outcome(seconds, 2.0, 3.0, debounce_s=0.04, stuck_s=10.0)
    assert said in text
    if "may not" in text or seconds <= 2.0 or seconds >= 5.0:
        assert "that release engraves" not in text


def test_sim_hold_help_says_it_presses_then_releases() -> None:
    hold = cli.build_parser()._subparsers._group_actions[0].choices["sim"]  # type: ignore[union-attr]
    text = hold._subparsers._group_actions[0].choices["hold"].format_help()  # type: ignore[union-attr]
    flat = " ".join(text.split())
    assert "then release" in flat
    assert "2.5 engraves and 8 does not" in flat


def test_status_names_the_moment_to_lift_the_foot(running: Station) -> None:
    """status.json says "releasing" (the device API is sent "holding" instead)."""
    running.write_status(mode="releasing", message="Lift your foot to engrave.")
    assert running.run("status") == 0
    assert "The hold is done: lift your foot to engrave." in running.text


def test_sim_render_copies_the_stations_picture(running: Station, tmp_path: Path) -> None:
    out = tmp_path / "sim.png"
    with Answerer(running) as answerer:
        assert running.run("sim", "render", str(out)) == 0

    ((name, args),) = answerer.seen
    assert name == "sim_render"
    assert Image.open(out).size == (4, 4)
    assert not (running.run_dir / args["file_name"]).exists()


@pytest.mark.parametrize(
    "argv", [["sim", "power", "on"], ["sim", "tap"], ["sim", "hold"], ["sim", "render", "x.png"]]
)
def test_the_sim_commands_refuse_in_hardware_mode(tmp_path: Path, argv: list[str]) -> None:
    station = Station(tmp_path, mode="hardware")
    with doctor.hold_station_lock(station.run_dir), Answerer(station) as answerer:
        assert station.run(*argv) == 1
    assert answerer.seen == []
    assert "simulated mode" in station.text


# --------------------------------------------------------------------------- render


def test_render_draws_the_job_as_the_operator_sees_the_plate(
    station: Station, svg_file: Path, tmp_path: Path
) -> None:
    station.run("enqueue", "--svg", str(svg_file), "--material", "gold", "--label", "T1")
    (job,) = station.jobs()
    out = tmp_path / "job.png"

    assert station.run("render", job.id, str(out)) == 0, station.text

    text = station.text
    assert "farthest from you" in text
    image = Image.open(out).convert("RGB")
    width, height = image.size
    assert width == height  # the 90 x 90 mm square face
    assert width > 500
    marked = [
        (x, y)
        for x in range(width)
        for y in range(height)
        if image.getpixel((x, y)) == cli.MARK_RGB
    ]
    assert marked
    # The artwork's rectangle sits left of the face's middle and above it (FACE y 25..30 of
    # 61, x 30..40 of 80): the face's top edge is at the top of the picture.
    xs = [x for x, _ in marked]
    ys = [y for _, y in marked]
    assert max(xs) < width * 0.55
    assert max(ys) < height * 0.55
    assert job.state is JobState.QUEUED
    assert station.jobs()[0].state is JobState.QUEUED  # rendering changes nothing in the journal


def test_render_draws_a_test_grid(station: Station, tmp_path: Path) -> None:
    station.run("testgrid", "--material", "gold", "--grid-id", "C-FIRST", *GRID)
    (job,) = station.jobs()
    out = tmp_path / "grid.png"

    assert station.run("render", job.id, str(out)) == 0, station.text

    assert Image.open(out).size[0] > 100
    assert "marks" in station.text


def test_render_draws_a_filled_cell_solid_so_it_shows_no_seam_the_marks_do_not_have(
    station: Station, tmp_path: Path
) -> None:
    station.run("testgrid", "--material", "gold", "--grid-id", "C-FIRST", *GRID)
    (job,) = station.jobs()
    out = tmp_path / "grid.png"
    assert station.run("render", job.id, str(out)) == 0

    image = Image.open(out).convert("RGB")
    # With the example's jig, cell (row r, column c) covers FACE x 6 + 6c .. 11 + 6c and
    # y 12 + 6r .. 17 + 6r; the picture starts 8 mm left of the face and 8 mm above it,
    # at 10 pixels a millimetre. Inside each cell, 0.5 mm in from its edges:
    for row in (0, 1):
        for column in (0, 1):
            left = (8 + 6 + 6 * column + 0.5) * 10
            top = (8 + 12 + 6 * row + 0.5) * 10
            inside = [
                image.getpixel((round(left + dx), round(top + dy)))
                for dx in range(40)
                for dy in range(40)
            ]
            assert set(inside) == {cli.MARK_RGB}, (row, column)


def test_render_of_an_unknown_job_fails(station: Station, tmp_path: Path) -> None:
    assert station.run("render", "nope", str(tmp_path / "x.png")) == 1
    assert not (tmp_path / "x.png").exists()


# ----------------------------------------------------------------- the other commands


def test_safe_off_runs_the_safeoff_module_with_this_configuration(station: Station) -> None:
    assert station.run("safe-off") == 0
    assert station.safeoff_calls == [["--config", str(station.config_path)]]


def test_an_unexpected_error_is_one_plain_line_and_exit_one(station: Station) -> None:
    def broken(argv: list[str]) -> int:
        raise RuntimeError("a bug")

    station.env.run_safeoff = broken

    assert station.run("safe-off") == 1

    assert len(station.errors) == 1
    assert "unexpected error" in station.errors[0]
    assert "RuntimeError" in station.errors[0]


def test_safe_off_refuses_while_the_service_runs(running: Station) -> None:
    assert running.run("safe-off") == 1
    assert running.safeoff_calls == []
    assert "systemctl stop laser-station" in running.text


def test_doctor_commands_run_through_laserctl(station: Station, tmp_path: Path) -> None:
    usb = tmp_path / "usb"
    (usb / "1-1").mkdir(parents=True)
    (usb / "1-1" / "idVendor").write_text("9588\n", encoding="ascii")
    (usb / "1-1" / "idProduct").write_text("9899\n", encoding="ascii")
    station.env.doctor = doctor.DoctorEnv(usb_root=usb, out=station.lines.append)

    assert station.run("doctor", "usb") == 0
    assert "9588:9899" in station.text

    assert station.run("doctor", "connect") == 1
    assert "simulated mode" in station.text


def test_ezcad_import_prints_what_the_files_say(station: Station, tmp_path: Path) -> None:
    folder = tmp_path / "110mm" / "plug"
    folder.mkdir(parents=True)
    (folder / "markcfg7").write_text("[LMC_CFG]\nFIELDSIZE=110\n", encoding="ascii")

    assert station.run("ezcad-import", str(tmp_path / "110mm")) == 0

    assert "110" in station.text


def test_ezcad_import_of_a_missing_folder_fails_in_one_sentence(
    station: Station, tmp_path: Path
) -> None:
    assert station.run("ezcad-import", str(tmp_path / "nothing")) == 1
    assert "Traceback" not in station.text


def test_no_output_ever_holds_a_traceback(station: Station, tmp_path: Path) -> None:
    for argv in (
        ["job", "x"],
        ["render", "x", str(tmp_path / "a.png")],
        ["enqueue", "--svg", str(tmp_path), "--material", "gold", "--label", "x"],
        ["normalize", str(tmp_path / "none.svg"), str(tmp_path / "out.svg")],
    ):
        assert station.run(*argv) == 1
        assert "Traceback" not in station.text
        assert station.text.strip()


# ------------------------------------------- testgrid --dark-trial (2026-11-28, jobs.md)


DARK_GRID = [
    "--rows", "speed_mm_s=150,300,600,1000", "--columns", "frequency_khz=30,60",
    "--power-pct", "100", "--line-spacing-mm", "0.02", "--cell-mm", "2.5", "--gap-mm", "0.5",
]  # fmt: skip
"""Research grid D's cells at 100 % power: up to 6.67 J/mm2 per pass."""


def stored_spec(station: Station, job: Job) -> str:
    store = station.store()
    try:
        return store.get_test_spec(job.id, job.attempt) or ""
    finally:
        store.close()


def _tight_dose_cap(station: Station) -> None:
    text = station.config_path.read_text(encoding="utf-8")
    text = text.replace("max_dose_j_mm2 = 25.0", "max_dose_j_mm2 = 1.0")
    station.config_path.write_text(text, encoding="utf-8")
    station.config = load_station_config(station.config_path)


def test_without_dark_trial_grid_d_is_refused_at_the_stations_cap(station: Station) -> None:
    _tight_dose_cap(station)
    code = station.run("testgrid", "--material", "gold", "--grid-id", "D-P100", *DARK_GRID)

    assert code == 1
    assert "max_dose_j_mm2 of 1.0" in station.text
    assert station.jobs() == []


def test_dark_trial_adds_the_one_job_that_carries_the_raised_cap(station: Station) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "D-P100", *DARK_GRID, "--dark-trial"
    )

    assert code == 0, station.text
    (job,) = station.jobs()
    assert (job.source, job.kind, job.material) == ("local", "test", "gold")
    text = stored_spec(station, job)
    spec = grid_spec_from_json(text)
    gold = station.config.materials["gold"].passes[0]
    assert spec.dark_trial is True
    assert json.loads(text)["dark_trial"] is True
    assert (spec.cell_mm, spec.gap_mm, spec.base.line_spacing_mm) == (2.5, 0.5, 0.02)
    # The labels keep the material's own first pass: the cells' slow speed would put more
    # on a label stroke than the line energy limit allows.
    assert spec.label.params == gold.params
    store = station.store()
    try:
        artwork = store.get_artwork(job.artwork_sha256)
    finally:
        store.close()
    assert hashlib.sha256(text.encode("ascii")).hexdigest().encode("ascii") in artwork
    plan = make_test_grid(
        job, spec, station.config.jig, station.config.field, station.config.plan_limits
    )
    assert plan.dark_trial is True
    assert len(plan.passes) == 2 * 8 + 1


def test_dark_trial_prints_one_plain_warning_line(station: Station) -> None:
    _tight_dose_cap(station)
    station.run("testgrid", "--material", "gold", "--grid-id", "D-P100", *DARK_GRID, "--dark-trial")

    warnings = [line for line in station.lines if "dose cap" in line]
    assert warnings == [
        "WARNING: for this job only, the dose cap is raised from 1 to 7 J/mm2 per pass, "
        "because the dark-mark trial on gold (research grid D) needs up to 6.7; it cuts into "
        "the metal, so run it only with extraction on."
    ]
    assert "Each cell is marked twice: at 45 degrees, then crossed at 135 degrees." in station.lines


def test_an_ordinary_grid_prints_no_warning_and_stores_no_flag(station: Station) -> None:
    assert station.run("testgrid", "--material", "gold", "--grid-id", "C-FIRST", *GRID) == 0

    (job,) = station.jobs()
    assert "dose cap" not in station.text
    assert "dark_trial" not in stored_spec(station, job)


def test_dark_trial_refuses_a_cell_over_seven_joules_and_adds_nothing(station: Station) -> None:
    code = station.run(
        "testgrid", "--material", "gold", "--grid-id", "D", "--rows", "power_pct=70,70.1",
        "--columns", "frequency_khz=30", "--speed-mm-s", "100", "--line-spacing-mm", "0.02",
        "--dark-trial",
    )  # fmt: skip

    assert code == 1
    assert "Cell row 2, column 1" in station.text
    assert "max_dose_j_mm2 of 7.0" in station.text
    assert station.jobs() == []


def test_dark_trial_takes_no_number_from_the_operator(station: Station) -> None:
    for extra in (["--dark-trial=9"], ["--dark-trial", "9"], ["--max-dose-j-mm2", "9"]):
        with pytest.raises(SystemExit) as stop:
            station.run("testgrid", "--material", "gold", "--grid-id", "D", *DARK_GRID, *extra)
        assert stop.value.code == 2
    assert station.jobs() == []


def test_enqueue_has_no_dark_trial(station: Station, tmp_path: Path) -> None:
    artwork = tmp_path / "small.svg"
    artwork.write_text(SMALL, encoding="ascii")

    with pytest.raises(SystemExit) as stop:
        station.run(
            "enqueue", "--svg", str(artwork), "--material", "gold", "--label", "x", "--dark-trial"
        )
    assert stop.value.code == 2
    assert station.jobs() == []

    assert station.run("enqueue", "--svg", str(artwork), "--material", "gold", "--label", "x") == 0
    (job,) = station.jobs()
    assert stored_spec(station, job) == ""


def test_render_checks_a_dark_trial_as_the_station_would(station: Station, tmp_path: Path) -> None:
    station.run("testgrid", "--material", "gold", "--grid-id", "D-P100", *DARK_GRID, "--dark-trial")
    (job,) = station.jobs()
    out = tmp_path / "dark.png"

    assert station.run("render", job.id, str(out)) == 0, station.text

    assert Image.open(out).size[0] > 100


def test_an_ordinary_grid_job_whose_stored_spec_is_edited_to_claim_the_trial_is_refused(
    station: Station, tmp_path: Path
) -> None:
    """The stored spec of a plain grid job, rewritten in the job database to grid D's cells
    with ``dark_trial``: the job was not made as a trial, so nothing obeys the claim."""
    assert station.run("testgrid", "--material", "gold", "--grid-id", "C-FIRST", *GRID) == 0
    (job,) = station.jobs()
    gold = station.config.materials["gold"].passes[0]
    claimed = GridSpec(
        grid_id="C-FIRST",
        rows=GridAxis("speed_mm_s", (150.0,)),
        columns=GridAxis("frequency_khz", (30.0,)),
        base=dataclasses.replace(
            gold, params=dataclasses.replace(gold.params, power_pct=100.0), line_spacing_mm=0.02
        ),
        label=PassSpec(name="label", kind="contour", params=gold.params),
        dark_trial=True,
    )
    connection = sqlite3.connect(station.config.journal_path)
    try:
        connection.execute(
            "UPDATE jobs SET test_spec = ? WHERE job_id = ?", (grid_spec_to_json(claimed), job.id)
        )
        connection.commit()
    finally:
        connection.close()

    assert station.run("render", job.id, str(tmp_path / "x.png")) == 1

    assert "was not made as one" in station.text
    assert not (tmp_path / "x.png").exists()
