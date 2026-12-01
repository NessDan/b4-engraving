"""The whole station, simulated, as real processes (station.md, "Whole station, simulated").

``stationd`` runs as a real process with a temporary configuration made from the shipped
example: simulated mode and temporary state, spool and run folders. Jobs and cancels are
written through ``Spool`` (as ``laser-web`` does), and everything a person does goes through
``laserctl``, also a real process. Nothing here touches USB: the simulated controller lives
inside ``stationd``.

The stories:

1. A spooled job is engraved: received, laser on, tap, wait, hold, started, done, in that
   order in the outbox; ``sim render`` matches the artwork; ``laserctl status`` tells the
   truth at every stage.
2. ``stationd`` is killed hard while engraving: on restart the job is INTERRUPTED, nothing
   resumes, the outbox records ``interrupted``, and the pedal is not live.
3. A spooled cancel before the laser is switched on.
4. A spooled job for an uncalibrated material waits while a local test job, armed with
   ``laserctl arm``, runs.
5. A second ``stationd`` refuses to start while the first holds the lock.
6. ``stationd`` exits with an error when its laser thread dies.

The times a person waits for are printed as ``TIMING`` lines (run with ``-s`` to see them).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

import numpy as np
import pytest
from PIL import Image

import laserstation
from laserstation.config import StationConfig, load_station_config
from laserstation.geometry import ProfileLimits, Region, parse_profile_svg, render_region
from laserstation.spool import Spool, SpoolEvent, SpoolJob

pytestmark = pytest.mark.slow

SRC = Path(laserstation.__file__).resolve().parents[1]
CONFIG_FOLDER = SRC.parent / "config"
WINDOWS = os.name == "nt"
LABEL = "WHOLE-STATION-LABEL"
WARMUP_S = 6.0
"""The gate's warm-up in the test's configuration: long enough to be seen, short to wait for."""
MIN_PREVIEW_WAIT_S = 2.6
"""The gate takes a hold only 2 s after the red dot started; a little more, to be sure."""
UP_BEFORE_WAIT_S = 0.8
"""The pedal monitor starts again when a job arms, and counts a press only after it has seen
the pedal up for 0.5 s (``up_before_s``): a tap sooner than that is ignored, by design."""
FRESH_WAIT_S = 6.5
"""The station counts the laser as switched on fresh only after it saw it absent for 5 s,
looking once a second. Nothing outside the process shows that count, so the test waits it out
from the moment the station said it was ready."""
FACE_W_MM, FACE_H_MM = 80.0, 61.0
FIELD_SIZE_MM = 125.0
SIM_PX_PER_MM = 8.0
"""``SimulatedLaser.RENDER_PX_PER_MM``: what ``sim render`` draws at."""
LOG_LINE = re.compile(r"(DEBUG|INFO|WARNING|ERROR|CRITICAL) [A-Za-z0-9_.]+: \S.*")
STATE_LINES = {
    "starting": "State: Starting up.",
    "laser_off": "State: Laser off.",
    "not_armed": "State: Laser on; the pedal is not live.",
    "armed": "State: Armed: the pedal is live.",
    "preview": "State: Red dot on.",
    "holding": "State: The pedal is being held: about to engrave.",
    "releasing": "State: The hold is done: lift your foot to engrave.",
    "marking": "State: Engraving.",
    "fault": "State: Fault.",
}

T = TypeVar("T")


# ------------------------------------------------------------------------- artwork


def letter_f(x: float, y: float, height: float) -> str:
    """A capital F, ``height`` mm tall, its top-left corner at (x, y) on the FACE. It has no
    symmetry, so a swapped or mirrored engraving cannot match it."""
    s, w = height / 5, height * 0.6
    points = [
        (x, y),
        (x + w, y),
        (x + w, y + s),
        (x + s, y + s),
        (x + s, y + 2 * s),
        (x + 0.8 * w, y + 2 * s),
        (x + 0.8 * w, y + 3 * s),
        (x + s, y + 3 * s),
        (x + s, y + height),
        (x, y + height),
    ]
    return "M" + " L".join(f"{px:g} {py:g}" for px, py in points) + " Z"


def profile_svg(path: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{FACE_W_MM:g}mm" height="{FACE_H_MM:g}mm" viewBox="0 0 {FACE_W_MM:g} '
        f'{FACE_H_MM:g}" data-engraving-profile="1"><path d="{path}"/></svg>\n'
    ).encode("ascii")


BIG_F = profile_svg(letter_f(28, 14, 30))
"""About 8 s of engraving in gold: long enough to ask laserctl during it, and to kill it."""
SMALL_F = profile_svg(letter_f(30, 15, 20))
"""About 3 s of engraving."""


# ------------------------------------------------------------------- the processes


class Service:
    """A real process whose output is read line by line, each line timed as it arrives."""

    def __init__(self, name: str, argv: list[str], env: dict[str, str]) -> None:
        self.name = name
        self.expected_running = True
        self._lines: list[tuple[float, str]] = []
        self._lock = threading.Lock()
        self.started_at = time.monotonic()
        self.process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
        )
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        stream = self.process.stdout
        assert stream is not None
        for line in stream:
            with self._lock:
                self._lines.append((time.monotonic(), line.rstrip("\r\n")))

    @property
    def lines(self) -> list[tuple[float, str]]:
        with self._lock:
            return list(self._lines)

    def text(self) -> str:
        return "\n".join(line for _, line in self.lines)

    def tail(self, count: int = 40) -> str:
        lines = [line for _, line in self.lines][-count:]
        code = self.process.poll()
        state = "running" if code is None else f"exited with {code}"
        return f"--- {self.name} ({state}), last {len(lines)} lines:\n" + "\n".join(lines)

    def find(self, pattern: str) -> float | None:
        """When the first line matching ``pattern`` arrived, or None."""
        compiled = re.compile(pattern)
        for at, line in self.lines:
            if compiled.search(line):
                return at
        return None

    def ask_to_stop(self) -> None:
        self.expected_running = False
        self.process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)

    def kill(self) -> None:
        self.expected_running = False
        self.process.kill()

    def wait_exit(self, timeout_s: float = 60.0) -> int:
        self.expected_running = False
        try:
            code = self.process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=30)
            pytest.fail(f"{self.name} did not exit within {timeout_s:g} s.\n{self.tail()}")
        self._reader.join(timeout=10)
        return code

    def close(self) -> None:
        self.expected_running = False
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.wait(timeout=30)
        finally:
            self._reader.join(timeout=10)
            if self.process.stdout is not None:
                self.process.stdout.close()


LAUNCHER = """
import os
import sys

