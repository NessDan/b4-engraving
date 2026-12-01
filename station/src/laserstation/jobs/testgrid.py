"""Test grids: a block of filled squares, each marked with its own laser settings.

A grid varies two settings of one hatch pass, one along the rows and one along the
columns. It is how a material's settings are found on a real blank (research report 06,
section 5). The contract is ``docs/superpowers/specs/contracts/jobs.md``.

Layout on the FACE, in millimetres, y down:

- ``origin_face_mm`` is the top-left corner of the first cell. Cell (row i, column j),
  counted from 0, is the square from ``origin + (j, i) * (cell_mm + gap_mm)`` with sides
  ``cell_mm``.
- Labels are written with ``geometry.strokefont``, capitals ``LABEL_HEIGHT_MM`` tall,
  ``LABEL_GAP_MM`` clear of the cells: each column's value centred above the column, each
  row's value to the right of the grid and centred on the row, and the grid id below the
  grid, starting at its left edge. Row values sit on the right because the default origin
  leaves only 4 mm on the left, too narrow for "5000".
- A row value centred on a cell smaller than the labels reaches past its row by half the
  difference. So the column values and the grid id move out by that much as well, and
  every label stays ``LABEL_GAP_MM`` clear of every other.
- Everything, cells and labels, must lie inside the jig's engrave window, or the grid is
  refused with ``PlanError``.

Marking order:

- Each cell is one plan pass, named "cell r<row> c<column>" (counted from 1). The labels
  are one more pass, last, so the first thing the laser marks is a cell.
- "Gentlest" means the lowest hatch dose (``planner.hatch_dose``). Equal doses go by the
  lower pulse energy, power over frequency, then by row and column.
- Cells that share a frequency are marked together, so the frequency changes once less
  than the number of frequencies in the grid, the fewest possible. Within a group the
  gentlest cell comes first, and the groups go in the order of their gentlest cells, so
  the very first cell is the gentlest of all. The label pass adds one more change when
  its frequency differs from the last group's.

Every cell is held to the same ``PlanLimits`` as any job, the line energy included: one
cell over a limit refuses the whole grid, and the message names the cell. The label pass
is held to the same limits; its strokes are lines, so the line energy is what bounds them.
Cells and labels do not mark the same place, so their doses are not added up; the
finished plan goes through ``planner.check_plan``, which confirms that from the marks.
Only a local job of kind "test" may carry a grid.

The dark-mark trial (``GridSpec.dark_trial``, added 2026-11-28; ``jobs.md``, "The dark-mark
trial"). It exists for research report 06's grid D on gold and for nothing else:

- Each cell is two hatch passes, one after the other: "cell r<row> c<column>" at the base
  pass's angle, then "cell r<row> c<column> cross" at that angle plus 90 degrees, with the
  same settings.
- For the cells of that one job, the dose cap is ``planner.DARK_TRIAL_MAX_DOSE_J_MM2`` per
  pass and the line energy cap ``planner.DARK_TRIAL_MAX_LINE_ENERGY_J_MM``, both constants.
  Power, frequency, speed, the engrave window, the size and time limits, and the label
  pass's line energy stay the station's own.
- The flag is written into the grid spec's JSON and into the plan. A second record ties it
  to the job: the job's placeholder artwork (``grid_artwork``), whose SHA-256 the job
  carries, names the SHA-256 of the spec. ``laserctl testgrid --dark-trial`` writes both.
  A spec that says ``dark_trial`` on a job whose artwork does not name it is refused
  (``check_grid_job``), so a stored spec edited to claim the trial gets nothing.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from laserstation.errors import PlanError
from laserstation.geometry.hatch import hatch
from laserstation.geometry.strokefont import text_polylines, text_width
from laserstation.jobs.planner import (
    DARK_TRIAL_KEY,
    DARK_TRIAL_MAX_DOSE_J_MM2,
    DARK_TRIAL_MAX_LINE_ENERGY_J_MM,
    FacePass,
    PlanLimits,
    assemble_plan,
    check_calibration,
    check_limits,
    check_pass,
    hatch_dose,
    is_finite_number,
    split_path,
    value_text,
)
from laserstation.model import (
    Bounds,
    CompiledPlan,
    FieldCalibration,
    JigCalibration,
    Job,
    LaserParams,
    PassSpec,
    Point,
)

AxisName = Literal["power_pct", "speed_mm_s", "frequency_khz", "line_spacing_mm"]
AXIS_NAMES: tuple[str, ...] = ("power_pct", "speed_mm_s", "frequency_khz", "line_spacing_mm")

LABEL_HEIGHT_MM = 1.5
"""Height of the label capitals: the smallest size the stroke font is drawn to be read at."""

LABEL_GAP_MM = 0.5
"""Clear space between the cells and the labels, and between neighbouring labels."""

MIN_CELL_MM = 1.0
MIN_GAP_MM = 0.5
"""Cells closer than this would mark into each other's edges."""

