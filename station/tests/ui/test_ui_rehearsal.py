"""``laserctl rehearse`` and ``ui.rehearsal``: the screen's pages for commissioning Part C, in
order, each named first, with the laser off (added 2026-11-18, when the screen became the
station's only indicator).

It must never reach the laser: the module imports nothing that could, nothing in the station
imports it, it refuses while the station service holds its lock, and it closes the screen
however it ends. Real SPI is forbidden in the tests (``LASERSTATION_FORBID_SPI``); the
screen is a recording stand-in given through ``CliEnv``.
"""

from __future__ import annotations

import ast
import itertools
import signal
import tomllib
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageChops

import laserstation
from laserstation import cli
from laserstation.config import load_station_config
from laserstation.model import Problem, StationMode, StationStatus
from laserstation.tools import doctor
from laserstation.ui import display as ui
from laserstation.ui import rehearsal
from laserstation.ui.indicator import HELD_TOO_LONG_NOTICE, Situation, situation_for

PACKAGE = Path(laserstation.__file__).resolve().parent
EXAMPLE = PACKAGE.parents[1] / "config" / "station.example.toml"
SOURCE = PACKAGE / "ui" / "rehearsal.py"


class Panel:
    """A recording stand-in for the Mini PiTFT."""

    size = (240, 135)

    def __init__(self) -> None:
        self.frames: list[Image.Image] = []
        self.lit: list[bool] = []
        self.closed = 0

    def show(self, frame: Image.Image) -> None:
        self.frames.append(frame)

    def stay_lit(self, lit: bool) -> None:
        self.lit.append(lit)

    def close(self) -> None:
        self.closed += 1


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps = 0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += seconds


def write_config(tmp_path: Path, *, display_kind: str = "st7789") -> Path:
    text = EXAMPLE.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    for key in ("state_dir", "spool_dir", "run_dir"):
        folder = tmp_path / key
        folder.mkdir()
        text = text.replace(f'{key} = "{data[key]}"', f'{key} = "{folder.as_posix()}"')
    assert text.count('kind = "png"') == 1
    text = text.replace('kind = "png"', f'kind = "{display_kind}"')
    path = tmp_path / "station.toml"
    path.write_text(text, encoding="utf-8")
    assert load_station_config(path).display.kind == display_kind
    return path


class Run:
    """``laserctl`` against a temporary configuration, with the screen given."""

    def __init__(self, tmp_path: Path, *, display_kind: str = "st7789") -> None:
        self.path = write_config(tmp_path, display_kind=display_kind)
        self.config = load_station_config(self.path)
        self.panel = Panel()
        self.built = 0
        self.time = FakeTime()
        self.lines: list[str] = []
        self.errors: list[str] = []
        self.states: list[str | None] = ["inactive"]
        """What systemd says of the station service, one answer per question; the last one
        repeats. Every test gives it, so no test asks this machine's own systemd."""

        def build(_config: object) -> Panel:
            self.built += 1
            return self.panel

        def service_state() -> str | None:
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]

        self.env = cli.CliEnv(
            environ={},
            out=self.lines.append,
            err=self.errors.append,
            rehearsal_display=build,
            clock=self.time.clock,
            sleep=self.time.sleep,
            service_state=service_state,
        )

    def __call__(self, *argv: str) -> int:
        return cli.main(["--config", str(self.path), "rehearse", *argv], env=self.env)


