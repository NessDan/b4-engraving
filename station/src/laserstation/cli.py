"""``laserctl``: what the station is doing, test jobs, and the commissioning tools.

``python -m laserstation.cli`` (installed as ``laserctl``; on the Pi the ``deploy/laserctl``
wrapper runs it as the station's user). The contract is ``station.md`` ("laserctl") with
``station-addendum.md`` sections 1, 6 and 9.

laserctl talks to the running station only through the journal (``JobStore``: local jobs and
local commands), the answers in ``run_dir/answers`` (``laserstation.commands``) and
``run_dir/status.json``. It never opens the journal when the file is not there, so it can
never make a new, empty one. Whether the station service runs is read from its lock
(``tools.doctor.station_lock_held``).

Nothing here can start the laser. ``arm`` only asks the station to offer the waiting job to
the pedal gate; the pedal does the rest. ``render`` runs a job's bytes on a simulated
controller in this process, through ``SafeLink`` and the pedal ``Gate`` with a simulated foot,
and touches neither the journal nor a real controller. ``rehearse`` only draws pictures on
the station's screen (``ui.rehearsal``), holding the station's lock so the service cannot run
meanwhile. The doctor commands are in ``tools/doctor.py``.

Every command prints plain sentences, exits 0 when it did what was asked and 1 when it did
not (2 for a command line it cannot read), and never prints a token.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import math
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from laserstation.commands import (
    MAX_SCREEN_TEST_S,
    NOT_SIMULATED,
    Arm,
    CancelAllWaiting,
    CancelJob,
    Command,
    CommandAnswer,
    ScreenTest,
    SimHold,
    SimPower,
    SimRender,
    SimTap,
    discard_answer,
    send_command,
    wait_for_answer,
)
from laserstation.config import (
    DEFAULT_STATION_CONFIG,
    SIMULATED_IDLE_INPUT_WORD,
    SIMULATED_PEDAL_BIT,
    SIMULATED_PEDAL_PRESSED_LEVEL,
    StationConfig,
    load_station_config,
)
from laserstation.errors import StationError
from laserstation.geometry.profile import ProfileLimits, parse_profile_svg
from laserstation.geometry.transform import FaceToField
from laserstation.interlock import (
    Attached,
    EngraveFinished,
    EngraveRefused,
    EngraveStarted,
    Gate,
    GateState,
    JournalReady,
    Offer,
    Pedal,
    PedalConfig,
    PedalMonitor,
    PreviewStatus,
    Report,
    RequestJournal,
    StartEngrave,
    StartPreview,
    StopLink,
    Tick,
    level_of,
)
from laserstation.jobs.planner import DARK_TRIAL_MAX_DOSE_J_MM2
from laserstation.jobs.store import WRITE_WAIT_S, JobStore
from laserstation.jobs.testgrid import (
    AXIS_NAMES,
    CROSS_ANGLE_DEG,
    MIN_CELL_MM,
    MIN_GAP_MM,
    GridAxis,
    GridSpec,
    grid_artwork,
    grid_spec_to_json,
    make_test_grid,
)
from laserstation.jobs.worker import Prepared, prepare_job
from laserstation.lmc.link import SafeLink, StartRefused
from laserstation.lmc.simlmc import SimClock, SimEmission, SimLmc, SimOptions
from laserstation.model import (
    Activity,
    FieldCalibration,
    Job,
    JobState,
    PassSpec,
    Point,
    Problem,
)
from laserstation.station import MAX_COMMAND_AGE_S, check_prepared, job_profile
from laserstation.tools import doctor
from laserstation.ui.problems import PROBLEMS

if TYPE_CHECKING:
    from PIL.Image import Image

CONFIG_ENV = "LASERSTATION_CONFIG"
ANSWER_TIMEOUT_S = 5.0
COMMAND_WRITE_WAIT_S = 2.0
"""How long writing a local command may wait for another writer to the journal, in all, from
opening it to the command's row: a command is written within about this long of being asked
for, or not at all. Added 2026-11-18, after review: the store's own 30 s would let ``laserctl
arm`` make the pedal live long after it was asked for (AGENTS.md rule 1, "in that moment")."""
STALE_STATUS_S = 15.0
"""The station writes its status every 5 s; older than this, laserctl says how old it is."""
MAX_SVG_BYTES = 10_000_000
MAX_LABEL_CHARS = 80
"""As the device API allows for a job's label."""
SCREEN_TEST_DEFAULT_S = 60
REHEARSAL_PAGE_S = 4.0
"""How long ``rehearse`` shows each page unless ``--seconds`` says otherwise."""
REHEARSAL_STALE_S = 15.0
"""As the station's screen (``stationd.STALE_AFTER_S``): should the rehearsal hang, the panel
switches its backlight off by itself after this long without a new frame."""
STATION_SERVICE = "laser-station"
SERVICE_STOPPED = frozenset({"inactive", "failed"})
"""The station service's systemd states in which nothing will start it by itself: ``rehearse``
runs only then. "activating" covers the 3 s gap before an automatic restart
(``Restart=always``, ``RestartSec=3``), and "deactivating" the stop before ``screenoff`` has
run; each failed start would run ``screenoff`` and pull the screen's backlight low."""

MARK_RGB = (0, 0, 0)
FACE_RGB = (150, 150, 150)
WINDOW_RGB = (40, 90, 220)
TEXT_RGB = (90, 90, 90)
PX_PER_MM = 10
MARK_WIDTH_PX = 2
"""Marks are drawn 0.2 mm wide. Hatch lines 0.04 mm apart drawn 1 pixel wide leave rows of
pixels that no line happens to cross, which look like seams the marks do not have."""
MARGIN_MM = 8.0

WAITING = (JobState.QUEUED, JobState.READY, JobState.PREVIEWING)
UNFINISHED = (*WAITING, JobState.MARKING)

_MODES = {
    "starting": "Starting up.",
    "not_commissioned": "Not set up for this laser yet.",
    "laser_off": "Laser off.",
    "not_armed": "Laser on; the pedal is not live.",
    "armed": "Armed: the pedal is live.",
    "preview": "Red dot on.",
    "holding": "The pedal is being held: about to engrave.",
    "releasing": "The hold is done: lift your foot to engrave.",
    "marking": "Engraving.",
    "fault": "Fault.",
}
_FAILED_REPORTS = frozenset(
    {
        "hold_ignored",
        "hold_cancelled",
        "start_refused",
        "fault",
        "interrupted",
        "arm_expired",
        "arm_window_closed",
        "withdrawn",
        "offer_refused",
    }
)

_log = logging.getLogger(__name__)


def _stdout(line: str) -> None:
    print(line, flush=True)


def _stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _run_safeoff(argv: list[str]) -> int:
    """``python -m laserstation.safeoff`` with this Python, as systemd runs it."""
    return subprocess.run(
        [sys.executable, "-m", "laserstation.safeoff", *argv], check=False
    ).returncode