MAX_AXIS_VALUES = 50

CROSS_PASS_SUFFIX = " cross"
"""Added to a cell's pass name for its second, crossed pass in a dark-mark trial."""

CROSS_ANGLE_DEG = 90.0
"""How far the second pass of a dark-trial cell is turned from the first."""

CROSS_HATCH_KEY = "cross_hatch"

GRID_SPEC_FORMAT = "laserstation-grid-1"
MAX_GRID_SPEC_CHARS = 100_000

_GRID_ID = re.compile(r"[A-Z0-9][A-Z0-9-]{0,31}")


@dataclass(frozen=True)
class GridAxis:
    name: AxisName
    values: tuple[float, ...]


@dataclass(frozen=True)
class GridSpec:
    grid_id: str
    """Printed on the part, for example "G1-GOLD-A": capitals, digits and dashes."""
    rows: GridAxis
    columns: GridAxis
    base: PassSpec
    """The hatch pass every cell starts from; the two axes replace one setting each."""
    label: PassSpec
    """Settings for the label strokes. Only its power, speed and frequency are used to
    draw them; a hatch label pass is still held to its own dose limit."""
    cell_mm: float = 5.0
    gap_mm: float = 1.0
    origin_face_mm: Point = (6.0, 12.0)
    dark_trial: bool = False
    """The dark-mark trial on gold: two crossed passes per cell under the raised dose cap.
    See the module docstring. Only ``laserctl testgrid --dark-trial`` sets it."""
    cross_hatch: bool = False
    """When True, every cell is marked twice (at base angle, then base angle + 90 deg) under
    the station's ordinary plan limits."""


@dataclass(frozen=True)
class _Cell:
    row: int
    """Counted from 1."""
    column: int
    spec: PassSpec
    square: Bounds
    """FACE millimetres."""
    dose: float
    where: str
    """How messages name the cell."""


# ---------------------------------------------------------------------------- the grid


def make_test_grid(
    job: Job, spec: GridSpec, jig: JigCalibration, field: FieldCalibration, limits: PlanLimits
) -> CompiledPlan:
    """The plan that marks ``spec``'s grid on ``job``'s blank. See the module docstring.

    Raises ``PlanError`` for a job that is not a local test job, a spec that is not
    usable, a cell or the label pass over any limit (naming it), a label that does not fit
    its row or column, anything outside the engrave window or the field window, a cell no
    hatch line crosses, and a grid over the size or time limits. For a spec that asks for
    the dark-mark trial, also for a job that was not made as one (``check_grid_job``).
    """
    if spec.dark_trial and not (job.source == "local" and job.kind == "test"):
        raise PlanError(
            f"Only a local test job may carry a dark-mark trial; job {value_text(job.id)} is a "
            f"{job.source} {job.kind} job."
        )
    if job.kind != "test":
        raise PlanError(
            f"Only a test job may carry a test grid; job {value_text(job.id)} is a "
            f"{job.source} {job.kind} job."
        )
    check_limits(limits)
    check_calibration(jig, field)
    _check_spec(spec)
    if spec.dark_trial:
        _check_dark_trial_record(job, spec, jig)
    cells = _cells(spec, limits)
    check_pass(spec.label, limits, f"The label pass {spec.label.name!r}")
    strokes = _label_strokes(spec)
    face_bounds = _face_bounds(cells, strokes)
    _check_engrave_window(face_bounds, jig)

    crossed = spec.dark_trial or spec.cross_hatch
    face_passes: list[FacePass] = []
    for cell in _marking_order(cells):
        face_passes.append(_cell_pass(cell))
        if crossed:
            face_passes.append(_cell_pass(cell, crossed=True))
    label_paths = [piece for stroke in strokes for piece in split_path(stroke)]
    face_passes.append((spec.label.name, spec.label.params, label_paths))
    return assemble_plan(
        job,
        job.material,
        face_passes,
        face_bounds=face_bounds,
        jig=jig,
        field=field,
        limits=limits,
        dark_trial=spec.dark_trial,
    )