from laserstation import laserloop, stationd

# Test-only hooks, switched on by environment variables that only test_station_whole.py
# sets. They live in the test's own launcher, so the production code has no back door.
die_when = os.environ.get("LASERSTATION_TEST_LASER_THREAD_DIES_WHEN")
if die_when:
    real_step = laserloop.LaserLoop.step

    def step_until_told_to_die(self):
        if os.path.exists(die_when):
            raise SystemExit("the test made the laser thread die")
        real_step(self)

    laserloop.LaserLoop.step = step_until_told_to_die

if os.environ.get("LASERSTATION_TEST_SAY_FIRST_MARK") == "1":
    real_transfer = stationd.SimulatedLaser.transfer
    said = []

    def transfer_and_watch(self, sim, action):
        result = real_transfer(self, sim, action)
        if not any(sim is known for known in said):
            marks = sim.emissions
            if marks:
                said.append(sim)
                sys.stdout.write(
                    f"INFO test.probe: The first mark began at {marks[0].start_time:.6f}.\\n"
                )
                sys.stdout.flush()
        return result

    stationd.SimulatedLaser.transfer = transfer_and_watch

sys.exit(stationd.main(sys.argv[1:]))
"""


def set_key(text: str, section: str, key: str, value: str) -> str:
    """The TOML text with one ``key = ...`` line of ``[section]`` replaced ("" = top level)."""
    lines = text.splitlines()
    current = ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            current = stripped.strip("[]")
        elif current == section and re.match(rf"{re.escape(key)}\s*=", stripped):
            lines[index] = f"{key} = {value}"
            return "\n".join(lines) + "\n"
    raise AssertionError(f"the example has no {key} in [{section}]")


def toml_path(path: Path) -> str:
    return json.dumps(str(path))


class World:
    """One temporary station: its configuration, its folders, its spool and its processes."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.services: list[Service] = []
        folders = {name: tmp_path / name for name in ("state", "spool", "run")}
        for folder in folders.values():
            folder.mkdir()
        text = (CONFIG_FOLDER / "station.example.toml").read_text(encoding="utf-8")
        text = set_key(text, "", "state_dir", toml_path(folders["state"]))
        text = set_key(text, "", "spool_dir", toml_path(folders["spool"]))
        text = set_key(text, "", "run_dir", toml_path(folders["run"]))
        text = set_key(text, "indicator", "kind", '"none"')  # no Pi lamp on a test machine
        text = set_key(text, "display", "png_path", toml_path(folders["run"] / "screen.png"))
        text = set_key(text, "gate", "warmup_s", repr(WARMUP_S))
        text = set_key(text, "materials.gold", "calibrated", "true")
        self.config_path = tmp_path / "station.toml"
        self.config_path.write_text(text, encoding="utf-8")
        self.config: StationConfig = load_station_config(self.config_path)
        self.spool = Spool(self.config.spool_dir)
        self.spool.ensure_layout()  # on the Pi, tmpfiles makes these

    # spool helpers

    def submit(self, job_id: str, *, material: str, svg: bytes, kind: str = "order") -> float:
        self.spool.write_job(
            SpoolJob(
                job_id=job_id,
                attempt=1,
                kind=kind,
                label=LABEL,
                order_ref="#1042",
                material=material,
                artwork_sha256=hashlib.sha256(svg).hexdigest(),
                artwork_svg=svg,
            )
        )
        return time.monotonic()

    def cancel(self, job_id: str) -> None:
        self.spool.write_cancel(job_id, 1)

    def events(self) -> list[SpoolEvent]:
        return self.spool.read_events(500)

    def event_types(self, job_id: str) -> list[str]:
        return [event.type for event in self.events() if event.job_id == job_id]

    # processes

    def env(self, **extra: str) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        env["PYTHONUNBUFFERED"] = "1"
        env["LASERSTATION_FORBID_USB"] = "1"
        env.pop("NOTIFY_SOCKET", None)
        env.pop("LASERSTATION_CONFIG", None)
        env.update(extra)
        return env

    def start_stationd(self, *, launcher: bool = False, **extra_env: str) -> Service:
        if launcher:
            argv = [sys.executable, "-c", LAUNCHER, "--config", str(self.config_path)]
        else:
            argv = [sys.executable, "-m", "laserstation.stationd"]
            argv += ["--config", str(self.config_path)]
        number = sum(service.name.startswith("stationd") for service in self.services) + 1
        service = Service(f"stationd #{number}", argv, self.env(**extra_env))
        self.services.append(service)
        return service

    def laserctl(self, *args: str, expect: int = 0) -> list[str]:
        """Run laserctl as a person would; its standard output, line by line."""
        argv = [sys.executable, "-m", "laserstation.cli", "--config", str(self.config_path)]
        result = subprocess.run(
            [*argv, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env(),
            timeout=120,
            check=False,
        )
        assert result.returncode == expect, (
            f"laserctl {' '.join(args)} exited with {result.returncode}, not {expect}.\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}\n{self.explain()}"
        )
        assert "Traceback" not in result.stdout + result.stderr, result.stderr
        return result.stdout.splitlines()

    def close(self) -> None:
        for service in self.services:
            service.close()

    # the station's status

    def status(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.config.status_path.read_text(encoding="ascii"))
        except (FileNotFoundError, PermissionError, ValueError):
            return None

    def explain(self) -> str:
        parts = [service.tail() for service in self.services]
        parts.append(f"--- status.json: {self.status()}")
        parts.append(f"--- outbox events: {[(e.job_id, e.type) for e in self.events()]}")
        return "\n".join(parts)

    def wait_until(
        self,
        what: str,
        condition: Callable[[], T | None],
        timeout_s: float = 60.0,
        every_s: float = 0.02,
    ) -> T:
        """Poll ``condition`` until it gives something true; fail with every process's
        output if a service dies or the time runs out."""
        deadline = time.monotonic() + timeout_s
        while True:
            value = condition()
            if value:
                return value
            for service in self.services:
                if service.expected_running and service.process.poll() is not None:
                    pytest.fail(
                        f"{service.name} exited while waiting for {what}.\n{self.explain()}"
                    )
            refused = [e for e in self.events() if e.type in ("failed", "rejected")]
            if refused:  # no story here expects one: stop at once and say why
                why = "; ".join(f"{e.job_id} {e.type}: {e.detail}" for e in refused)
                pytest.fail(f"While waiting for {what}, the station said {why}\n{self.explain()}")
            if time.monotonic() > deadline:
                pytest.fail(f"{what} did not happen within {timeout_s:g} s.\n{self.explain()}")
            time.sleep(every_s)

    def wait_status(
        self, what: str, condition: Callable[[dict[str, Any]], bool], timeout_s: float = 60.0
    ) -> dict[str, Any]:
        def check() -> dict[str, Any] | None:
            status = self.status()
            return status if status is not None and condition(status) else None

        return self.wait_until(what, check, timeout_s)

    def wait_line(self, service: Service, pattern: str, timeout_s: float = 60.0) -> float:
        return self.wait_until(
            f"{service.name} to say {pattern!r}", lambda: service.find(pattern), timeout_s
        )

    def wait_ready(self, service: Service) -> float:
        """The station is up (both loops running) and has shown the laser off."""
        ready_at = self.wait_line(service, r"The station is ready\.")
        self.wait_status("the station to show the laser off", lambda s: s["mode"] == "laser_off")
        return ready_at

    def wait_until_fresh(self, ready_at: float) -> None:
        """See FRESH_WAIT_S: the one wait here that cannot be a polled condition."""
        time.sleep(max(0.0, ready_at + FRESH_WAIT_S - time.monotonic()))


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    place = None
    try:
        place = World(tmp_path)
        yield place
    finally:
        if place is not None:
            place.close()  # kills every process still running


# --------------------------------------------------------------------- helpers


def job_line(job: dict[str, Any] | None) -> str | None:
    if job is None:
        return None
    keys = ("attempt", "state", "kind", "source", "material")
    parts = ", ".join(f"{key} {job[key]}" for key in keys)
    return f"Current job: {job['job_id']} ({parts})."


def status_says(world: World, mode: str) -> list[str]:
    """Run ``laserctl status`` while watching status.json, and check that what it printed is
    what the station was showing during the call: its state, its sentence and its job."""
    seen: list[dict[str, Any]] = []
    done = threading.Event()

    def watch() -> None:
        while not done.is_set():
            status = world.status()
            if status is not None:
                seen.append(status)
            done.wait(0.02)

    before = world.status()
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        lines = world.laserctl("status")
    finally:
        done.set()
        watcher.join(5)
    after = world.status()
    shown = [status for status in (before, *seen, after) if status is not None]
    report = "laserctl status said:\n" + "\n".join(lines) + f"\nThe station showed: {shown}"
    assert shown, report
    assert {status["mode"] for status in shown} == {mode}, report
    assert STATE_LINES[mode] in lines, report
    assert "The station service is not running." not in lines, report
    said = [line.removeprefix("The station says: ") for line in lines if "station says" in line]
    assert len(said) == 1, report
    assert said[0] in {status["message"] for status in shown}, report
    jobs = [line for line in lines if line.startswith("Current job:")]
    expected_jobs = {job_line(status["job"]) for status in shown}
    assert (jobs[0] if jobs else None) in expected_jobs, report
    return lines


class ModeRecorder:
    """Records each change of the station's mode in status.json, on a thread of its own."""

    def __init__(self, world: World) -> None:
        self._world = world
        self.modes: list[str] = []
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._done.is_set():
            self._look()
            self._done.wait(0.01)

    def _look(self) -> bool:
        status = self._world.status()
        if status is None:
            return False  # being replaced this instant
        if not self.modes or self.modes[-1] != status["mode"]:
            self.modes.append(status["mode"])
        return True

    def stop(self) -> list[str]:
        """Stop watching, after one last look, so the mode the caller just saw is in."""
        self._done.set()
        self._thread.join(5)
        for _ in range(100):
            if self._look():
                break
            time.sleep(0.01)
        return self.modes


def timing(name: str, seconds: float) -> None:
    print(f"TIMING {name}: {seconds * 1000:.0f} ms")


def power_on_and_arm(world: World, ready_at: float) -> dict[str, Any]:
    """Switch the simulated laser on with a job waiting: the physical act that arms it."""
    world.wait_until_fresh(ready_at)
    assert world.laserctl("sim", "power", "on") == ["The simulated laser is switched on."]
    return world.wait_status("the job to arm", lambda s: s["mode"] == "armed", 30)


def tap_wait_and_hold(world: World, armed_at: float) -> ModeRecorder:
    """Tap for the red dot, wait as the gate asks, then hold the pedal and lift it to
    engrave: ``sim hold`` presses for the hold and half a second, then releases, and since
    the owner's decision of 2026-11-16 that release is what engraves. ``armed_at`` is when
    the test first saw the job armed."""
    time.sleep(max(0.0, armed_at + UP_BEFORE_WAIT_S - time.monotonic()))
    assert world.laserctl("sim", "tap") == ["The simulated pedal was tapped."]
    world.wait_status("the red dot", lambda s: s["mode"] == "preview", 30)
    shown_at = time.monotonic()
    status_says(world, "preview")
    world.wait_status(
        "the warm-up to end", lambda s: s["mode"] == "preview" and not s["warming_up"], 30
    )
    time.sleep(max(0.0, shown_at + MIN_PREVIEW_WAIT_S - time.monotonic()))
    recorder = ModeRecorder(world)
    said = world.laserctl("sim", "hold")
    assert said[0] == "The simulated pedal is pressed for 2.5 s and then released.", said
    assert "that release engraves" in said[-1], said
    return recorder


def jobs_listed(world: World) -> dict[str, str]:
    """``laserctl jobs``: each job's line, by job id."""
    lines = world.laserctl("jobs")
    return {line.split(" ", 1)[0]: line for line in lines if " attempt " in line}


def engraved_on_face(png: Path) -> np.ndarray:
    """What ``sim render`` drew, read back onto the FACE at the same scale.

    Worked out from the documents, not from the station's code, so a swapped or mirrored
    engraving shows: the jig (centre 0, rotation 0) puts FACE (x, y) at FIELD
    (x - 40, 30.5 - y), the face's top edge farthest from the operator (model.py); with
    ``swap_xy`` the first position word carries FIELD y (lmc.md, "Coordinates"); and the
    simulator draws the first word as the column and the second as the row (simlmc.render).
    """
    picture = np.asarray(Image.open(png).convert("RGB")).astype(int)
    marked = picture.max(axis=2) < 128
    size = marked.shape[0]
    xs = (np.arange(round(FACE_W_MM * SIM_PX_PER_MM)) + 0.5) / SIM_PX_PER_MM
    ys = (np.arange(round(FACE_H_MM * SIM_PX_PER_MM)) + 0.5) / SIM_PX_PER_MM
    face_x, face_y = np.meshgrid(xs, ys)
    units = 65536 / FIELD_SIZE_MM
    first = np.round(0x8000 + (FACE_H_MM / 2 - face_y) * units).astype(np.int64)
    second = np.round(0x8000 + (face_x - FACE_W_MM / 2) * units).astype(np.int64)
    column = np.clip(first * size // 0x10000, 0, size - 1)
    row = np.clip(second * size // 0x10000, 0, size - 1)
    return marked[row, column]


def artwork_on_face(svg: bytes) -> np.ndarray:
    """The geometry package's own drawing of the artwork, at the same scale."""
    limits = ProfileLimits(
        face_width_mm=FACE_W_MM, face_height_mm=FACE_H_MM, engrave_window_mm=(2, 9, 78, 52)
    )
    region = Region.from_artwork(parse_profile_svg(svg, limits))
    return np.asarray(render_region(region, SIM_PX_PER_MM, (FACE_W_MM, FACE_H_MM))) > 0


def iou(a: np.ndarray, b: np.ndarray) -> float:
    return np.count_nonzero(a & b) / max(1, np.count_nonzero(a | b))


def red_pixels(png: Path) -> int:
    """Marks the simulator drew in red: made with the oscillator off."""
    picture = np.asarray(Image.open(png).convert("RGB")).astype(int)
    red = (picture[..., 0] > 200) & (picture[..., 1] < 80) & (picture[..., 2] < 80)
    return int(np.count_nonzero(red))


def assert_clean_logs(*services: Service) -> None:
    """One line per record; never the token or the contents of a job."""
    for service in services:
        for _, line in service.lines:
            assert LOG_LINE.fullmatch(line), f"{service.name} wrote: {line}"
            assert LABEL not in line, f"{service.name} logged a job's label"
            assert "<svg" not in line, f"{service.name} logged a job's artwork"


# ------------------------------------------------------------------------ 1. engraved


def test_a_spooled_job_is_engraved_with_the_pedal(world: World) -> None:
    stationd = world.start_stationd()
    ready_at = world.wait_ready(stationd)
    timing("service start to READY", ready_at - stationd.started_at)
    lines = status_says(world, "laser_off")
    assert "The station says: Nothing to engrave." in lines

    submitted_at = world.submit("j_whole", material="gold", svg=BIG_F)
    load = "Load a Gold anodized blank, then switch the laser on."
    shown = world.wait_status("the station to ask for the blank", lambda s: s["message"] == load)
    shown_at = time.monotonic()
    timing("spooled job to 'load the blank'", shown_at - submitted_at)
    assert shown["job"] == {
        "job_id": "j_whole",
        "attempt": 1,
        "state": "ready",
        "material": "gold",
        "kind": "order",
        "source": "backend",
    }
    lines = status_says(world, "laser_off")
    assert "In the job database: 1 job is waiting." in lines
    world.wait_until("the outbox to hold 'received'", lambda: world.event_types("j_whole"))
    assert world.event_types("j_whole") == ["received"]

    armed = power_on_and_arm(world, ready_at)
    armed_at = time.monotonic()
    assert armed["warming_up"] is True
    assert armed["message"].startswith("Warming up: wait ")
    assert armed["laser_connected"] is True
    status_says(world, "armed")

    recorder = tap_wait_and_hold(world, armed_at)
    world.wait_status("the engraving", lambda s: s["mode"] == "marking", 30)
    lines = status_says(world, "marking")
    assert any(line.startswith("Engraving progress: ") for line in lines), lines
    finished = world.wait_status(
        "the engraving to finish", lambda s: s["last_outcome"] == "done", 120
    )
    modes = recorder.stop()
    assert finished["message"] == "Done. Switch the laser off and take the part out."
    assert finished["mode"] == "not_armed"
    status_says(world, "not_armed")
    shown = ("preview", "holding", "releasing", "marking", "not_armed")
    seen = [mode for mode in modes if mode in shown]
    assert seen == list(shown), modes

    world.wait_until("the outbox to hold 'done'", lambda: "done" in world.event_types("j_whole"))
    assert world.event_types("j_whole") == ["received", "started", "done"]
    assert jobs_listed(world)["j_whole"].startswith("j_whole attempt 1: done, order")

    picture = world.tmp / "marked.png"
    said = world.laserctl("sim", "render", str(picture))
    assert said[-1].endswith(f"Saved as {picture}."), said
    marked, artwork = engraved_on_face(picture), artwork_on_face(BIG_F)
    overlap = iou(marked, artwork)
    print(f"IOU of sim render and artwork: {overlap:.3f}")
    assert overlap >= 0.9, f"the engraving does not match the artwork: IoU {overlap:.3f}"
    assert iou(marked, artwork[:, ::-1]) < 0.5  # a mirrored engraving would not pass
    assert red_pixels(picture) == 0

    hold_started = stationd.find(r"Laser loop: hold_started\.")
    recorded = stationd.find(r"Job j_whole attempt 1 may be marked: yes\.")
    hold = stationd.find(r"Laser loop: hold\. ")
    started = stationd.find(r"Laser loop: engrave_started\.")
    assert None not in (hold_started, recorded, hold, started), stationd.tail()
    assert hold_started < recorded < hold < started  # the record is on disk before the HOLD
    timing("journal write inside the hold (hold began to on disk)", recorded - hold_started)
    timing("hold complete to engraving started (log lines)", started - hold)

    assert world.laserctl("sim", "power", "off") == ["The simulated laser is switched off."]
    world.wait_status("the laser off", lambda s: s["mode"] == "laser_off", 30)
    lines = status_says(world, "laser_off")
    assert "The station says: Nothing to engrave." in lines

    stationd.ask_to_stop()
    assert stationd.wait_exit() == 0, world.explain()
    assert world.status() is None  # removed on a clean stop
    assert_clean_logs(stationd)


# --------------------------------------------------------------------- 2. killed


def test_a_station_killed_while_engraving_resumes_nothing(world: World) -> None:
    """``stationd`` is killed hard in the middle of an engraving, then started again."""
    world.submit("j_kill", material="gold", svg=BIG_F)
    stationd = world.start_stationd(launcher=True, LASERSTATION_TEST_SAY_FIRST_MARK="1")
    ready_at = world.wait_ready(stationd)
    world.wait_status("the job to be ready", lambda s: (s["job"] or {}).get("state") == "ready")
    power_on_and_arm(world, ready_at)
    tap_wait_and_hold(world, time.monotonic()).stop()

    first = world.wait_line(stationd, r"test\.probe: The first mark began at ", 30)
    hold = stationd.find(r"Laser loop: hold\. ")
    assert hold is not None
    began = float(re.search(r"began at ([0-9.]+)\.", stationd.text()).group(1))  # type: ignore[union-attr]
    timing("hold complete to the first mark in the simulator", began - hold)
    assert first >= began  # both clocks are the machine's monotonic clock
    world.wait_until(
        "the outbox to hold 'started'", lambda: "started" in world.event_types("j_kill"), 30
    )
    assert world.status()["mode"] == "marking"  # type: ignore[index]

    stationd.kill()  # hard: no exit sequence, no clean-up
    stationd.wait_exit()

    lines = world.laserctl("status")
    assert "The station service is not running." in lines, lines
    assert any(line.startswith("The last status it wrote is ") for line in lines), lines
    assert STATE_LINES["marking"] in lines, lines
    assert jobs_listed(world)["j_kill"].startswith("j_kill attempt 1: marking"), world.explain()

    again = world.start_stationd()
    ready_again = world.wait_ready(again)
    world.wait_line(again, r"After the restart job j_kill is interrupted\.")
    line = jobs_listed(world)["j_kill"]
    assert line.startswith("j_kill attempt 1: interrupted, order"), line
    assert line.endswith("The station restarted while this job was being engraved."), line
    world.wait_until(
        "the outbox to hold 'interrupted'",
        lambda: "interrupted" in world.event_types("j_kill"),
    )
    assert world.event_types("j_kill") == ["received", "started", "interrupted"]
    status = world.status()
    assert status is not None
    assert (status["job"], status["queue_length"]) == (None, 0)
    status_says(world, "laser_off")

    world.wait_until_fresh(ready_again)
    world.laserctl("sim", "power", "on")
    on = world.wait_status("the laser on", lambda s: s["laser_connected"], 30)
    assert on["mode"] == "not_armed", on
    assert on["problem"] == "job_interrupted", on
    assert on["message"] == (
        "The engraving did not finish. Switch the laser off and look at the blank."
    )
    lines = status_says(world, "not_armed")
    assert any(line.startswith("Problem 3: ") for line in lines), lines
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        status = world.status()
        assert status is None or status["mode"] == "not_armed", status
        time.sleep(0.05)
    picture = world.tmp / "after-restart.png"
    world.laserctl("sim", "render", str(picture))
    assert not engraved_on_face(picture).any()
    assert world.event_types("j_kill") == ["received", "started", "interrupted"]

    world.laserctl("sim", "power", "off")
    off = world.wait_status("the laser off", lambda s: s["mode"] == "laser_off", 30)
    assert off["problem"] is None
    again.ask_to_stop()
    assert again.wait_exit() == 0, world.explain()
    assert_clean_logs(again)


# --------------------------------------------------------------------- 3. cancelled


def test_a_spooled_cancel_before_the_laser_is_switched_on(world: World) -> None:
    world.submit("j_cancel", material="gold", svg=SMALL_F)
    stationd = world.start_stationd()
    ready_at = world.wait_ready(stationd)
    load = "Load a Gold anodized blank, then switch the laser on."
    world.wait_status("the station to ask for the blank", lambda s: s["message"] == load)

    world.cancel("j_cancel")
    world.wait_until(
        "the outbox to hold 'cancelled'",
        lambda: "cancelled" in world.event_types("j_cancel"),
        90,
    )
    assert world.event_types("j_cancel") == ["received", "cancelled"]
    line = jobs_listed(world)["j_cancel"]
    assert line.startswith("j_cancel attempt 1: cancelled, order"), line
    assert line.endswith("Cancelled by the owner."), line
    world.wait_status("the job gone from the status", lambda s: s["job"] is None)
    lines = status_says(world, "laser_off")
    assert "The station says: Nothing to engrave." in lines
    assert "In the job database: No job is waiting." in lines

    world.wait_until_fresh(ready_at)
    world.laserctl("sim", "power", "on")
    on = world.wait_status("the laser on", lambda s: s["laser_connected"], 30)
    assert on["mode"] == "not_armed", on
    assert on["message"] == "Nothing to engrave. Switch the laser off."
    status_says(world, "not_armed")

    stationd.ask_to_stop()
    assert stationd.wait_exit() == 0, world.explain()
    assert_clean_logs(stationd)


# ------------------------------------------------- 4. test job, arm


def test_a_local_test_job_armed_by_laserctl_runs(
    world: World,
) -> None:
    stationd = world.start_stationd()
    world.wait_ready(stationd)

    world.laserctl("sim", "power", "on")
    world.wait_status("the laser on", lambda s: s["laser_connected"], 30)
    artwork = world.tmp / "seam.svg"
    artwork.write_bytes(SMALL_F)
    added = world.laserctl(
        "enqueue", "--svg", str(artwork), "--material", "steel", "--label", "SEAM-STEEL"
    )
    local_id = re.search(r"Added local job (local-[0-9a-f-]+):", added[0]).group(1)  # type: ignore[union-attr]
    ready = world.wait_status(
        "the test job to be ready",
        lambda s: (s["job"] or {}).get("job_id") == local_id and s["job"]["state"] == "ready",
    )
    assert ready["mode"] == "not_armed"
    status_says(world, "not_armed")

    said = world.laserctl("arm")
    assert said == ["The waiting job was offered to the pedal; the status shows if it armed."]
    world.wait_status("the test job to arm", lambda s: s["mode"] == "armed", 30)
    armed_at = time.monotonic()
    status_says(world, "armed")
    recorder = tap_wait_and_hold(world, armed_at)
    world.wait_status("the test job to finish", lambda s: s["last_outcome"] == "done", 120)
    assert "marking" in recorder.stop()

    listed = jobs_listed(world)
    assert listed[local_id].startswith(f"{local_id} attempt 1: done, local test job"), listed
    assert all(event.job_id != local_id for event in world.events())

    stationd.ask_to_stop()
    assert stationd.wait_exit() == 0, world.explain()
    assert_clean_logs(stationd)


# --------------------------------------------------------------------- 5. the lock


def test_a_second_station_refuses_to_start(world: World) -> None:
    first = world.start_stationd()
    world.wait_ready(first)

    second = world.start_stationd()
    code = second.wait_exit()

    assert code == 3, world.explain()  # stationd.LOCKED_EXIT
    assert "Another copy of the station is already running." in second.text()
    assert first.process.poll() is None, world.explain()
    assert world.status() is not None  # the second copy left the first one's status alone
    status_says(world, "laser_off")
    first.ask_to_stop()
    assert first.wait_exit() == 0, world.explain()


# --------------------------------------------------------- 6. the laser thread dies


def test_the_station_exits_with_an_error_when_its_laser_thread_dies(world: World) -> None:
    trigger = world.tmp / "laser-thread-dies-now"
    stationd = world.start_stationd(
        launcher=True, LASERSTATION_TEST_LASER_THREAD_DIES_WHEN=str(trigger)
    )
    world.wait_ready(stationd)
    world.laserctl("sim", "power", "on")
    world.wait_status("the laser on", lambda s: s["laser_connected"], 30)

    stationd.expected_running = False
    trigger.write_text("now\n", encoding="ascii")
    code = stationd.wait_exit(30)

    assert code == 1, world.explain()  # stationd.FAILED_EXIT: systemd runs safeoff, restarts
    text = stationd.text()
    assert "The laser thread has stopped. The laser is stopped and the station exits." in text
    assert "Laser loop: stopped." in text  # the laser loop ran its exit sequence first
    assert world.status() is None

    restarted = world.start_stationd()  # the lock was let go: systemd's restart can run
    world.wait_ready(restarted)
    restarted.ask_to_stop()
    assert restarted.wait_exit() == 0, world.explain()
