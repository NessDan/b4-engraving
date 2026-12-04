"""Shared data types for the engraving station.

This module is the contract between the parts of the station. It has no I/O and imports
nothing outside the standard library. Everything here is immutable.

Coordinate systems (all in millimetres unless a name says otherwise):

FACE    The enclosure face the artwork is drawn on. Origin at the face's top-left corner
        as the artwork is read, x to the right, y DOWN (the SVG convention). The standard
        face is 80 x 61 mm.

FIELD   The laser's working field as the operator sees it standing in front of the
        machine and looking down at the bed. Origin at the centre of the field, x to the
        operator's right, y AWAY from the operator. The jig calibration maps FACE to
        FIELD.

GALVO   The controller's 16-bit units, 0..65535 on each axis with 0x8000 at the centre.
        Only the ``lmc`` package deals in these. The field calibration maps FIELD to
        GALVO.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Literal

Point = tuple[float, float]
"""An (x, y) pair in millimetres."""

Bounds = tuple[float, float, float, float]
"""(min_x, min_y, max_x, max_y) in millimetres."""

FillRule = Literal["nonzero", "evenodd"]


# --------------------------------------------------------------------------- artwork


@dataclass(frozen=True)
class FilledPath:
    """One filled path of the artwork after curve flattening, in FACE millimetres.

    Each ring is a closed polygon given without repeating its first point. Rings of one
    path combine by ``fill_rule``, as in SVG. Different paths always combine as a union.
    """

    rings: tuple[tuple[Point, ...], ...]
    fill_rule: FillRule = "nonzero"


@dataclass(frozen=True)
class Artwork:
    """Validated artwork in FACE coordinates."""

    face_width_mm: float
    face_height_mm: float
    paths: tuple[FilledPath, ...]
    sha256: str
    """Hex SHA-256 of the exact SVG bytes this artwork was parsed from."""


# ------------------------------------------------------------------- laser parameters


@dataclass(frozen=True)
class LaserParams:
    """How the laser is driven while marking one pass. Always from local settings."""

    power_pct: float
    """Percent of full power, greater than 0 and at most 100."""
    speed_mm_s: float
    """Marking speed in mm/s."""
    frequency_khz: float
    """Q-switch pulse frequency in kHz."""
    pulse_width_ns: int | None = None
    """MOPA sources only. None for a Q-switched source such as the B4 20W."""


PassKind = Literal["hatch", "contour"]


@dataclass(frozen=True)
class PassSpec:
    """One pass over the artwork, as a material profile defines it."""

    name: str
    kind: PassKind
    params: LaserParams
    line_spacing_mm: float = 0.05
    """Hatch only: distance between neighbouring fill lines."""
    angle_deg: float = 0.0
    """Hatch only: 0 means lines parallel to the FACE x axis."""
    bidirectional: bool = True
    """Hatch only: mark alternate lines in opposite directions."""


@dataclass(frozen=True)
class MaterialProfile:
    """Local settings for one kind of blank, for example gold or black anodized."""

    name: str
    display_name: str
    lamp: str
    """Which labelled lamp means "load this blank": "gold" or "black"."""
    led_rgb: tuple[float, float, float]
    """Colour for a single RGB lamp and for the screen, each channel 0..1."""
    calibrated: bool
    """False until a test grid on a real part has been judged. Customer jobs need True."""
    passes: tuple[PassSpec, ...]
    calibration_note: str = ""
    """What the settings were proven on: date, blank batch, grid id, lens, head height."""


# ----------------------------------------------------------------------- compiled plan


@dataclass(frozen=True)
class MarkPath:
    """One continuous laser-on polyline in FIELD millimetres.

    The laser jumps (off) to the first point and marks (on) through the rest.
    """

    points: tuple[Point, ...]


@dataclass(frozen=True)
class PlanPass:
    name: str
    params: LaserParams
    paths: tuple[MarkPath, ...]


@dataclass(frozen=True)
class CompiledPlan:
    """Everything the laser will do for one job attempt, fixed before the first pedal press.

    The plan the red dot previews is the plan that is engraved: both come from this one
    object, and ``digest`` binds the mark authorization to it.
    """

    job_id: str
    attempt: int
    material: str
    passes: tuple[PlanPass, ...]
    preview: tuple[Point, ...]
    """Closed outline in FIELD millimetres for the red dot, first point not repeated."""
    bounds_mm: Bounds
    """Bounding box of every mark point, in FIELD millimetres."""
    mark_length_mm: float
    jump_length_mm: float
    est_seconds: float
    digest: str
    """Hex SHA-256 over a canonical serialization of ``passes`` and ``preview``."""
    dark_trial: bool = False
    """True only for the dark-mark trial on gold: a local test grid whose cells are two
    crossed hatch passes under a raised dose cap (``jobs.md``, "The dark-mark trial"). It is
    a record, not a permission: the station takes the cap from the job's stored grid spec
    and refuses a plan whose flag differs. It is not part of ``digest``."""
    preview_contours: tuple[tuple[Point, ...], ...] = ()
    """Optional simplified artwork outlines in FIELD millimetres (each a closed ring without
    repeating its first point) traced by the red dot inside the ``preview`` bounding box."""


# ------------------------------------------------------------------------ calibration


@dataclass(frozen=True)
class FieldCalibration:
    """Maps FIELD millimetres to GALVO units. Machine-specific; set at commissioning."""

    field_size_mm: float = 125.0
    """Side of the square that the full 16-bit range spans, before trims. B4 owners report
    125 with the 110 mm lens (FIELDSIZE in the machine's markcfg7). The usable area is
    still the lens's 110 mm."""
    scale_x: float = 1.0
    scale_y: float = 1.0
    """Measured trims: commanded size divided by measured size, from a real mark."""
    swap_xy: bool = True
    """True sends FIELD y in the first position word. The B4 runs with "Galvo 2 is X"."""
    flip_x: bool = False
    flip_y: bool = False
    window_mm: Bounds = (-45.0, -45.0, 45.0, 45.0)
    """Hard limit in FIELD millimetres. Any point outside it is refused, never clamped."""
    red_offset_mm: Point = (0.0, 0.0)
    red_scale: tuple[float, float] = (1.0, 1.0)
    """The red pointer does not land exactly where the beam does. Preview points are
    scaled by ``red_scale`` and then shifted by ``red_offset_mm`` so the dot matches
    the mark."""
    cor_file: str | None = None
    """Path to the lens correction (.cor) file from the machine's USB stick, if any."""
    cor_sha256: str | None = None
    """Hex SHA-256 the correction file must have. Recorded at commissioning."""


@dataclass(frozen=True)
class ControllerSettings:
    """How this particular controller is spoken to. See docs/.../contracts/lmc.md."""

    dialect: Literal["ezcad", "galvoplotter"] = "ezcad"
    # Found at commissioning. No defaults: the station will not arm without them.
    pedal_bit: int | None = None
    pedal_pressed_level: int | None = None
    idle_input_word: int | None = None
    board_serial: tuple[int, int, int, int] | None = None
    red_light_bit: int = 8
    # Constants sent at connect: what EZCAD2 sent to this B4 at every start (commissioning
    # step A12, the recording of 2026-11-17). Balor's recording of another 20 W fibre board
    # had 125, 125 and FlyRes 99, which galvoplotter and MeerK40t use; the rest are the same.
    control_mode: int = 0
    laser_mode: int = 1
    delay_mode: int = 1
    timing_mode: int = 1
    standby: tuple[int, int] = (2000, 20)
    first_pulse_killer: int = 200
    pwm_half_period: int = 50
    pwm_pulse_width: int = 50
    fpk_param2: tuple[int, int, int, int] = (0xFFB, 1, 409, 100)
    fly_res: tuple[int, int, int, int] = (0, 131, 1000, 25)
    # Timing. Starting values; the machine's own EZCAD2 pen settings replace them.
    laser_on_delay_us: int = 100
    laser_off_delay_us: int = 100
    polygon_delay_us: int = 100
    end_delay_us: int = 300
    open_mo_delay_ms: float = 8.0
    jump_delay: int = 8
    jump_speed_mm_s: float = 2000.0
    preview_speed_mm_s: float = 3000.0
    preview_mode: Literal["two-list", "stream"] = "two-list"
    """How the red outline is drawn (lmc.md, "The streamed preview"). "two-list": a
    lead-in and then a loop list, each a whole list that ends by itself; the dot rests for
    a moment on its first corner between two lists. "stream" (2026-11-20, the ``ezcad``
    dialect only): one list that is fed while it runs, at most two packets ahead, for an
    outline that allows it; every other outline is drawn as two lists."""
    preview_outline: bool = True
    """When true, the red preview traces both the bounding box and simplified design
    contours (``plan.preview_contours``); when false, only the bounding box."""
    preview_tolerance_mm: float = 0.25
    """Starting simplification tolerance in mm for design contours in red preview: smaller
    values keep finer detail, larger values use fewer vertices and redraw faster."""
    speed_tick_ms: float = 1.28
    """One speed count is one galvo unit per this many milliseconds. 1.28 is what
    EZCAD2's own numbers imply; galvoplotter assumes 1.0. Measured at commissioning."""
    max_chunk_s: float = 1.0
    """A mark job is sent as short lists that each end by themselves. If the Pi stops
    talking, emission ends within about this long."""
    max_chunk_packets: int = 16
    max_job_chunks: int = 600
    min_frequency_khz: float = 30.0
    max_frequency_khz: float = 60.0
    """The band every candidate 20 W source accepts. Widen only after reading the
    source's nameplate."""
    usb_timeout_ms: int = 250


@dataclass(frozen=True)
class MarkLimits:
    """Hard ceilings checked against the compiled bytes, whatever the plan says."""

    max_power_pct: float = 100.0
    max_seconds: float = 300.0


@dataclass(frozen=True)
class Permit:
    """Single-use permission to engrave one compiled job, issued only by the pedal gate.

    Only ``laserstation.interlock`` creates these. The link redeems one through the gate,
    which checks that it is genuine, unused, fresh and for this job's bytes.
    """

    job_digest: str
    issued_at: float
    nonce: str


@dataclass(frozen=True)
class JigCalibration:
    """Where the enclosure face sits in the field. Set at commissioning."""

    face_width_mm: float = 80.0
    face_height_mm: float = 61.0
    centre_mm: Point = (0.0, 0.0)
    """FIELD position of the centre of the face."""
    rotation_deg: float = 0.0
    """Counter-clockwise rotation of the face as the operator sees it. 0 means the
    artwork reads upright from the operator's side."""
    engrave_window_mm: Bounds = (2.0, 9.0, 78.0, 52.0)
    """Area of the FACE that may be engraved (min_x, min_y, max_x, max_y)."""


@dataclass(frozen=True)
class LensSpec:
    """One calibrated F-theta lens profile from ``station.toml`` (``[lenses.<name>]``)."""

    name: str
    display_name: str
    focal_distance_mm: float
    field: FieldCalibration
    jig: JigCalibration
    note: str = ""
    cor_label: str = "none"


# ------------------------------------------------------------------------------- jobs


class JobState(str, Enum):
    QUEUED = "queued"
    """Stored and validated, waiting its turn."""
    REJECTED = "rejected"
    """Failed validation. Never engraved."""
    READY = "ready"
    """The current job, waiting for the first pedal press."""
    PREVIEWING = "previewing"
    MARKING = "marking"
    DONE = "done"
    FAILED = "failed"
    """Engraving did not start. The part is untouched."""
    INTERRUPTED = "interrupted"
    """Emission started and did not finish cleanly. The part may be partly marked.
    Never retried automatically."""
    CANCELLED = "cancelled"
    """Withdrawn before engraving started."""


TERMINAL_JOB_STATES = frozenset(
    {JobState.REJECTED, JobState.DONE, JobState.FAILED, JobState.INTERRUPTED, JobState.CANCELLED}
)

JobSource = Literal["backend", "local"]
JobKind = Literal["order", "test"]


@dataclass(frozen=True)
class Job:
    id: str
    attempt: int
    """1 for the first try. The backend raises it when the owner queues a job again."""
    source: JobSource
    kind: JobKind
    label: str
    """Short text for the operator, for example the buyer's tag."""
    order_ref: str
    """What the owner knows the order by. Empty for local jobs."""
    material: str
    artwork_sha256: str
    state: JobState
    created_at: str
    """ISO 8601, UTC."""
    detail: str = ""
    """Why it was rejected, failed or interrupted, in one plain sentence."""


# --------------------------------------------------------------------- station status


class StationMode(str, Enum):
    STARTING = "starting"
    NOT_COMMISSIONED = "not_commissioned"
    """Hardware mode is selected but the commissioning record is missing."""
    LASER_OFF = "laser_off"
    """The controller is not on USB. Normal: the laser stays off until the owner is there."""
    NOT_ARMED = "not_armed"
    """The laser is on but the pedal is dead: just finished, or switched on with nothing
    waiting, or a job arrived while it was on. Switching it off and on arms a waiting job."""
    ARMED = "armed"
    """A job is loaded and the pedal is live. A tap starts the red-dot preview."""
    PREVIEW = "preview"
    """The red dot is tracing. A tap switches it off. Holding for 2 s and then lifting the
    foot engraves."""
    HOLDING = "holding"
    """The pedal is being held, counting to 2 s. Lifting the foot now engraves nothing."""
    RELEASING = "releasing"
    """The hold has completed: lifting the foot within the release window engraves (the
    owner's decision of 2026-11-16: the laser fires on the release after a completed hold).
    The device API has no such mode, so the backend is sent "holding" with its own message."""
    MARKING = "marking"
    FAULT = "fault"


class Problem(str, Enum):
    """The fixed list of things that can need the owner. Each has one sentence, one lamp
    code and one cure, in ``laserstation.ui.problems``."""

    PEDAL = "pedal"
    """The pedal reads held down, stuck or unsteady."""
    LASER_LINK = "laser_link"
    """Contact with the laser's controller was lost while it was on."""
    JOB_INTERRUPTED = "job_interrupted"
    """An engraving started and did not finish. Someone must look at the blank."""
    NEEDS_CALIBRATION = "needs_calibration"
    """A job is waiting for a material whose settings have not been tried on a real blank."""
    NOT_COMMISSIONED = "not_commissioned"
    STATION_ERROR = "station_error"
    """Anything else. The only one that needs someone at the PC."""


class Outcome(str, Enum):
    """How the last job at the machine ended, shown until the laser is switched off."""

    DONE = "done"
    STOPPED = "stopped"
    """Stopped with the pedal. The blank is scrap."""
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class StationStatus:
    """A snapshot for the indicator, the display, the CLI and the backend heartbeat."""

    mode: StationMode
    message: str
    """What the station wants from the operator now, in one short plain sentence."""
    job: Job | None = None
    """The job that is next or under way."""
    queue_length: int = 0
    laser_connected: bool = False
    backend_ok: bool | None = None
    """None until the first sync attempt."""
    last_sync_at: str | None = None
    progress: float | None = None
    """0..1 while marking."""
    seconds_left: float | None = None
    """Time left before the current state times out, or the estimated time left while marking."""
    problem: Problem | None = None
    problem_detail: str = ""
    last_outcome: Outcome | None = None
    warming_up: bool = False
    """The laser was switched on less than a minute ago. The preview works; engraving waits."""
    pedal_ignored: bool = False
    """ARMED or PREVIEW, but the pedal read pressed when the job was armed, so it is ignored
    until the laser is switched off and on (interlock D3)."""
    pedal_read_slowly: bool = False
    """ARMED or PREVIEW, but the pedal's readings come too far apart to be trusted (interlock
    D5): the laser should be switched off and on."""
    notice: str = ""
    """ARMED or PREVIEW: why the last hold did not engrave, for a few seconds after it
    (interlock D6); "" otherwise."""


# ------------------------------------------------------------------------ controller


@dataclass(frozen=True)
class ControllerInfo:
    """What the controller reported when it was opened."""

    serial_words: tuple[int, int, int, int]
    version_words: tuple[int, int, int, int]
    simulated: bool


@dataclass(frozen=True)
class PortSample:
    """One reading of the controller, taken on the laser thread."""

    inputs: int
    """The raw 16-bit input port word."""
    ready: bool
    busy: bool
    at: float
    """time.monotonic() when it was read."""


class Activity(str, Enum):
    IDLE = "idle"
    PREVIEWING = "previewing"
    MARKING = "marking"


@dataclass(frozen=True)
class PumpResult:
    """What one call to the driver's pump found."""

    activity: Activity
    finished: bool = False
    """True exactly once, on the pump call that sees a mark job complete."""
    progress: float | None = None
    """0..1 while marking: elapsed share of the estimated time."""
    loops: int = 0
    """While previewing: 0 until the red dot has been once round the outline, and at least
    1 from then on. In the two-list mode it is the number of whole preview lists that
    have finished (the first is the lead-in, about a second). In the streamed mode
    (2026-11-20) it is 1 from the moment the lead-in's first loop is over by the link's
    own clock, plus the packets traced since; a stream that falls back to two lists goes
    on counting from where it was. It never goes down while one preview runs."""
    mark_seconds: float | None = None
    """With ``finished``: the duration the controller reported for the list."""