def grid_bounds(spec: GridSpec) -> Bounds:
    """The FACE bounding box of ``spec``'s cells and labels, without checking limits or hatching."""
    _check_spec(spec)
    pitch = spec.cell_mm + spec.gap_mm
    left, top = spec.origin_face_mm
    right = left + (len(spec.columns.values) - 1) * pitch + spec.cell_mm
    bottom = top + (len(spec.rows.values) - 1) * pitch + spec.cell_mm
    strokes = _label_strokes(spec)
    xs = [left, right, *(x for stroke in strokes for x, _ in stroke)]
    ys = [top, bottom, *(y for stroke in strokes for _, y in stroke)]
    return (min(xs), min(ys), max(xs), max(ys))


def grid_preview_geometry(spec: GridSpec) -> tuple[list[Bounds], list[tuple[Point, ...]]]:
    """Cell squares (FACE mm) and label polylines (FACE mm) for drawing a grid preview."""
    _check_spec(spec)
    pitch = spec.cell_mm + spec.gap_mm
    left, top = spec.origin_face_mm
    squares: list[Bounds] = []
    for i in range(len(spec.rows.values)):
        for j in range(len(spec.columns.values)):
            x0 = left + j * pitch
            y0 = top + i * pitch
            squares.append((x0, y0, x0 + spec.cell_mm, y0 + spec.cell_mm))
    return squares, _label_strokes(spec)


def check_grid_job(job: Job, spec: GridSpec, jig: JigCalibration, limits: PlanLimits) -> None:
    """What the station's own process checks about a job and its stored grid spec, before
    it believes the spec. Raises ``PlanError``.

    The job must be a test job and the spec usable. If the spec asks for the dark-mark
    trial, the job must also be a local test job made as one: its artwork's SHA-256 must be
    that of ``grid_artwork(spec, jig)``, which names this very spec. Then every cell must
    keep the trial's caps and every other limit, and the label pass the station's own limits.
    Only after this may the caller pass ``dark_trial=True`` to ``planner.check_plan``.
    """
    if spec.dark_trial and not (job.source == "local" and job.kind == "test"):
        raise PlanError(
            f"Only a local test job may carry a dark-mark trial; job {value_text(job.id)} is a "
            f"{job.source} {job.kind} job."
        )
    if job.kind != "test":
        raise PlanError(
            f"Only a test job may carry a test grid; job {value_text(job.id)} is a "
            f"{job.source} {job.kind} job."
        )
    _check_spec(spec)
    if not spec.dark_trial:
        return
    _check_dark_trial_record(job, spec, jig)
    check_limits(limits)
    _cells(spec, limits)
    check_pass(spec.label, limits, f"The label pass {spec.label.name!r}")


def dark_trial_of(job: Job, test_spec: str | None, jig: JigCalibration, limits: PlanLimits) -> bool:
    """Whether ``job`` is a dark-mark trial, decided from the job and its stored grid spec
    alone: what a caller passes to ``planner.check_plan`` as ``dark_trial``. Raises
    ``PlanError`` when the spec asks for the trial and the job may not have it
    (``check_grid_job``).

    False for every job without a grid spec, and for every spec that does not ask. A spec
    that cannot be read asks for nothing here; whoever reads it next refuses it.
    """
    if test_spec is None:
        return False
    try:
        spec = grid_spec_from_json(test_spec)
    except PlanError:
        return False
    if not spec.dark_trial:
        return False
    check_grid_job(job, spec, jig, limits)
    return True


def grid_artwork(spec: GridSpec, jig: JigCalibration) -> bytes:
    """What a test-grid job stores as its artwork: an SVG that draws nothing and names the
    grid. The station draws a grid from the job's spec and never reads this; if anything
    ever read it as artwork, it would be refused for having nothing to engrave.

    For a dark-mark trial it also names the SHA-256 of the spec's JSON
    (``grid_spec_to_json``). The job carries this file's SHA-256, so the two together are
    the second record ``check_grid_job`` asks for.
    """
    width, height = f"{jig.face_width_mm:g}", f"{jig.face_height_mm:g}"
    trial = ""
    if spec.dark_trial:
        digest = hashlib.sha256(grid_spec_to_json(spec).encode("ascii")).hexdigest()
        trial = (
            " Dark-mark trial: the dose cap is raised for this job only. Its grid spec has "
            f"the SHA-256 {digest}."
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}mm" height="{height}mm" '
        f'viewBox="0 0 {width} {height}" data-engraving-profile="1">'
        f"<desc>Test grid {spec.grid_id}: the station draws it from the job's grid spec."
        f"{trial}</desc>"
        "</svg>\n"
    ).encode("ascii")