@pytest.fixture(scope="module")
def materials(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """The example configuration's materials: a gold and a black blank."""
    return load_station_config(write_config(tmp_path_factory.mktemp("config"))).materials


# ----------------------------------------------------------------- it cannot reach the laser


def imported_by(path: Path) -> set[str]:
    """Every module ``path`` imports, and ``package.name`` for each ``from package import
    name``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def test_it_imports_nothing_that_could_reach_the_laser() -> None:
    """Pictures only: no journal, no spool, no commands, no interlock, no USB, no laser."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            if node.module == "laserstation.ui":
                assert {alias.name for alias in node.names} == {"display"}
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    allowed = {
        "__future__",
        "math",
        "time",
        "collections.abc",
        "dataclasses",
        "typing",
        "PIL",
        "laserstation.model",
        "laserstation.ui",
        "laserstation.ui.indicator",
        "laserstation.ui.problems",
    }
    assert imported <= allowed, imported - allowed


def test_only_laserctl_imports_it_and_only_inside_its_command() -> None:
    """The station service, the laser loop, the interlock and the lmc package never load it,
    so no path that can reach the laser leads to the rehearsal, nor the other way round."""
    users = sorted(
        path.name
        for path in PACKAGE.rglob("*.py")
        if path != SOURCE and "laserstation.ui.rehearsal" in imported_by(path)
    )
    assert users == ["cli.py"]
    tree = ast.parse((PACKAGE / "cli.py").read_text(encoding="utf-8"))
    for node in tree.body:  # never at the top of laserctl: only inside ``_rehearse``
        if isinstance(node, ast.ImportFrom):
            assert "rehearsal" not in {alias.name for alias in node.names}


# ------------------------------------------------------------------------- the scenes


def statuses(scenes: list[rehearsal.Scene]) -> list[Any]:
    return [shot.status for scene in scenes for shot in scene.shots]


def test_every_situation_shows_and_the_cues_part_c_names(materials: Any) -> None:
    every = rehearsal.scenes(materials, hold_s=2.0, release_s=3.0)
    shown = [s for s in statuses(every) if isinstance(s, StationStatus)]
    assert {situation_for(s) for s in shown} == set(Situation)
    assert any(s.notice == HELD_TOO_LONG_NOTICE for s in shown)
    problems = {s.problem for s in shown}
    assert {Problem.PEDAL, Problem.LASER_LINK, Problem.JOB_INTERRUPTED} <= problems
    assert None in statuses(every)  # the dark screen of a program that died (C9)
    assert rehearsal.WAIT_PAGE in statuses(every)  # the station late: foot still
    for scene in every:
        assert scene.name
        assert scene.where
        assert scene.shots
    lamps = {s.job.material for s in shown if s.job is not None}
    assert {"gold", "black"} <= {materials[m].lamp for m in lamps if m in materials}


def test_the_scenes_come_in_the_order_part_c_meets_them(materials: Any) -> None:
    names = [scene.name for scene in rehearsal.scenes(materials, hold_s=2.0, release_s=3.0)]
    order = [
        "Starting",
        "No job, laser off",
        "Pedal live",
        "Red box on",
        "Hold",
        "Lift to engrave",
        "Engraving",
        "Done",
        "Stopped",
    ]
    places = [names.index(name) for name in order]
    assert places == sorted(places)
    assert names[-2:] == ["Real speed: lift in time", "Real speed: held too long"]


@pytest.mark.parametrize(("hold_s", "release_s"), [(2.0, 3.0), (1.5, 0.75)])
def test_the_hold_and_the_lift_play_at_the_station_s_own_speed(
    hold_s: float, release_s: float, materials: Any
) -> None:
    """At the configured hold and release window, then both endings: lifted in time (it
    engraves) and held too long (nothing fires)."""
    every = {s.name: s for s in rehearsal.scenes(materials, hold_s=hold_s, release_s=release_s)}
    lifted = every["Real speed: lift in time"].shots
    kept = every["Real speed: held too long"].shots
    for shots in (lifted, kept):
        modes = [shot.status.mode for shot in shots if shot.status is not None]
        assert modes[:3] == [StationMode.PREVIEW, StationMode.HOLDING, StationMode.RELEASING]
        assert shots[1].seconds == hold_s
    assert lifted[2].seconds == min(rehearsal.LIFTED_AFTER_S, release_s)
    assert lifted[3].status is not None
    assert lifted[3].status.mode is StationMode.MARKING
    assert kept[2].seconds == release_s
    assert kept[3].status is not None
    assert kept[3].status.notice == HELD_TOO_LONG_NOTICE

    frames, length = rehearsal.timeline(every["Real speed: lift in time"], page_s=4.0)
    assert length == pytest.approx(3.0 + hold_s + min(1.0, release_s) + 5.0 + 3.0)
    times = [at for at, _status in frames]
    assert times == sorted(times)
    gaps = {round(b - a, 6) for a, b in itertools.pairwise(times)}
    assert max(gaps) <= rehearsal.FRAME_S + 1e-9
    holds = [s for _at, s in frames if s is not None and s.mode is StationMode.HOLDING]
    cells = [ui.hold_cells(s, hold_s) for s in holds]
    assert cells == sorted(cells)
    assert cells[0] == 0
    assert max(cells) < ui.HOLD_CELLS


def test_a_rehearsal_names_each_page_then_shows_it_as_the_station_would(
    materials: Any,
) -> None:
    panel, clock = Panel(), FakeTime()
    said: list[str] = []
    start = clock.now
    count = rehearsal.rehearse(
        panel,
        materials,
        hold_s=2.0,
        release_s=3.0,
        page_s=3.0,
        out=said.append,
        clock=clock.clock,
        sleep=clock.sleep,
    )
    every = rehearsal.scenes(materials, hold_s=2.0, release_s=3.0)
    assert count == len(every) == len(said)
    assert said[0].startswith(f"1/{count} Starting")
    assert panel.lit == [True]
    assert panel.closed == 0  # the caller closes it
    first = ui.render_rehearsal_card(every[0].name, every[0].where, 1, count)
    assert ImageChops.difference(panel.frames[0], first).getbbox() is None
    assert all(frame.size == Panel.size and frame.mode == "RGB" for frame in panel.frames)
    lengths = [rehearsal.timeline(scene, page_s=3.0)[1] for scene in every]
    assert clock.now - start == pytest.approx(count * rehearsal.CARD_S + sum(lengths))


# ------------------------------------------------------------------------ the command


def test_laserctl_rehearse_shows_every_page_and_closes_the_screen(tmp_path: Path) -> None:
    run = Run(tmp_path)
    assert run("--seconds", "1") == 0, run.errors
    every = rehearsal.scenes(run.config.materials, hold_s=2.0, release_s=3.0)
    assert run.built == 1
    assert run.panel.closed == 1
    assert len(run.panel.frames) > 2 * len(every)
    names = "\n".join(run.lines)
    for scene in every:
        assert scene.name in names
    assert "Nothing is sent to the laser" in run.lines[0]
    assert "blank and dark" in run.lines[-1]
    with doctor.hold_station_lock(run.config.run_dir):  # given back
        pass


def test_laserctl_rehearse_refuses_while_the_station_service_runs(tmp_path: Path) -> None:
    run = Run(tmp_path)
    with doctor.hold_station_lock(run.config.run_dir):
        assert run() == 1
    assert run.built == 0
    assert "holds its lock" in " ".join(run.errors)
    assert run.panel.frames == []


def test_laserctl_rehearse_without_a_screen_refuses(tmp_path: Path) -> None:
    run = Run(tmp_path, display_kind="none")
    assert run() == 1
    assert run.built == 0
    assert "no screen" in " ".join(run.errors)


def test_a_rehearsal_stopped_with_ctrl_c_still_closes_the_screen(tmp_path: Path) -> None:
    run = Run(tmp_path)
    real = run.time.sleep

    def sleep(seconds: float) -> None:
        if run.time.sleeps == 20:
            raise KeyboardInterrupt
        real(seconds)

    run.env.sleep = sleep
    assert run() == 130
    assert run.panel.closed == 1
    with doctor.hold_station_lock(run.config.run_dir):
        pass


def test_a_rehearsal_ended_by_sigterm_or_a_closed_session_closes_the_screen(
    tmp_path: Path,
) -> None:
    """``kill`` (SIGTERM) and a closed ssh session (SIGHUP) end it as Ctrl-C does, so no page,
    "LIFT" least of all, stays lit on the screen."""
    run = Run(tmp_path)
    real = run.time.sleep
    before = signal.getsignal(signal.SIGTERM)

    def sleep(seconds: float) -> None:
        if run.time.sleeps == 20:
            # Never raise SIGTERM at pytest itself: only once the rehearsal's handler is in.
            if signal.getsignal(signal.SIGTERM) == before:
                raise AssertionError("the rehearsal did not catch SIGTERM")
            signal.raise_signal(signal.SIGTERM)
        real(seconds)

    run.env.sleep = sleep
    assert run() == 130
    assert run.panel.closed == 1
    assert signal.getsignal(signal.SIGTERM) == before  # put back


def test_the_real_screen_comes_from_the_configuration_and_a_failure_is_one_sentence(
    tmp_path: Path,
) -> None:
    """Without a stand-in the Mini PiTFT is built from ``[display.st7789]``; the tests forbid
    real SPI, which is what a Pi with SPI off looks like."""
    run = Run(tmp_path)
    run.env.rehearsal_display = cli.CliEnv().rehearsal_display
    assert run() == 1
    assert len(run.errors) == 1
    assert "SPI" in run.errors[0]
    with doctor.hold_station_lock(run.config.run_dir):
        pass


@pytest.mark.parametrize("state", ["activating", "deactivating", "active", "reloading", "unknown"])
def test_laserctl_rehearse_refuses_unless_systemd_says_the_service_is_stopped(
    tmp_path: Path, state: str
) -> None:
    """Added 2026-11-18, after review. "activating" is also the 3 s gap before an automatic
    restart (Restart=always); each failed start of the service would run screenoff and pull
    the screen's backlight low under the rehearsal. "deactivating": screenoff has not run yet.
    A state that cannot be read is refused too."""
    run = Run(tmp_path)
    run.states = [state]
    assert run() == 1
    assert run.built == 0
    assert f'"{state}"' in " ".join(run.errors)
    assert "systemctl stop laser-station" in " ".join(run.errors)


@pytest.mark.parametrize("state", ["inactive", "failed", None])
def test_laserctl_rehearse_runs_when_nothing_will_start_the_service(
    tmp_path: Path, state: str | None
) -> None:
    """None: no systemctl on this machine (the dev PC); the lock is the guard there."""
    run = Run(tmp_path)
    run.states = [state]
    assert run("--seconds", "1") == 0, run.errors
    assert run.panel.closed == 1


def test_a_rehearsal_stops_when_the_service_is_started_meanwhile(tmp_path: Path) -> None:
    run = Run(tmp_path)
    run.states = ["inactive", "inactive", "inactive", "activating"]
    assert run("--seconds", "1") == 1
    assert run.panel.closed == 1
    assert '"activating"' in " ".join(run.errors)
    shown = [line for line in run.lines if "/" in line and "(" in line]
    assert len(shown) == 2  # the check before the first page, then one before each page


def test_the_parser_reads_the_page_time() -> None:
    parser = cli.build_parser()
    assert parser.parse_args(["rehearse"]).seconds == cli.REHEARSAL_PAGE_S
    assert parser.parse_args(["rehearse", "--seconds", "2.5"]).seconds == 2.5
    for bad in ("0.5", "31", "x"):
        with pytest.raises(SystemExit):
            parser.parse_args(["rehearse", "--seconds", bad])


def test_its_stale_time_is_the_station_s() -> None:
    from laserstation import stationd  # noqa: PLC0415  (loads the laser side, for this check)

    assert cli.REHEARSAL_STALE_S == stationd.STALE_AFTER_S