def _service_state() -> str | None:
    """systemd's ``ActiveState`` of the station service; None where there is no systemctl
    (the dev PC), "unknown" where it cannot be read."""
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return None
    try:
        done = subprocess.run(
            [systemctl, "show", "--property=ActiveState", "--value", STATION_SERVICE],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    state = done.stdout.strip()
    return state if done.returncode == 0 and state else "unknown"


def _rehearsal_display(config: StationConfig) -> Any:
    """The configured screen, for ``rehearse``, and nothing else: no buttons, no lamps, no
    laser. A screen that cannot be used is one sentence (``ConfigError``)."""
    from laserstation.ui.display import (  # noqa: PLC0415  (loads Pillow)
        FramebufferDisplay,
        PngFileDisplay,
        St7789Display,
    )

    settings = config.display
    if settings.kind == "st7789":
        return St7789Display(**asdict(settings.st7789), stale_after_s=REHEARSAL_STALE_S)
    if settings.kind == "framebuffer":
        return FramebufferDisplay(settings.framebuffer_device)
    return PngFileDisplay(settings.png_path)


@dataclass
class CliEnv:
    """What laserctl takes from the world, so that tests can stand in for it."""

    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    out: Callable[[str], None] = _stdout
    err: Callable[[str], None] = _stderr
    wall: Callable[[], datetime] = _utc_now
    answer_timeout_s: float = ANSWER_TIMEOUT_S
    run_safeoff: Callable[[list[str]], int] = _run_safeoff
    doctor: doctor.DoctorEnv | None = None
    rehearsal_display: Callable[[StationConfig], Any] = _rehearsal_display
    service_state: Callable[[], str | None] = _service_state
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


def config_path(option: str | None, environ: Mapping[str, str]) -> str:
    """``--config``, else ``LASERSTATION_CONFIG``, else ``/etc/laser-station/station.toml``."""
    return option or environ.get(CONFIG_ENV) or DEFAULT_STATION_CONFIG


# --------------------------------------------------------------------------- the parser


def _number(low: float, high: float, *, above: bool = False) -> Callable[[str], float]:
    def read(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            value = math.nan
        inside = (value > low if above else value >= low) and value <= high
        if not (math.isfinite(value) and inside):
            first = f"above {low:g}" if above else f"from {low:g}"
            raise argparse.ArgumentTypeError(f"must be a number {first} to {high:g}")
        return value

    return read


def _point_mm(text: str) -> tuple[float, float]:
    """An x,y pair of millimetres on the face, each a finite number from 0."""
    numbers = []
    for part in text.split(","):
        try:
            numbers.append(float(part))
        except ValueError:
            numbers.append(math.nan)
    if len(numbers) != 2 or not all(math.isfinite(n) and n >= 0 for n in numbers):
        raise argparse.ArgumentTypeError("must be x,y in mm, two numbers from 0, such as 6,12")
    return numbers[0], numbers[1]


def _whole(low: int, high: int) -> Callable[[str], int]:
    def read(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            value = low - 1
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be a whole number from {low} to {high}")
        return value

    return read


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="laserctl",
        description="The engraving station: status, test jobs and commissioning tools.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help=f"the station's configuration (default: ${CONFIG_ENV}, else {DEFAULT_STATION_CONFIG})",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    status = sub.add_parser("status", help="what the station is doing and wants")
    status.add_argument("--json", action="store_true", help="print the status file as it is")
    jobs = sub.add_parser("jobs", help="list the jobs, oldest first")
    jobs.add_argument("--limit", type=_whole(1, 100_000), default=30)
    job = sub.add_parser("job", help="one job with its events")
    job.add_argument("job_id")
    job.add_argument("--attempt", type=_whole(1, 9999), default=None)
    audit = sub.add_parser("audit", help="the last safety records")
    audit.add_argument("-n", type=_whole(1, 20_000), default=20)
    cancel = sub.add_parser("cancel", help="cancel a job that has not started")
    cancel.add_argument("job_id", nargs="?", default=None)
    cancel.add_argument("--attempt", type=_whole(1, 9999), default=None)
    cancel.add_argument("--all-waiting", action="store_true")
    sub.add_parser("arm", help="offer the waiting job to the pedal (test days)")
    normalize = sub.add_parser("normalize", help="convert a rich SVG to the engraving profile")
    normalize.add_argument("input")
    normalize.add_argument("output")

    enqueue = sub.add_parser("enqueue", help="add a local job")
    enqueue.add_argument("--svg", required=True)
    enqueue.add_argument("--material", required=True)
    enqueue.add_argument("--label", required=True)
    enqueue.add_argument("--normalize", action="store_true")

    grid = sub.add_parser("testgrid", help="add a local test-grid job")
    grid.add_argument("--material", required=True)
    grid.add_argument("--grid-id", required=True)
    grid.add_argument("--rows", required=True, help="NAME=v1,v2,... for example power_pct=20,30")
    grid.add_argument("--columns", required=True, help="NAME=v1,v2,...")
    for option in ("--power-pct", "--speed-mm-s", "--frequency-khz", "--line-spacing-mm"):
        grid.add_argument(option, type=_number(0, 1e9, above=True), default=None)
    grid.add_argument(
        "--cell-mm",
        type=_number(0, 1e9, above=True),
        default=None,
        help=f"the side of each square cell (default {GridSpec.cell_mm:g}, at least "
        f"{MIN_CELL_MM:g})",
    )
    grid.add_argument(
        "--gap-mm",
        type=_number(0, 1e9, above=True),
        default=None,
        help=f"the space between cells (default {GridSpec.gap_mm:g}, at least {MIN_GAP_MM:g})",
    )
    grid.add_argument(
        "--origin-mm",
        type=_point_mm,
        default=None,
        help="where the first cell's top-left corner sits on the face, x,y in mm (default "
        f"{GridSpec.origin_face_mm[0]:g},{GridSpec.origin_face_mm[1]:g}), to put several grids "
        "side by side on one part",
    )
    grid.add_argument("--label", default=None)
    grid.add_argument(
        "--dark-trial",
        action="store_true",
        help="the dark-mark trial on gold (research grid D): two crossed passes per cell, "
        f"and for this job only a dose cap of {DARK_TRIAL_MAX_DOSE_J_MM2:g} J/mm2 per pass. "
        "Extraction on",
    )

    render = sub.add_parser("render", help="draw what a job's bytes would engrave")
    render.add_argument("job_id")
    render.add_argument("out")
    render.add_argument("--attempt", type=_whole(1, 9999), default=None)

    sim = sub.add_parser("sim", help="simulated mode only: the simulated laser and pedal")
    sim_sub = sim.add_subparsers(dest="sim_command", metavar="COMMAND", required=True)
    power = sim_sub.add_parser("power")
    power.add_argument("state", choices=("on", "off"))
    sim_sub.add_parser("tap")
    hold = sim_sub.add_parser(
        "hold",
        help="press the simulated pedal for some seconds, then release it",
        description=(
            "Press the simulated pedal for --seconds, then release it. The release after a "
            "completed hold is what engraves: with the red dot on and the station's default "
            "settings, 2.5 engraves and 8 does not (held past the release window)."
        ),
    )
    hold.add_argument(
        "--seconds",
        type=_number(0, 30, above=True),
        default=None,
        help="how long the foot stays down before it lifts (default: the hold plus 0.5 s)",
    )
    sim_render = sim_sub.add_parser("render")
    sim_render.add_argument("out")

    screen_test = sub.add_parser(
        "screen-test", help="show the screen's test pattern for a while; changes nothing else"
    )
    screen_test.add_argument(
        "--seconds", type=_whole(1, MAX_SCREEN_TEST_S), default=SCREEN_TEST_DEFAULT_S
    )
    rehearse = sub.add_parser(
        "rehearse",
        help="show every screen page Part C uses, in order, each named first; the laser is "
        "never touched (the station service must be stopped)",
    )
    rehearse.add_argument(
        "--seconds",
        type=_number(1, 30),
        default=REHEARSAL_PAGE_S,
        help=f"how long each page shows (default {REHEARSAL_PAGE_S:g})",
    )

    doctor.add_arguments(sub.add_parser("doctor", help="commissioning commands"))
    ezcad = sub.add_parser("ezcad-import", help="read the machine's own EZCAD2 files")
    ezcad.add_argument("folder")
    sub.add_parser("safe-off", help="put the controller in its safe state")
    reset = sub.add_parser("journal-reset", help="forget that a job database existed")
    reset.add_argument("--yes-i-checked-the-blanks", action="store_true")
    return parser


# ---------------------------------------------------------------------------- running


class _Context:
    """One run of laserctl."""

    def __init__(self, args: argparse.Namespace, env: CliEnv) -> None:
        self.args = args
        self.env = env
        self.path = config_path(args.config, env.environ)
        self._config: StationConfig | None = None

    @property
    def config(self) -> StationConfig:
        if self._config is None:
            self._config = load_station_config(self.path)
        return self._config

    def out(self, line: str) -> None:
        self.env.out(line)


def main(argv: Sequence[str] | None = None, *, env: CliEnv | None = None) -> int:
    """``laserctl``. Returns the exit code."""
    env = env or CliEnv()
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    ctx = _Context(args, env)
    try:
        return _COMMANDS[args.command](ctx)
    except StationError as exc:
        env.err(str(exc))
        return 1
    except KeyboardInterrupt:
        env.err("Stopped.")
        return 130
    except Exception as exc:
        # A bug, not something the operator did. One line, with the error's own words.
        env.err(
            f"laserctl {args.command} stopped part-way on an unexpected error "
            f"({type(exc).__name__}: {exc})."
        )
        return 1


@contextlib.contextmanager
def open_journal(
    config: StationConfig, *, write_wait_s: float = WRITE_WAIT_S
) -> Iterator[JobStore]:
    """The station's journal. Never makes one: a missing journal is a sentence, not a new
    empty file (station-addendum, section 9). ``write_wait_s``: how long its writes wait for
    another writer (the store's own 30 s unless a command says less)."""
    path = config.journal_path
    if not path.exists():
        if config.journal_marker_path.exists():
            raise StationError(
                "The job database is missing. Do not engrave until someone has looked."
            )
        raise StationError(
            f"The job database {path} does not exist yet; start the station service once, "
            "then try again."
        )
    store = JobStore(path, write_wait_s=write_wait_s)
    try:
        yield store
    finally:
        store.close()


def _read_file(path: str, limit: int) -> bytes:
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise StationError(f"The file {path} cannot be read.") from exc
    if len(data) > limit:
        raise StationError(f"The file {path} is larger than {limit:,} bytes.")
    return data


def _write_file(path: str, data: bytes) -> None:
    try:
        Path(path).write_bytes(data)
    except OSError as exc:
        raise StationError(f"The file {path} cannot be written.") from exc


def _find_job(store: JobStore, job_id: str, attempt: int | None) -> Job:
    """The job with this id: the given attempt, or the newest."""
    matches = [j for j in store.list_jobs() if j.id == job_id]
    if attempt is not None:
        matches = [j for j in matches if j.attempt == attempt]
    if not matches:
        which = f", attempt {attempt}" if attempt is not None else ""
        raise StationError(f"The station has no job {job_id}{which}.")
    return max(matches, key=lambda j: j.attempt)


def _job_line(job: Job) -> str:
    what = f"local {job.kind} job" if job.source == "local" else f"{job.kind} from the backend"
    line = (
        f"{job.id} attempt {job.attempt}: {job.state.value}, {what}, "
        f'material {job.material}, label "{job.label}"'
    )
    if job.order_ref:
        line += f", order {job.order_ref}"
    if job.created_at:
        line += f", added {job.created_at}"
    if job.detail:
        line += f". {job.detail}"
    return line


def _waiting_sentence(count: int) -> str:
    if count == 0:
        return "No job is waiting."
    if count == 1:
        return "1 job is waiting."
    return f"{count} jobs are waiting."


def _age_text(seconds: float) -> str:
    if seconds < 120:
        return f"{max(0, round(seconds))} s"
    if seconds < 7200:
        return f"{round(seconds / 60)} min"
    return f"{round(seconds / 3600)} h"


# ------------------------------------------------------------------------------ status


def _status(ctx: _Context) -> int:
    config = ctx.config
    path = config.status_path
    if ctx.args.json:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StationError(f"The station has not written its status file {path}.") from exc
        ctx.out(text.rstrip("\n"))
        return 0
    running = doctor.station_lock_held(config.run_dir)
    if config.mode == "simulated":
        ctx.out("The configuration is in simulated mode: no real laser is used.")
    elif config.commissioned:
        ctx.out("The configuration is in hardware mode, commissioned.")
    else:
        ctx.out("The configuration is in hardware mode, not yet commissioned.")
    if not running:
        ctx.out("The station service is not running.")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not running:
            # The service removes its status file when it stops.
            ctx.out("There is no status file, as when the service has stopped.")
            _say_waiting(ctx, config)
            return 0
        ctx.out("The station is running but has not written its status yet.")
        _say_waiting(ctx, config)
        return 1
    except (OSError, ValueError) as exc:
        raise StationError(f"The status file {path} cannot be read.") from exc
    if not isinstance(document, dict):
        raise StationError(f"The status file {path} is not a status.")
    age = _status_age(document, path, ctx.env.wall())
    if not running:
        ctx.out(f"The last status it wrote is {_age_text(age)} old:")
    elif age > STALE_STATUS_S:
        ctx.out(f"The status is {_age_text(age)} old, so it may be out of date.")
    _say_status(ctx, document)
    _say_waiting(ctx, config)
    return 0


def _status_age(document: dict, path: Path, now: datetime) -> float:
    written = document.get("written_at")
    try:
        moment = datetime.strptime(str(written), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        moment = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return (now - moment).total_seconds()


def _say_status(ctx: _Context, document: dict) -> None:
    mode = str(document.get("mode", "unknown"))
    ctx.out(f"State: {_MODES.get(mode, mode)}")
    message = document.get("message")
    if message:
        ctx.out(f"The station says: {message}")
    problem = document.get("problem")
    if problem:
        try:
            text = PROBLEMS[Problem(problem)]
            ctx.out(f"Problem {text.flashes}: {text.sentence} {text.action}")
        except ValueError:
            ctx.out(f"Problem: {problem}.")
        detail = document.get("problem_detail")
        if detail:
            ctx.out(f"Detail: {detail}")
    job = document.get("job") or document.get("current_job")
    if isinstance(job, dict):
        job_id = job.get("job_id") or job.get("id")
        keys = ("attempt", "state", "kind", "source", "material")
        parts = [f"{key} {job[key]}" for key in keys if key in job]
        ctx.out(f"Current job: {job_id}" + (f" ({', '.join(parts)})" if parts else "") + ".")
    progress = document.get("progress")
    if isinstance(progress, int | float):
        ctx.out(f"Engraving progress: {round(progress * 100)} % of the pieces done.")
    if "queue_length" in document:
        ctx.out(f"Jobs in the station's queue: {document['queue_length']}.")
    if "laser_connected" in document:
        on = bool(document["laser_connected"])
        ctx.out("The laser is on USB." if on else "The laser is not on USB.")
    if document.get("warming_up"):
        warm_up = ctx.config.gate.warmup_s
        ctx.out(f"Warming up: engraving waits until {warm_up:g} s after the laser came on.")
    if document.get("seconds_left") is not None:
        ctx.out(f"Seconds left: {document['seconds_left']}.")
    if document.get("last_outcome"):
        ctx.out(f"Last job at the machine: {document['last_outcome']}.")
    if "backend_ok" in document and document["backend_ok"] is not None:
        reached = "reached" if document["backend_ok"] else "not reached"
        ctx.out(f"Backend: {reached} at the last try.")


def _say_waiting(ctx: _Context, config: StationConfig) -> None:
    try:
        with open_journal(config) as store:
            waiting = store.list_jobs(states=WAITING)
    except StationError as exc:
        ctx.out(str(exc))
        return
    ctx.out(f"In the job database: {_waiting_sentence(len(waiting))}")


# ------------------------------------------------------------------- jobs, job, audit


def _jobs(ctx: _Context) -> int:
    limit = ctx.args.limit
    with open_journal(ctx.config) as store:
        jobs = store.list_jobs()
    if not jobs:
        ctx.out("No jobs in the job database.")
        return 0
    if len(jobs) > limit:
        ctx.out(f"{len(jobs) - limit} older jobs are not shown; use --limit to see more.")
    for job in jobs[-limit:]:
        ctx.out(_job_line(job))
    return 0


def _job(ctx: _Context) -> int:
    job_id, attempt = ctx.args.job_id, ctx.args.attempt
    with open_journal(ctx.config) as store:
        matches = [j for j in store.list_jobs() if j.id == job_id]
        if attempt is not None:
            matches = [j for j in matches if j.attempt == attempt]
        if not matches:
            _find_job(store, job_id, attempt)  # raises with the sentence
        events = store.pending_events(limit=10_000)
        records = store.recent_audit(limit=2000)
        specs = {j.attempt: store.get_test_spec(j.id, j.attempt) for j in matches}
    for job in matches:
        ctx.out(_job_line(job))
        if specs[job.attempt]:
            ctx.out("  It is a test grid; laserctl render draws it.")
        mine = [e for e in events if (e.job_id, e.attempt) == (job.id, job.attempt)]
        for event in mine:
            detail = f": {event.detail}" if event.detail else ""
            ctx.out(
                f"  Event for the backend, not yet acknowledged: {event.type} at {event.at}{detail}"
            )
        if job.source == "backend" and not mine:
            ctx.out("  No event of this job is waiting for the backend.")
        for record in records:
            fields = record["fields"]
            if isinstance(fields, dict) and fields.get("job_id") == job.id:
                ctx.out(f"  {_audit_line(record)}")
    return 0


def _audit_line(record: Mapping[str, object]) -> str:
    fields = record.get("fields")
    pairs = (
        " ".join(f"{key}={fields[key]}" for key in sorted(fields))
        if isinstance(fields, dict)
        else ""
    )
    return f"{record.get('at')}  {record.get('kind')}  {pairs}".rstrip()


def _audit(ctx: _Context) -> int:
    with open_journal(ctx.config) as store:
        records = store.recent_audit(limit=ctx.args.n)
    if not records:
        ctx.out("The audit log is empty.")
    for record in records:
        ctx.out(_audit_line(record))
    return 0


# --------------------------------------------------------------------- local jobs


def _check_material(config: StationConfig, name: str) -> None:
    if name not in config.materials:
        known = ", ".join(config.materials)
        raise StationError(f"There is no material {name} in the configuration; it has {known}.")


def _check_label(label: str) -> None:
    if not (1 <= len(label) <= MAX_LABEL_CHARS and label.isprintable()):
        raise StationError(
            f"A label must be 1 to {MAX_LABEL_CHARS} printable characters, such as SEAM-GOLD."
        )


def _profile_limits(config: StationConfig) -> ProfileLimits:
    jig = config.jig
    return ProfileLimits(
        face_width_mm=jig.face_width_mm,
        face_height_mm=jig.face_height_mm,
        engrave_window_mm=jig.engrave_window_mm,
    )


def _normalized(ctx: _Context, data: bytes) -> bytes:
    from laserstation.geometry.normalize import normalize_svg  # noqa: PLC0415

    jig = ctx.config.jig
    profile, report = normalize_svg(
        data, face_width_mm=jig.face_width_mm, face_height_mm=jig.face_height_mm
    )
    ctx.out(f"Converted: {report.engraved_shapes} shapes are engraved.")
    for reason, count in report.ignored:
        ctx.out(f"Ignored: {reason} ({count}).")
    return profile


def _local_job(ctx: _Context, *, label: str, material: str, artwork: bytes) -> Job:
    now = ctx.env.wall()
    return Job(
        id=f"local-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}",
        attempt=1,
        source="local",
        kind="test",
        label=label,
        order_ref="",
        material=material,
        artwork_sha256=hashlib.sha256(artwork).hexdigest(),
        state=JobState.QUEUED,
        created_at=f"{now:%Y-%m-%dT%H:%M:%SZ}",
    )


def _add(ctx: _Context, job: Job, artwork: bytes, test_spec: str | None = None) -> None:
    with open_journal(ctx.config) as store:
        if not store.add_job(job, artwork, test_spec=test_spec):
            raise StationError(f"The job database already has a job {job.id}; nothing was added.")


def _enqueue(ctx: _Context) -> int:
    config, args = ctx.config, ctx.args
    _check_material(config, args.material)
    _check_label(args.label)
    data = _read_file(args.svg, MAX_SVG_BYTES)
    if args.normalize:
        data = _normalized(ctx, data)
    parse_profile_svg(data, _profile_limits(config))
    job = _local_job(ctx, label=args.label, material=args.material, artwork=data)
    _add(ctx, job, data)
    ctx.out(
        f'Added local job {job.id}: "{job.label}" on {job.material}. The station prepares it '
        "when its turn comes; laserctl jobs shows it."
    )
    return 0


def _normalize(ctx: _Context) -> int:
    data = _read_file(ctx.args.input, MAX_SVG_BYTES)
    profile = _normalized(ctx, data)
    _write_file(ctx.args.output, profile)
    ctx.out(f"Wrote {ctx.args.output}.")
    try:
        parse_profile_svg(profile, _profile_limits(ctx.config))
    except StationError as exc:
        ctx.out(f"It cannot be engraved as it is: {exc}")
        return 1
    ctx.out("It is in the engraving profile and fits the engrave window.")
    return 0


def _axis(text: str, option: str) -> GridAxis:
    name, sign, values = text.partition("=")
    if name not in AXIS_NAMES:
        raise StationError(f"The {option} axis {name!r} is not one of {', '.join(AXIS_NAMES)}.")
    numbers = []
    for item in values.split(",") if sign else []:
        try:
            number = float(item)
        except ValueError:
            number = math.nan
        numbers.append(number)
    if not numbers or not all(math.isfinite(n) and n > 0 for n in numbers):
        raise StationError(
            f"The values of {option} must be numbers above 0 separated by commas, such as "
            f"{name}=20,30,40."
        )
    return GridAxis(name=name, values=tuple(numbers))  # type: ignore[arg-type]


def _testgrid(ctx: _Context) -> int:
    config, args = ctx.config, ctx.args
    _check_material(config, args.material)
    label = args.label or args.grid_id
    _check_label(label)
    base = config.materials[args.material].passes[0]
    if base.kind != "hatch":
        raise StationError(
            f"The first pass of the material {args.material} is not a hatch pass, and a test "
            "grid's cells are filled squares."
        )
    # In a dark-mark trial the labels keep the material's own first pass: the cells' slow
    # speed would put more on a label stroke than the station's line energy limit allows.
    label_params = base.params
    params = base.params
    for key in ("power_pct", "speed_mm_s", "frequency_khz"):
        if getattr(args, key) is not None:
            params = replace(params, **{key: getattr(args, key)})
    base = replace(base, params=params)
    if args.line_spacing_mm is not None:
        base = replace(base, line_spacing_mm=args.line_spacing_mm)
    if not args.dark_trial:
        label_params = base.params
    spec = GridSpec(
        grid_id=args.grid_id,
        rows=_axis(args.rows, "--rows"),
        columns=_axis(args.columns, "--columns"),
        base=base,
        label=PassSpec(name="label", kind="contour", params=label_params),
        dark_trial=args.dark_trial,
    )
    # Only the sizes and the origin given replace the grid's own defaults; make_test_grid
    # checks them against its least sizes (MIN_CELL_MM, MIN_GAP_MM), the labels and the
    # engrave window.
    if args.cell_mm is not None:
        spec = replace(spec, cell_mm=args.cell_mm)
    if args.gap_mm is not None:
        spec = replace(spec, gap_mm=args.gap_mm)
    if args.origin_mm is not None:
        spec = replace(spec, origin_face_mm=args.origin_mm)
    text = grid_spec_to_json(spec)
    artwork = grid_artwork(spec, config.jig)
    job = _local_job(ctx, label=label, material=args.material, artwork=artwork)
    make_test_grid(job, spec, config.jig, config.field, config.plan_limits)
    _add(ctx, job, artwork, test_spec=text)
    cells = len(spec.rows.values) * len(spec.columns.values)
    rows = ", ".join(f"{v:g}" for v in spec.rows.values)
    columns = ", ".join(f"{v:g}" for v in spec.columns.values)
    ctx.out(
        f"Added test grid job {job.id} ({spec.grid_id}) on {args.material}: {cells} cells, "
        f"rows {spec.rows.name} {rows}, columns {spec.columns.name} {columns}."
    )
    fixed = {
        "power_pct": f"{params.power_pct:g} % power",
        "speed_mm_s": f"{params.speed_mm_s:g} mm/s",
        "frequency_khz": f"{params.frequency_khz:g} kHz",
        "line_spacing_mm": f"line spacing {base.line_spacing_mm:g} mm",
    }
    others = [
        text for name, text in fixed.items() if name not in (spec.rows.name, spec.columns.name)
    ]
    ctx.out(
        f"Every cell also has {', '.join(others)} and a hatch angle of {base.angle_deg:g} degrees."
    )
    if spec.dark_trial:
        ctx.out(
            f"Each cell is marked twice: at {base.angle_deg:g} degrees, then crossed at "
            f"{base.angle_deg + CROSS_ANGLE_DEG:g} degrees."
        )
    ctx.out(
        f"The labels are traced at {label_params.power_pct:g} % power, "
        f"{label_params.speed_mm_s:g} mm/s and {label_params.frequency_khz:g} kHz, the "
        "material's first pass."
    )
    if spec.dark_trial:
        ctx.out(
            f"WARNING: for this job only, the dose cap is raised from "
            f"{config.plan_limits.max_dose_j_mm2:g} to {DARK_TRIAL_MAX_DOSE_J_MM2:g} J/mm2 per "
            "pass, because the dark-mark trial on gold (research grid D) needs up to 6.7; it "
            "cuts into the metal, so run it only with extraction on."
        )
    return 0


# ------------------------------------------------------------------ local commands


def _send(ctx: _Context, command: Command, *, extra_s: float = 0.0) -> CommandAnswer:
    """Send a local command to the running station and wait a few seconds for its answer."""
    config = ctx.config
    if not doctor.station_lock_held(config.run_dir):
        raise StationError(
            "The station service is not running, so nothing was sent; start it with: "
            "sudo systemctl start laser-station"
        )
    began = ctx.env.clock()
    with open_journal(config, write_wait_s=COMMAND_WRITE_WAIT_S) as store:
        left = max(0.0, COMMAND_WRITE_WAIT_S - (ctx.env.clock() - began))
        with store.writes_wait_at_most(left):
            command_id = send_command(store, command)
    timeout = ctx.env.answer_timeout_s + extra_s
    answer = wait_for_answer(
        config.run_dir, command_id, timeout_s=timeout, clock=ctx.env.clock, sleep=ctx.env.sleep
    )
    if answer is None:
        if isinstance(command, (Arm, SimPower, SimTap, SimHold)):
            raise StationError(
                f"The station did not answer within {timeout:g} s; if it reads the command "
                f"more than {MAX_COMMAND_AGE_S:g} s after it was sent, it refuses it as too old."
            )
        raise StationError(
            f"The station did not answer within {timeout:g} s; the command waits in the job "
            "database, and the station carries it out when it next reads its commands."
        )
    discard_answer(config.run_dir, command_id)
    return answer


def _ask(ctx: _Context, command: Command, *, extra_s: float = 0.0) -> int:
    """Send a local command and print the station's answer."""
    return _say_answer(ctx, _send(ctx, command, extra_s=extra_s))


def _say_answer(ctx: _Context, answer: CommandAnswer) -> int:
    if answer.ok:
        ctx.out(answer.message)
        return 0
    ctx.env.err(answer.message)
    return 1


def _cancel(ctx: _Context) -> int:
    args = ctx.args
    if args.all_waiting and args.job_id:
        raise StationError("Give either a job id or --all-waiting, not both.")
    if args.all_waiting:
        return _ask(ctx, CancelAllWaiting())
    if not args.job_id:
        raise StationError("Give the id of the job to cancel, or --all-waiting.")
    with open_journal(ctx.config) as store:
        candidates = [j for j in store.list_jobs(states=UNFINISHED) if j.id == args.job_id]
    if args.attempt is not None:
        candidates = [j for j in candidates if j.attempt == args.attempt]
    if not candidates:
        raise StationError(f"Job {args.job_id} has no attempt that has not finished.")
    if len(candidates) > 1:
        attempts = ", ".join(str(j.attempt) for j in candidates)
        raise StationError(
            f"Job {args.job_id} has attempts {attempts} waiting; say which with --attempt."
        )
    (job,) = candidates
    return _ask(ctx, CancelJob(job_id=job.id, attempt=job.attempt))


def _arm(ctx: _Context) -> int:
    return _ask(ctx, Arm())


def _screen_test(ctx: _Context) -> int:
    """The running station shows its screen's test pattern for ``--seconds``. Only the
    screen changes; a state that matters for safety takes it back at once."""
    return _ask(ctx, ScreenTest(seconds=ctx.args.seconds))


def _rehearse(ctx: _Context) -> int:
    """Every page of the small screen that commissioning Part C meets, in order, each named
    first on a card, on this station's own screen (``ui.rehearsal``), for reading through
    goggles before the first real firing. The laser is never touched: nothing is sent to the
    station or the controller, the station's lock is held while the pages show (so this
    refuses while the station service runs), and the screen is closed, blank and dark,
    however the rehearsal ends: done, Ctrl-C, ``kill`` or a closed ssh session. Since
    2026-11-18 (after review) it also refuses unless systemd says the service is inactive or
    failed (``SERVICE_STOPPED``), and stops if it changes between two pages."""
    from laserstation.ui import rehearsal  # noqa: PLC0415  (loads Pillow)

    config = ctx.config
    if config.display.kind == "none":
        raise StationError('This station has no screen to rehearse on ([display] kind is "none").')
    hold_s = config.pedal.hold_s if config.pedal is not None else 2.0

    def service_stopped() -> None:
        state = ctx.env.service_state()
        if state is not None and state not in SERVICE_STOPPED:
            raise StationError(
                f'The station service is "{state}", not stopped, so the screen is not free; '
                f"stop it first with: sudo systemctl stop {STATION_SERVICE} (and wait until "
                f'"systemctl is-active {STATION_SERVICE}" says inactive).'
            )

    service_stopped()
    with doctor.hold_station_lock(config.run_dir):
        display = ctx.env.rehearsal_display(config)
        try:
            ctx.out(
                "The screen shows every page of Part C, each named first. Nothing is sent to "
                "the laser. Ctrl-C ends it."
            )
            with _interrupted_by_signals():
                shown = rehearsal.rehearse(
                    display,
                    config.materials,
                    hold_s=hold_s,
                    release_s=config.gate.release_window_s,
                    page_s=ctx.args.seconds,
                    out=ctx.out,
                    clock=ctx.env.clock,
                    sleep=ctx.env.sleep,
                    between=service_stopped,
                )
        finally:
            display.close()
    ctx.out(f"The rehearsal is over: {shown} pages. The screen is blank and dark.")
    return 0


@contextlib.contextmanager
def _interrupted_by_signals() -> Iterator[None]:
    """SIGTERM and SIGHUP (a closed ssh session) end the block as Ctrl-C does, so what it
    opened is closed: a rehearsal stopped that way leaves no page lit on the screen. Only
    ``kill -9`` skips it; the next start of the station or ``screenoff`` darkens it then."""

    def interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    saved: dict[int, Any] = {}
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            saved[number] = signal.signal(number, interrupt)
        except (ValueError, OSError):  # not the main thread: nothing to catch here
            continue
    try:
        yield
    finally:
        for number, previous in saved.items():
            with contextlib.suppress(ValueError, OSError, TypeError):
                signal.signal(number, previous)


def _sim(ctx: _Context) -> int:
    config, args = ctx.config, ctx.args
    if config.mode != "simulated":
        raise StationError(NOT_SIMULATED)
    which = args.sim_command
    if which == "power":
        return _ask(ctx, SimPower(on=args.state == "on"))
    if which == "tap":
        return _ask(ctx, SimTap())
    if which == "hold":
        pedal = config.pedal
        hold = pedal.hold_s if pedal is not None else 2.0
        seconds = args.seconds if args.seconds is not None else hold + 0.5
        code = _ask(ctx, SimHold(seconds=seconds), extra_s=seconds)
        if code == 0:
            said = sim_hold_outcome(
                seconds,
                hold,
                config.gate.release_window_s,
                debounce_s=pedal.debounce_s if pedal is not None else 0.04,
                stuck_s=pedal.stuck_s if pedal is not None else 10.0,
            )
            ctx.out(said)
        return code
    name = f"laserctl-{secrets.token_hex(4)}.png"
    answer = _send(ctx, SimRender(file_name=name))
    if not answer.ok or answer.path is None:
        return _say_answer(ctx, answer)
    try:
        shutil.copyfile(answer.path, args.out)
    except OSError as exc:
        raise StationError(f"The picture could not be copied to {args.out}.") from exc
    if Path(answer.path) == config.run_dir / name:  # only the file laserctl asked for
        with contextlib.suppress(OSError):
            Path(answer.path).unlink()
    ctx.out(f"{answer.message} Saved as {args.out}.")
    return 0


SIM_HOLD_EDGE_S = 0.05
"""How near the start or the end of the release window ``sim hold`` says only that the release
may not engrave: the pedal is read every turn of the laser loop, the hold is reported at the
first reading after it, and the release only once the contact has stayed open ``debounce_s``."""


def sim_hold_outcome(
    seconds: float,
    hold_s: float,
    release_window_s: float,
    *,
    debounce_s: float = 0.04,
    stuck_s: float = 10.0,
) -> str:
    """What ``sim hold --seconds N`` leads to, in one sentence. Since the owner's decision of
    2026-11-16 the laser fires on the release after a completed hold: the foot must stay down
    for ``hold_s`` and come up less than ``release_window_s`` after that.

    Changed for the verifiers' start attack D7 of 2026-11-17: a release at ``hold_s`` exactly
    engraves nothing (the HOLD needs a reading down at the end of it); the window counts from
    the reported hold and the release is reported ``debounce_s`` after the contact opens, so
    near both edges the text says only that it may not engrave; and a foot kept down for
    ``stuck_s`` faults the pedal as stuck."""
    if seconds <= hold_s:
        return f"Released before the {hold_s:g} s hold was done, so nothing is engraved."
    if seconds < hold_s + SIM_HOLD_EDGE_S:
        return (
            f"Released just as the {hold_s:g} s hold was done: that release may not engrave; "
            f"hold about {hold_s + 0.5:g} s to be sure."
        )
    window_end = hold_s + release_window_s
    if seconds < window_end - debounce_s - SIM_HOLD_EDGE_S:
        return (
            f"Released {seconds - hold_s:g} s after the {hold_s:g} s hold was done: if the red "
            "dot was on, that release engraves."
        )
    if seconds < window_end:
        return (
            f"Released about {seconds - hold_s:g} s after the {hold_s:g} s hold was done, at "
            f"the end of the {release_window_s:g} s in which lifting engraves: that release may "
            "not engrave; lift sooner to be sure."
        )
    if seconds < stuck_s:
        return (
            f"Held {seconds:g} s: past the {hold_s:g} s hold and the {release_window_s:g} s "
            "after it in which lifting engraves, so nothing is engraved."
        )
    return (
        f"Held {seconds:g} s: the pedal reads stuck after {stuck_s:g} s, so nothing is "
        "engraved, the station shows a pedal fault, and the laser must be switched off and on."
    )


# --------------------------------------------------------------------------- render


def engrave_on_simulator(prepared: Prepared, config: StationConfig) -> SimLmc:
    """Run a prepared job's bytes on a simulated controller, the way the station would.

    The bytes go through a ``SafeLink`` and the pedal ``Gate``, and a simulated foot works
    the simulated pedal: a tap, a wait while the red dot traces, a hold, and the release
    after it. The gate's own permit starts the engraving. The simulated pedal uses the
    simulated controller's input bits, and the gate's warm-up is left out, since no laser is
    warming. Nothing here touches the station's journal or a real controller. Returns the
    simulator, whose ``emissions`` are what was marked.
    """
    clock = SimClock()
    settings = replace(
        config.controller,
        pedal_bit=SIMULATED_PEDAL_BIT,
        pedal_pressed_level=SIMULATED_PEDAL_PRESSED_LEVEL,
        idle_input_word=SIMULATED_IDLE_INPUT_WORD,
        board_serial=None,
    )
    sim = SimLmc(
        clock,
        SimOptions(idle_inputs=SIMULATED_IDLE_INPUT_WORD, speed_tick_ms=settings.speed_tick_ms),
    )
    pedal = PedalConfig(
        bit=SIMULATED_PEDAL_BIT,
        pressed_level=SIMULATED_PEDAL_PRESSED_LEVEL,
        idle_word=SIMULATED_IDLE_INPUT_WORD,
    )
    gate_config = replace(config.gate, warmup_s=0.0)
    gate = Gate(gate_config, hold_s=pedal.hold_s, stuck_s=pedal.stuck_s)
    link = SafeLink(
        sim,
        settings,
        config.field,
        cor=None,
        redeem=gate.redeem,
        clock=clock.now,
        sleep=clock.sleep,
    )
    failures: list[Report] = []

    def carry_out(actions: Sequence[object]) -> None:
        for action in actions:
            now = clock.now()
            if isinstance(action, StartPreview):
                link.start_preview()
            elif isinstance(action, StopLink):
                link.stop(action.reason)
            elif isinstance(action, RequestJournal):
                carry_out(gate.handle(JournalReady(now, action.job_digest)))
            elif isinstance(action, StartEngrave):
                try:
                    link.start_engrave(action.permit)
                except StartRefused as exc:
                    carry_out(gate.handle(EngraveRefused(clock.now(), str(exc))))
                else:
                    carry_out(gate.handle(EngraveStarted(clock.now())))
            elif isinstance(action, Report) and action.kind in _FAILED_REPORTS:
                failures.append(action)

    def foot(down: bool) -> None:
        level = SIMULATED_PEDAL_PRESSED_LEVEL if down else 1 - SIMULATED_PEDAL_PRESSED_LEVEL
        sim.set_input(SIMULATED_PEDAL_BIT, level)

    link.open()
    try:
        link.prepare(prepared.mark, prepared.preview, prepared.plan, config.mark_limits)
        start = clock.now()
        carry_out(gate.handle(Attached(start, fresh=True)))
        carry_out(gate.handle(Tick(start)))
        carry_out(gate.handle(Offer(start, prepared.mark.digest, "power_on")))
        if gate.state not in (GateState.ARMED, GateState.PREVIEW):
            raise StationError("The simulated pedal gate did not arm the job.")
        monitor = PedalMonitor(pedal)
        monitor.reset(start)
        deadline = start + 30.0 + 3 * prepared.mark.est_seconds
        step = "preview" if gate.state is GateState.PREVIEW else "tap"
        preview_since: float | None = None
        pressed_at = 0.0
        loops = 0
        finished = False
        while not finished:
            now = clock.now()
            if step == "tap" and now >= start + 1.0:
                foot(True)
                step = "release"
            elif step == "release" and now >= start + 1.25:
                foot(False)
                step = "preview"
            elif step == "preview" and gate.state is GateState.PREVIEW:
                preview_since = now if preview_since is None else preview_since
                if loops >= 1 and now >= preview_since + gate_config.min_preview_s + 0.5:
                    foot(True)
                    pressed_at = now
                    step = "hold"
            elif (
                step == "hold"
                and gate.state is GateState.RELEASING
                and now >= pressed_at + pedal.hold_s + 0.3
            ):
                # The owner's decision of 2026-11-16: the laser fires on the release after a
                # completed hold. The foot lifts once the gate says the hold is done; it used
                # to lift only once the gate was engraving.
                foot(False)
                step = "done"
            sample = link.poll()
            for event in monitor.sample(level_of(sample.inputs, pedal), sample.at):
                carry_out(gate.handle(Pedal(event)))
            result = link.pump()
            if result.activity is Activity.PREVIEWING:
                loops = result.loops
                carry_out(gate.handle(PreviewStatus(clock.now(), result.loops)))
            if result.finished:
                carry_out(gate.handle(EngraveFinished(clock.now())))
                finished = True
            carry_out(gate.handle(Tick(clock.now())))
            if failures:
                first = failures[0]
                raise StationError(
                    f"The simulated engraving did not run: the pedal gate reported "
                    f"{first.kind} ({first.detail or 'no detail'})."
                )
            if clock.now() > deadline:
                raise StationError("The simulated engraving did not finish in time.")
            clock.sleep(0.01)
    finally:
        link.close()
    return sim


def _field_point(words: tuple[int, int], field: FieldCalibration) -> Point:
    """A position on the wire back in FIELD millimetres: ``to_galvo`` the other way round."""
    units = 65536 / field.field_size_mm
    first, second = words[0] - 0x8000, words[1] - 0x8000
    gx, gy = (second, first) if field.swap_xy else (first, second)
    if field.flip_x:
        gx = -gx
    if field.flip_y:
        gy = -gy
    return (gx / (units * field.scale_x), gy / (units * field.scale_y))


def draw_plate(emissions: Sequence[SimEmission], config: StationConfig) -> Image:
    """The marks on the plate as the operator sees it from his side: the top of the picture
    is the side of the field farthest from him. The face outline is grey, the engrave
    window blue, the marks black."""
    from PIL import Image, ImageDraw  # noqa: PLC0415  (Pillow only where a picture is made)

    jig = config.jig
    to_field = FaceToField(jig)
    face = to_field.points(
        (
            (0.0, 0.0),
            (jig.face_width_mm, 0.0),
            (jig.face_width_mm, jig.face_height_mm),
            (0.0, jig.face_height_mm),
        )
    )
    x0, y0, x1, y1 = jig.engrave_window_mm
    window = to_field.points(((x0, y0), (x1, y0), (x1, y1), (x0, y1)))
    min_x = min(x for x, _ in face) - MARGIN_MM
    max_x = max(x for x, _ in face) + MARGIN_MM
    min_y = min(y for _, y in face) - MARGIN_MM
    max_y = max(y for _, y in face) + MARGIN_MM

    def pixel(point: Point) -> tuple[float, float]:
        return ((point[0] - min_x) * PX_PER_MM, (max_y - point[1]) * PX_PER_MM)

    size = (round((max_x - min_x) * PX_PER_MM), round((max_y - min_y) * PX_PER_MM))
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.polygon([pixel(p) for p in face], outline=FACE_RGB)
    draw.polygon([pixel(p) for p in window], outline=WINDOW_RGB)
    for emission in emissions:
        start = pixel(_field_point(emission.start, config.field))
        end = pixel(_field_point(emission.end, config.field))
        draw.line([start, end], fill=MARK_RGB, width=MARK_WIDTH_PX)
    draw.text((size[0] / 2, 4), "FAR SIDE, away from you", fill=TEXT_RGB, anchor="mt")
    draw.text((size[0] / 2, size[1] - 4), "YOUR SIDE", fill=TEXT_RGB, anchor="mb")
    return image


def _render(ctx: _Context) -> int:
    config, args = ctx.config, ctx.args
    with open_journal(config) as store:
        job = _find_job(store, args.job_id, args.attempt)
        artwork = store.get_artwork(job.artwork_sha256)
        test_spec = store.get_test_spec(job.id, job.attempt)
        passes_json = store.get_passes_json(job.id, job.attempt)
    profile = job_profile(job, config, passes_json=passes_json, test_spec=test_spec)
    ctx.out(f"Preparing job {job.id} attempt {job.attempt} as the station would.")
    prepared = prepare_job(
        job,
        artwork,
        profile,
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
        test_spec=test_spec,
    )
    check_prepared(prepared, job, config, test_spec=test_spec, passes_json=passes_json)
    sim = engrave_on_simulator(prepared, config)
    image = draw_plate(sim.emissions, config)
    try:
        image.save(args.out, format="PNG")
    except OSError as exc:
        raise StationError(f"The picture cannot be written to {args.out}.") from exc
    ctx.out(
        f"Saved {args.out}: {len(sim.emissions)} marks, as a simulated controller ran the job's "
        "bytes through the station's own link and pedal gate, in about "
        f"{prepared.mark.est_seconds:.1f} s of marking."
    )
    ctx.out(
        "The picture shows the plate as you see it standing at the machine: its top is the "
        "side farthest from you."
    )
    if config.jig.rotation_deg == 0:
        ctx.out("The face's top edge is at the top, farthest from you, as the jig holds it.")
    else:
        ctx.out(
            f"The face is turned {config.jig.rotation_deg:g} degrees counter-clockwise in the "
            "jig, as the configuration says, and is drawn turned."
        )
    ctx.out("Grey is the face's outline, blue the engrave window, black the marks.")
    return 0


# ------------------------------------------------------------------- other commands


def _doctor(ctx: _Context) -> int:
    env = ctx.env.doctor or doctor.DoctorEnv()
    return doctor.run(ctx.args, lambda: ctx.config, env)


def _ezcad_import(ctx: _Context) -> int:
    from laserstation.tools.ezcad_import import import_ezcad  # noqa: PLC0415  (only here)

    result = import_ezcad(ctx.args.folder)
    for line in result.report.splitlines():
        ctx.out(line)
    return 0


def _safe_off(ctx: _Context) -> int:
    if doctor.station_lock_held(ctx.config.run_dir):
        raise StationError(
            "The station service is running; stop it with: sudo systemctl stop laser-station "
            "(systemd puts the controller in its safe state by itself when the service stops)."
        )
    return ctx.env.run_safeoff(["--config", ctx.path])


def _journal_reset(ctx: _Context) -> int:
    if not ctx.args.yes_i_checked_the_blanks:
        raise StationError(
            "This forgets that a job database existed. Add --yes-i-checked-the-blanks once a "
            "person has checked every blank that may have been marked."
        )
    config = ctx.config
    if config.journal_path.exists():
        raise StationError("The job database is there, so there is nothing to reset.")
    marker = config.journal_marker_path
    if not marker.exists():
        ctx.out("There is no record of a lost job database; nothing was changed.")
        return 0
    try:
        marker.unlink()
    except OSError as exc:
        raise StationError(f"The file {marker} cannot be removed.") from exc
    _log.warning("laserctl journal-reset removed %s.", marker)
    ctx.out(
        f"Removed {marker}. Restart the station service (sudo systemctl restart laser-station); "
        "it then makes a new, empty job database."
    )
    return 0


_COMMANDS: dict[str, Callable[[_Context], int]] = {
    "status": _status,
    "jobs": _jobs,
    "job": _job,
    "audit": _audit,
    "cancel": _cancel,
    "arm": _arm,
    "normalize": _normalize,
    "enqueue": _enqueue,
    "testgrid": _testgrid,
    "render": _render,
    "sim": _sim,
    "screen-test": _screen_test,
    "rehearse": _rehearse,
    "doctor": _doctor,
    "ezcad-import": _ezcad_import,
    "safe-off": _safe_off,
    "journal-reset": _journal_reset,
}


if __name__ == "__main__":
    sys.exit(main())