def _check_dark_trial_record(job: Job, spec: GridSpec, jig: JigCalibration) -> None:
    """Raise ``PlanError`` unless the job's artwork is the dark trial's own for this spec."""
    try:
        wanted = hashlib.sha256(grid_artwork(spec, jig)).hexdigest()
    except (TypeError, ValueError) as failure:
        raise PlanError("The jig's face size cannot be written out.") from failure
    if job.artwork_sha256 != wanted:
        raise PlanError(
            f"The grid spec of job {value_text(job.id)} asks for the dark-mark trial, but the "
            "job was not made as one: its stored artwork does not name this spec. Only "
            "laserctl testgrid --dark-trial makes such a job."
        )


def _cell_limits(spec: GridSpec, limits: PlanLimits) -> PlanLimits:
    """The limits a cell is held to: the station's own, with the dose and line energy caps
    replaced by the trial's constants when the spec asks for the dark-mark trial."""
    if not spec.dark_trial:
        return limits
    return dataclasses.replace(
        limits,
        max_dose_j_mm2=DARK_TRIAL_MAX_DOSE_J_MM2,
        max_line_energy_j_mm=DARK_TRIAL_MAX_LINE_ENERGY_J_MM,
    )


def _cells(spec: GridSpec, limits: PlanLimits) -> list[_Cell]:
    """Every cell in reading order, each with its settings checked against the limits."""
    cell_limits = _cell_limits(spec, limits)
    pitch = spec.cell_mm + spec.gap_mm
    left, top = spec.origin_face_mm
    cells = []
    for i, row_value in enumerate(spec.rows.values):
        for j, column_value in enumerate(spec.columns.values):
            cell_spec = _with_value(spec.base, spec.rows.name, row_value)
            cell_spec = _with_value(cell_spec, spec.columns.name, column_value)
            cell_spec = dataclasses.replace(cell_spec, name=f"cell r{i + 1} c{j + 1}")
            where = (
                f"Cell row {i + 1}, column {j + 1} ({spec.rows.name} {_label_text(row_value)}, "
                f"{spec.columns.name} {_label_text(column_value)})"
            )
            check_pass(cell_spec, cell_limits, where)
            dose = hatch_dose(cell_spec, limits)
            if spec.cross_hatch and not spec.dark_trial and 2.0 * dose > cell_limits.max_dose_j_mm2:
                raise PlanError(
                    f"{where} with cross-hatch would put {2.0 * dose:.2f} J/mm2 into the part, "
                    f"above the limit max_dose_j_mm2 of {cell_limits.max_dose_j_mm2!r}."
                )
            x0 = left + j * pitch
            y0 = top + i * pitch
            cells.append(
                _Cell(
                    row=i + 1,
                    column=j + 1,
                    spec=cell_spec,
                    square=(x0, y0, x0 + spec.cell_mm, y0 + spec.cell_mm),
                    dose=dose,
                    where=where,
                )
            )
    return cells


def _with_value(base: PassSpec, name: str, value: float) -> PassSpec:
    if name == "line_spacing_mm":
        return dataclasses.replace(base, line_spacing_mm=float(value))
    return dataclasses.replace(
        base, params=dataclasses.replace(base.params, **{name: float(value)})
    )


def _marking_order(cells: Sequence[_Cell]) -> list[_Cell]:
    """Cells grouped by frequency, gentlest first. See the module docstring."""

    def gentleness(cell: _Cell) -> tuple[float, float, int, int]:
        params = cell.spec.params
        return (cell.dose, params.power_pct / params.frequency_khz, cell.row, cell.column)

    groups: dict[float, list[_Cell]] = {}
    for cell in cells:
        groups.setdefault(cell.spec.params.frequency_khz, []).append(cell)
    ordered = [sorted(group, key=gentleness) for group in groups.values()]
    ordered.sort(key=lambda group: gentleness(group[0]))
    return [cell for group in ordered for cell in group]


class _SquareRegion:
    """Axis-aligned rectangle implementing the ``Region`` surface ``hatch()`` reads, without
    pulling in ``numpy`` or ``shapely`` for every cell of a test grid."""

    __slots__ = ("_bounds", "_contours")
    is_empty = False

    def __init__(self, square: Bounds) -> None:
        x0, y0, x1, y1 = square
        self._bounds = square
        self._contours = (((x0, y0), (x0, y1), (x1, y1), (x1, y0)),)

    @property
    def bounds(self) -> Bounds:
        return self._bounds

    def contours(self) -> tuple[tuple[Point, ...], ...]:
        return self._contours


def _cell_pass(cell: _Cell, *, crossed: bool = False) -> FacePass:
    """The hatch lines of one filled cell, in FACE millimetres. ``crossed`` gives the second
    pass of a dark-trial cell: the same lines turned by ``CROSS_ANGLE_DEG``."""
    square = _SquareRegion(cell.square)
    spec = cell.spec
    angle = spec.angle_deg + CROSS_ANGLE_DEG if crossed else spec.angle_deg
    name = spec.name + CROSS_PASS_SUFFIX if crossed else spec.name
    try:
        lines = hatch(square, spec.line_spacing_mm, angle, spec.bidirectional)  # type: ignore[arg-type]
    except ValueError as failure:
        raise PlanError(f"{cell.where} cannot be hatched: {failure}.") from failure
    if not lines:
        raise PlanError(
            f"{cell.where} would get no hatch line: lines {spec.line_spacing_mm!r} mm apart "
            "miss the square."
        )
    return (name, spec.params, lines)


# --------------------------------------------------------------------------- labels


def _label_strokes(spec: GridSpec) -> list[tuple[Point, ...]]:
    """The strokes of the column values, the row values and the grid id, in that order."""
    height = LABEL_HEIGHT_MM
    pitch = spec.cell_mm + spec.gap_mm
    room = pitch - LABEL_GAP_MM
    if height > room:
        raise PlanError(
            f"Labels {height} mm tall do not fit between rows {pitch!r} mm apart; make the "
            "cells or the gaps larger."
        )
    left, top = spec.origin_face_mm
    right = left + (len(spec.columns.values) - 1) * pitch + spec.cell_mm
    bottom = top + (len(spec.rows.values) - 1) * pitch + spec.cell_mm
    # How far a row value reaches above its row and below it, when the cells are smaller
    # than the labels. The column values and the grid id keep their gap from it.
    overhang = max(0.0, (height - spec.cell_mm) / 2.0)

    strokes: list[tuple[Point, ...]] = []
    for j, value in enumerate(spec.columns.values):
        text = _label_text(value)
        width = _text_width(text)
        if width > room:
            raise PlanError(
                f"The column label {text!r} is {width!r} mm wide, too wide for columns "
                f"{pitch!r} mm apart."
            )
        column_left = left + j * pitch
        baseline = top - LABEL_GAP_MM - overhang
        strokes += _write(text, (column_left + (spec.cell_mm - width) / 2.0, baseline))
    for i, value in enumerate(spec.rows.values):
        row_top = top + i * pitch
        strokes += _write(
            _label_text(value), (right + LABEL_GAP_MM, row_top + (spec.cell_mm + height) / 2.0)
        )
    strokes += _write(spec.grid_id, (left, bottom + LABEL_GAP_MM + overhang + height))
    return strokes


def _label_text(value: float) -> str:
    """A value as printed on the part: exact, without a trailing ".0"."""
    text = repr(float(value))
    return text.removesuffix(".0")


def _text_width(text: str) -> float:
    try:
        return text_width(text, LABEL_HEIGHT_MM)
    except ValueError as failure:
        raise PlanError(f"The label {text!r} cannot be written: {failure}") from failure


def _write(text: str, origin: Point) -> list[tuple[Point, ...]]:
    try:
        return list(text_polylines(text, LABEL_HEIGHT_MM, origin))
    except ValueError as failure:
        raise PlanError(f"The label {text!r} cannot be written: {failure}") from failure


def _face_bounds(cells: Sequence[_Cell], strokes: Sequence[Sequence[Point]]) -> Bounds:
    """The FACE bounding box of every cell square and every label point."""
    xs = [x for cell in cells for x in (cell.square[0], cell.square[2])]
    ys = [y for cell in cells for y in (cell.square[1], cell.square[3])]
    xs += [x for stroke in strokes for x, _ in stroke]
    ys += [y for stroke in strokes for _, y in stroke]
    return (min(xs), min(ys), max(xs), max(ys))


def _check_engrave_window(bounds: Bounds, jig: JigCalibration) -> None:
    window = jig.engrave_window_mm
    inside = (
        window[0] <= bounds[0]
        and window[1] <= bounds[1]
        and bounds[2] <= window[2]
        and bounds[3] <= window[3]
    )
    if not inside:
        raise PlanError(
            f"The test grid with its labels covers {bounds!r} mm of the face, outside the "
            f"engrave window {window!r} mm."
        )


# ----------------------------------------------------------------------------- the spec


def _check_spec(spec: GridSpec) -> None:
    """Raise ``PlanError`` unless the spec's shape and layout numbers are usable.

    The laser settings of the cells are checked later, cell by cell, against the limits.
    """
    if not isinstance(spec, GridSpec):
        raise PlanError("The object given is not a grid spec.")
    if not (isinstance(spec.grid_id, str) and _GRID_ID.fullmatch(spec.grid_id)):
        raise PlanError(
            f"The grid id {value_text(spec.grid_id)} must be 1 to 32 capital letters, digits and "
            "dashes, "
            "starting with a letter or a digit."
        )
    _check_axis(spec.rows, "row")
    _check_axis(spec.columns, "column")
    if spec.rows.name == spec.columns.name:
        raise PlanError(
            f"Rows and columns both vary {spec.rows.name}; they must vary different settings."
        )
    for name, value, least in (
        ("cell_mm", spec.cell_mm, MIN_CELL_MM),
        ("gap_mm", spec.gap_mm, MIN_GAP_MM),
    ):
        if not (is_finite_number(value) and value >= least):
            raise PlanError(
                f"The grid's {name} of {value_text(value)} must be a finite number of at least "
                f"{least} mm."
            )
    origin = spec.origin_face_mm
    usable_origin = (
        isinstance(origin, tuple | list)
        and len(origin) == 2
        and all(is_finite_number(value) for value in origin)
    )
    if not usable_origin:
        raise PlanError(f"The grid's origin {value_text(origin)} is not two finite numbers.")
    _check_pass_shape(spec.base, "The grid's base pass")
    if spec.base.kind != "hatch":
        raise PlanError("The grid's base pass must be a hatch pass: each cell is a filled square.")
    _check_pass_shape(spec.label, "The grid's label pass")
    if type(spec.dark_trial) is not bool:
        raise PlanError("The grid must say true or false for being a dark-mark trial.")
    if type(spec.cross_hatch) is not bool:
        raise PlanError("The grid must say true or false for cross-hatching.")


def _check_axis(axis: GridAxis, role: str) -> None:
    if not isinstance(axis, GridAxis):
        raise PlanError(f"The {role} axis is not a grid axis.")
    if axis.name not in AXIS_NAMES:
        raise PlanError(
            f"The {role} axis {value_text(axis.name)} is not one of {', '.join(AXIS_NAMES)}."
        )
    if not (isinstance(axis.values, tuple) and 1 <= len(axis.values) <= MAX_AXIS_VALUES):
        raise PlanError(
            f"The {role} axis {axis.name} needs a tuple of 1 to {MAX_AXIS_VALUES} values."
        )
    for value in axis.values:
        if not is_finite_number(value):
            raise PlanError(
                f"The {role} axis {axis.name} holds {value_text(value)}, which is not a finite "
                "number."
            )


def _check_pass_shape(spec: PassSpec, what: str) -> None:
    """Types and finiteness of a pass; its values are checked against the limits later."""
    if not isinstance(spec, PassSpec) or not isinstance(spec.params, LaserParams):
        raise PlanError(f"{what} is not a pass with laser settings.")
    if not isinstance(spec.name, str):
        raise PlanError(f"{what} has a name that is not text.")
    if spec.kind not in ("hatch", "contour"):
        raise PlanError(
            f"{what} is of kind {value_text(spec.kind)}; only 'hatch' and 'contour' exist."
        )
    params = spec.params
    numbers = (
        params.power_pct,
        params.speed_mm_s,
        params.frequency_khz,
        spec.line_spacing_mm,
        spec.angle_deg,
    )
    if not all(is_finite_number(value) for value in numbers):
        raise PlanError(f"{what} has a setting that is not a finite number.")
    if params.pulse_width_ns is not None:
        raise PlanError(f"{what} asks for a pulse width, which this station never sets.")
    if type(spec.bidirectional) is not bool:
        raise PlanError(f"{what} must say true or false for hatching in both directions.")


# ------------------------------------------------------------------------------ JSON

_SPEC_KEYS = (
    "format",
    "grid_id",
    "rows",
    "columns",
    "base",
    "label",
    "cell_mm",
    "gap_mm",
    "origin_face_mm",
)
_AXIS_KEYS = ("name", "values")
_PASS_KEYS = ("name", "kind", "params", "line_spacing_mm", "angle_deg", "bidirectional")
_PARAM_KEYS = ("power_pct", "speed_mm_s", "frequency_khz", "pulse_width_ns")


def grid_spec_to_json(spec: GridSpec) -> str:
    """The spec as one line of ASCII JSON, the same text for the same spec everywhere.

    Every number is written as a decimal. Raises ``PlanError`` for a spec that
    ``grid_spec_from_json`` would refuse.
    """
    _check_spec(spec)
    document = {
        "format": GRID_SPEC_FORMAT,
        "grid_id": spec.grid_id,
        "rows": _axis_document(spec.rows),
        "columns": _axis_document(spec.columns),
        "base": _pass_document(spec.base),
        "label": _pass_document(spec.label),
        "cell_mm": float(spec.cell_mm),
        "gap_mm": float(spec.gap_mm),
        "origin_face_mm": [float(value) for value in spec.origin_face_mm],
    }
    if spec.dark_trial:
        # Written only for a dark-mark trial, so every other grid's text is unchanged.
        document[DARK_TRIAL_KEY] = True
    if spec.cross_hatch:
        document[CROSS_HATCH_KEY] = True
    return json.dumps(document, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def grid_spec_from_json(text: str) -> GridSpec:
    """Read a spec written by ``grid_spec_to_json``, or by hand in the same shape.

    Strict: refuses, with ``PlanError``, anything that is not JSON text, a repeated key, an
    unknown or missing key, a wrong type, NaN or an infinity, and any spec
    ``make_test_grid`` would refuse for its shape. Whole numbers are read as decimals.
    The key ``dark_trial`` may be left out or be ``true``; anything else is refused.
    """
    if not isinstance(text, str):
        raise PlanError("A grid spec must be read from text.")
    if len(text) > MAX_GRID_SPEC_CHARS:
        raise PlanError(
            f"The grid spec is {len(text)} characters long, more than the "
            f"{MAX_GRID_SPEC_CHARS} a grid spec may have."
        )
    try:
        document = json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError) as failure:
        raise PlanError(f"The grid spec is not valid JSON: {failure}.") from failure

    dark_trial = False
    if type(document) is dict and DARK_TRIAL_KEY in document:
        if document[DARK_TRIAL_KEY] is not True:
            raise PlanError(
                f"The grid spec's {DARK_TRIAL_KEY} must be true or left out, not "
                f"{value_text(document[DARK_TRIAL_KEY])}."
            )
        dark_trial = True
        document = {key: value for key, value in document.items() if key != DARK_TRIAL_KEY}
    cross_hatch = False
    if type(document) is dict and CROSS_HATCH_KEY in document:
        if document[CROSS_HATCH_KEY] is not True:
            raise PlanError(
                f"The grid spec's {CROSS_HATCH_KEY} must be true or left out, not "
                f"{value_text(document[CROSS_HATCH_KEY])}."
            )
        cross_hatch = True
        document = {key: value for key, value in document.items() if key != CROSS_HATCH_KEY}
    top = _json_object(document, _SPEC_KEYS, "The grid spec")
    if top["format"] != GRID_SPEC_FORMAT:
        raise PlanError(
            f"The grid spec's format {value_text(top['format'])} is not {GRID_SPEC_FORMAT!r}."
        )
    if type(top["grid_id"]) is not str:
        raise PlanError("The grid spec's grid id is not text.")
    origin = top["origin_face_mm"]
    if not (type(origin) is list and len(origin) == 2):
        raise PlanError("The grid spec's origin_face_mm is not a list of two numbers.")
    spec = GridSpec(
        grid_id=top["grid_id"],
        rows=_axis_from(top["rows"], "The grid spec's rows"),
        columns=_axis_from(top["columns"], "The grid spec's columns"),
        base=_pass_from(top["base"], "The grid spec's base pass"),
        label=_pass_from(top["label"], "The grid spec's label pass"),
        cell_mm=_json_number(top["cell_mm"], "The grid spec's cell_mm"),
        gap_mm=_json_number(top["gap_mm"], "The grid spec's gap_mm"),
        origin_face_mm=(
            _json_number(origin[0], "The grid spec's origin_face_mm"),
            _json_number(origin[1], "The grid spec's origin_face_mm"),
        ),
        dark_trial=dark_trial,
        cross_hatch=cross_hatch,
    )
    _check_spec(spec)
    return spec


def _axis_document(axis: GridAxis) -> dict[str, object]:
    return {"name": axis.name, "values": [float(value) for value in axis.values]}


def _pass_document(spec: PassSpec) -> dict[str, object]:
    return {
        "name": spec.name,
        "kind": spec.kind,
        "params": {
            "power_pct": float(spec.params.power_pct),
            "speed_mm_s": float(spec.params.speed_mm_s),
            "frequency_khz": float(spec.params.frequency_khz),
            "pulse_width_ns": None,
        },
        "line_spacing_mm": float(spec.line_spacing_mm),
        "angle_deg": float(spec.angle_deg),
        "bidirectional": spec.bidirectional,
    }


def _axis_from(value: object, what: str) -> GridAxis:
    entry = _json_object(value, _AXIS_KEYS, what)
    if type(entry["name"]) is not str:
        raise PlanError(f"{what} have a name that is not text.")
    if type(entry["values"]) is not list:
        raise PlanError(f"{what} have values that are not a list.")
    values = tuple(_json_number(item, f"A value of {what.lower()}") for item in entry["values"])
    return GridAxis(name=entry["name"], values=values)


def _pass_from(value: object, what: str) -> PassSpec:
    entry = _json_object(value, _PASS_KEYS, what)
    params = _json_object(entry["params"], _PARAM_KEYS, f"The settings of {what.lower()}")
    if type(entry["name"]) is not str:
        raise PlanError(f"{what} has a name that is not text.")
    if entry["kind"] not in ("hatch", "contour"):
        raise PlanError(
            f"{what} is of kind {value_text(entry['kind'])}; only 'hatch' and 'contour' exist."
        )
    if params["pulse_width_ns"] is not None:
        raise PlanError(f"{what} asks for a pulse width, which this station never sets.")
    if type(entry["bidirectional"]) is not bool:
        raise PlanError(f"{what} must say true or false for hatching in both directions.")
    return PassSpec(
        name=entry["name"],
        kind=entry["kind"],
        params=LaserParams(
            power_pct=_json_number(params["power_pct"], f"The power of {what.lower()}"),
            speed_mm_s=_json_number(params["speed_mm_s"], f"The speed of {what.lower()}"),
            frequency_khz=_json_number(params["frequency_khz"], f"The frequency of {what.lower()}"),
        ),
        line_spacing_mm=_json_number(entry["line_spacing_mm"], f"The spacing of {what.lower()}"),
        angle_deg=_json_number(entry["angle_deg"], f"The angle of {what.lower()}"),
        bidirectional=entry["bidirectional"],
    )


def _json_object(value: object, keys: tuple[str, ...], what: str) -> dict[str, object]:
    if type(value) is not dict:
        raise PlanError(f"{what} is not a JSON object.")
    for key in value:
        if key not in keys:
            raise PlanError(f"{what} has an unknown key {key!r}.")
    for key in keys:
        if key not in value:
            raise PlanError(f"{what} is missing the key {key!r}.")
    return value


def _json_number(value: object, what: str) -> float:
    if not (type(value) in (int, float) and is_finite_number(value)):
        raise PlanError(f"{what} is {value_text(value)}, not a finite number.")
    return float(value)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document: dict[str, object] = {}
    for key, value in pairs:
        if key in document:
            raise PlanError(f"The grid spec repeats the key {key!r}.")
        document[key] = value
    return document


def _no_constant(name: str) -> float:
    raise PlanError(f"The grid spec holds {name}, which is not a finite number.")
