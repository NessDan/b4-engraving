"""Artwork and a material profile in, the laser plan out; and the station's check of a plan.

The plan is what gets burned into the part, at the power and speed it says. So every
number in it is checked here against the station's own limits, and anything that cannot be
checked (a NaN, an infinity, a whole number too large for a float, a speed of zero, a limit
that is itself not a number) is refused, never passed on. The contract is
``docs/superpowers/specs/contracts/jobs.md``. Where it is silent, the choice made here is the
one that cannot put more energy into the part or mark outside the window.

How a plan is made (``make_plan``):

1. The artwork's filled area (``geometry.Region``) must lie inside the jig's engrave
   window on the FACE.
2. Each pass of the profile becomes one plan pass. A hatch pass is the hatch lines, each
   its own two-point path, in the order ``geometry.hatch`` returns them. A contour pass is
   every outline of the area, closed (its first point repeated at the end) and cut into
   pieces of at most ``MAX_PATH_POINTS`` points, each piece starting where the last ended.
3. Every point is mapped from FACE to FIELD with ``geometry.FaceToField`` and must lie
   inside the field window.
4. The preview is the area's bounding box on the FACE, its four corners mapped to FIELD:
   (min x, min y), (max x, min y), (max x, max y), (min x, max y).
5. Lengths, the time estimate and the digest are worked out, and the size and time limits
   checked.
6. Last, the finished plan goes through ``check_plan``: the same check the station runs on a
   plan the worker child hands back.

Lengths and time, all in FIELD millimetres:

- ``mark_length_mm`` is the length of every path, added up pass by pass.
- ``jump_length_mm`` is the straight distance the beam travels with the laser off: from the
  centre of the field to the first path, from the end of each path to the start of the
  next (passes included, in plan order), and from the last path back to the centre, where
  the controller's list ends.
- ``est_seconds`` is each pass's mark length over that pass's speed, added up, plus the
  jump length over ``PlanLimits.jump_speed_mm_s``. It leaves out the controller's delays,
  so a real job takes a little longer.

Energy, all limits from ``PlanLimits``:

- **Line energy.** A pass puts ``rated_power_w * power_pct / 100 / speed_mm_s`` joules on
  each millimetre of line it marks (``line_energy``). It must be at most
  ``max_line_energy_j_mm``, for hatch, contour and test-grid label passes alike. This is
  what stops a slow outline, or hatch lines set wider apart than the beam, from burning the
  part while the hatch dose looks fine.
- **Hatch dose.** ``rated_power_w * power_pct / 100 / (speed_mm_s * line_spacing_mm)``
  joules per square millimetre (``hatch_dose``), at most ``max_dose_j_mm2``.
- **Line width.** A marked line is taken to be ``max_line_energy_j_mm / max_dose_j_mm2``
  wide: 0.04 mm with the defaults, about one spot. So the most one pass puts into a square
  millimetre (``pass_dose``) is its line energy over that width, or its hatch dose when that
  is larger.
- **Passes that mark the same place add up.** Every pass of a profile marks the same
  artwork, so ``make_plan`` adds up the ``pass_dose`` of all of them, a pass that ends up
  with no line included, and refuses a total above ``max_dose_j_mm2``. ``check_plan`` adds
  up the passes whose marks come within ``OVERLAP_REACH_MM`` of each other.
- **Speed.** Between ``min_speed_mm_s`` and ``max_speed_mm_s``: speeds the controller can
  run (see ``PlanLimits``), so that the time and energy worked out here are the ones the
  laser delivers.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from laserstation.errors import ArtworkError, PlanError
from laserstation.geometry.hatch import MAX_SPACING_MM, MIN_SPACING_MM, hatch
from laserstation.geometry.transform import FaceToField
from laserstation.model import (
    Artwork,
    Bounds,
    CompiledPlan,
    FieldCalibration,
    JigCalibration,
    Job,
    LaserParams,
    MarkPath,
    MaterialProfile,
    PassSpec,
    PlanPass,
    Point,
)

if TYPE_CHECKING:
    from laserstation.geometry.region import Region

MAX_PATH_POINTS = 200
"""The most points one path of a plan may have. Longer outlines are cut into pieces."""

MAX_PATH_MARK_S = 0.45
"""Longest marking travel time one MarkPath from ``make_plan`` may take on its own, so even with
per-segment delays and jumps to/from field centre it always fits inside a 1.0 s mark chunk."""

MAX_PREVIEW_CONTOURS = 60
"""The most separate design rings carried for the red-dot outline preview."""

MAX_PREVIEW_CONTOUR_JUMPS = 180
"""The most jump commands all preview contours together may add to one red-dot loop
(``sum(len(ring) + 1)``), so the bounding box plus contours always fits in one 256-command
preview list packet with fast, steady redraw."""

PLAN_FORMAT = "laserstation-plan-1"
"""The ``format`` value of a plan file written by ``plan_to_json``."""

MAX_PLAN_JSON_BYTES = 64 * 1024 * 1024
"""``plan_from_json`` refuses anything larger without reading it."""

FIELD_CENTRE: Point = (0.0, 0.0)
"""Where the beam rests before and after a job, in FIELD millimetres."""

OVERLAP_REACH_MM = 0.1
"""``check_plan`` takes the marks of two passes that come closer than this to overlap. It is
more than the widest spot research report 06 estimates (59 um). Test-grid cells and labels
are at least 0.5 mm apart, so they never count as overlapping."""

MEASURE_SLACK = 1e-9
"""``check_plan`` measures a hatch's line spacing from the plan's own coordinates, which are
rounded, so a dose worked out from it can come out a few parts in 10**13 above the dose the
planner worked out from the exact spacing. Doses measured that way may exceed
``max_dose_j_mm2`` by this share of it: a ten-millionth of a percent, far below the laser's
own power steps of about 0.4 %."""

MAX_OVERLAP_WORK = 5_000_000
"""``check_plan`` refuses a plan rather than make more comparisons than this while it works
out which passes mark the same place. A plan this station makes needs far fewer."""

DARK_TRIAL_MAX_DOSE_J_MM2 = 7.0
"""The dose one hatch pass of a dark-mark trial may put into the part, in J/mm2, in place
of ``PlanLimits.max_dose_j_mm2``. A constant on purpose: no configuration, job file or
command line can set it. Research report 06's grid D needs up to 6.7 (20 W at 150 mm/s,
lines 0.02 mm apart). Only ``testgrid.make_test_grid`` makes such a plan, for a local test
job whose stored grid spec asks for it (``jobs.md``, "The dark-mark trial")."""

DARK_TRIAL_MAX_LINE_ENERGY_J_MM = 0.14
"""The energy a hatch pass of a dark-mark trial may put on each millimetre of line, in
place of ``PlanLimits.max_line_energy_j_mm``: the dose above at grid D's line spacing of
0.02 mm. Grid D's slowest cell needs 0.133 (20 W at 150 mm/s). Passes that are not a hatch
(the labels) keep the station's own limit."""

DARK_TRIAL_PASSES_PER_PLACE = 2
"""A dark-trial cell is two crossed hatch passes, so passes that mark the same place may
together put this many times ``DARK_TRIAL_MAX_DOSE_J_MM2`` into it, and no more."""

_DIGEST_HEADER = "laserstation plan digest 1"
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")

_SAME_LINE_MM = 1e-6
"""Parallel pieces whose distance across differs by no more than this lie on one line."""

_PARALLEL = 1e-9
"""A segment off the direction of a pass's longest segment by more than this many mm across,
per mm of its length plus one, is not parallel to it."""

FacePass = tuple[str, LaserParams, Sequence[Sequence[Point]]]
"""One pass before mapping: its name, its laser settings and its paths in FACE mm."""

_Segment = tuple[float, float, float, float]
"""One straight piece of a marked path: x0, y0, x1, y1 in FIELD mm."""


@dataclass(frozen=True)
class PlanLimits:
    """The station's own limits on what a plan may ask of the laser. Local settings only."""

    max_seconds: float = 300.0
    max_mark_length_mm: float = 150_000.0
    max_paths: int = 200_000
    max_power_pct: float = 100.0
    min_power_pct: float = 10.0
    min_frequency_khz: float = 30.0
    max_frequency_khz: float = 60.0
    max_dose_j_mm2: float = 1.0
    rated_power_w: float = 20.0
    jump_speed_mm_s: float = 2000.0
    """For the time estimate only."""
    max_line_energy_j_mm: float = 0.04
    """The most energy a pass may put on each millimetre of line it marks: ``rated_power_w *
    power_pct / 100 / speed_mm_s``. 0.04 is grid G1's hottest cell, 20 W at 500 mm/s
    (research report 06, independent verification, item 1). Divided by ``max_dose_j_mm2``
    it is the width a marked line is taken to be, so lower the two together."""
    min_speed_mm_s: float = 10.0
    max_speed_mm_s: float = 20_000.0
    """The marking speeds a plan may use. The controller runs whole speed counts of about
    1.5 mm/s each, from 1 to 65535 (about 97,600 mm/s); ``lmc.dialect.speed_count`` clamps
    anything outside that. Every speed in this range is one the controller can run. With the
    default line energy limit nothing slower than 50 mm/s passes anyway (10 % power), where
    rounding to a whole count changes the speed by at most 1.5 %."""


# ---------------------------------------------------------------------------- the plan


def make_plan(  # noqa: PLR0917  (the contract in jobs.md fixes this signature)
    job: Job,
    artwork: Artwork,
    profile: MaterialProfile,
    jig: JigCalibration,
    field: FieldCalibration,
    limits: PlanLimits = PlanLimits(),
    *,
    preview_outline: bool = True,
    preview_tolerance_mm: float = 0.25,
) -> CompiledPlan:
    """The plan that engraves ``artwork`` on ``job``'s blank with ``profile``'s passes.

    Raises ``ArtworkError`` if the artwork's area is empty, would leave nothing to mark,
    leaves the jig's engrave window, or was drawn for another face size. Raises
    ``PlanError``, naming the limit and the value, for a pass whose settings break a limit,
    passes that together put more than ``max_dose_j_mm2`` into the part, a FIELD point
    outside the field window, a plan over a size or time limit, a profile with no passes or
    for another material, and limits or a calibration that are not usable numbers.
    """
    check_limits(limits)
    check_calibration(jig, field)
    if job.material != profile.name:
        raise PlanError(
            f"The job is for the material {value_text(job.material)}, but the profile given is "
            f"for {value_text(profile.name)}."
        )
    # ``profile.calibrated`` is not read here on purpose. Whether a profile that has not
    # been tried on a real blank may engrave is the station's decision, not the planner's;
    # the planner applies the same limits either way.
    if not profile.passes:
        raise PlanError(f"The material profile {value_text(profile.name)} has no passes.")
    for spec in profile.passes:
        check_pass(spec, limits, f"Pass {value_text(spec.name)}")
    _check_passes_together(profile, limits)

    region = _region_inside_window(artwork, jig)
    face_passes: list[FacePass] = []
    scale = max(abs(field.scale_x), abs(field.scale_y), 1.0)
    for spec in profile.passes:
        max_path_mm = max(1.0, MAX_PATH_MARK_S * spec.params.speed_mm_s / scale)
        if spec.kind == "hatch":
            paths: Sequence[Sequence[Point]] = [
                piece
                for line in _hatch_lines(region, spec)
                for piece in (
                    (line,)
                    if len(line) == 2 and math.dist(line[0], line[1]) <= max_path_mm
                    else split_path(line, max_length_mm=max_path_mm)
                )
            ]
        else:
            paths = [
                piece
                for ring in region.contours()
                for piece in split_path((*ring, ring[0]), max_length_mm=max_path_mm)
            ]
        face_passes.append((spec.name, spec.params, paths))
    if not any(paths for _, _, paths in face_passes):
        raise ArtworkError(
            "The artwork is too thin for any hatch line to cross it: nothing would be marked."
        )
    face_contours = (
        _preview_contours_from_region(region, start_tolerance_mm=preview_tolerance_mm)
        if preview_outline
        else ()
    )
    return assemble_plan(
        job,
        profile.name,
        face_passes,
        face_bounds=region.bounds,
        jig=jig,
        field=field,
        limits=limits,
        face_preview_contours=face_contours,
    )


def assemble_plan(
    job: Job,
    material: str,
    face_passes: Sequence[FacePass],
    *,
    face_bounds: Bounds,
    jig: JigCalibration,
    field: FieldCalibration,
    limits: PlanLimits,
    dark_trial: bool = False,
    face_preview_contours: Sequence[Sequence[Point]] = (),
) -> CompiledPlan:
    """Map passes from FACE to FIELD and finish the plan: preview, lengths, time, digest.

    Shared by ``make_plan`` and the test grid. The caller has already checked each pass's
    settings with ``check_pass`` and the FACE geometry against the engrave window.
    ``face_bounds`` is the engraving's bounding box on the FACE, for the preview. Raises
    ``PlanError`` for a FIELD point outside the field window, for the size and time limits,
    and for anything else ``check_plan`` refuses, which it runs on the finished plan.

    ``dark_trial`` is for ``testgrid.make_test_grid`` alone: the plan is marked as a
    dark-mark trial and checked with ``check_plan(..., dark_trial=True)``. Each pass's power,
    frequency and speed are still checked here against ``limits``.
    """
    if type(dark_trial) is not bool:
        raise PlanError("Whether a plan is a dark-mark trial must be true or false.")
    check_limits(limits)
    to_field = check_calibration(jig, field)
    path_count = sum(len(paths) for _, _, paths in face_passes)
    if path_count > limits.max_paths:
        raise PlanError(
            f"The plan has {path_count} paths, above the limit max_paths of {limits.max_paths}."
        )

    window = field.window_mm
    passes = []
    for name, params, face_paths in face_passes:
        # Checked again here, so that no plan leaves this function with settings outside
        # the limits, whoever called it. The hatch dose needs the spacing, which only the
        # caller has: ``check_pass`` checks it, and ``check_plan`` measures it below.
        _check_params(params, limits, f"Pass {value_text(name)}")
        paths = []
        for face_path in face_paths:
            points = _to_field(to_field, face_path)
            for point in points:
                _check_in_field(point, window, f"Pass {value_text(name)} has a point")
            paths.append(MarkPath(points))
        passes.append(PlanPass(name=name, params=_float_params(params), paths=tuple(paths)))

    min_x, min_y, max_x, max_y = face_bounds
    face_corners = ((min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y))
    preview = _to_field(to_field, face_corners)
    for corner in preview:
        _check_in_field(corner, window, "The preview has a corner")
    preview_contours_list: list[tuple[Point, ...]] = []
    for ring in face_preview_contours:
        mapped = _to_field(to_field, ring)
        for point in mapped:
            _check_in_field(point, window, "A preview contour has a point")
        preview_contours_list.append(mapped)
    preview_contours = tuple(preview_contours_list)

    bounds, mark_length, jump_length, mark_seconds = _measure(passes)
    if not mark_length <= limits.max_mark_length_mm:
        raise PlanError(
            f"The plan marks {mark_length!r} mm of line, above the limit max_mark_length_mm of "
            f"{limits.max_mark_length_mm!r} mm."
        )
    est_seconds = mark_seconds + jump_length / limits.jump_speed_mm_s
    if not est_seconds <= limits.max_seconds:
        raise PlanError(
            f"The plan would take about {est_seconds!r} s, above the limit max_seconds of "
            f"{limits.max_seconds!r} s."
        )

    plan = CompiledPlan(
        job_id=job.id,
        attempt=job.attempt,
        material=material,
        passes=tuple(passes),
        preview=preview,
        bounds_mm=bounds,
        mark_length_mm=mark_length,
        jump_length_mm=jump_length,
        est_seconds=est_seconds,
        digest=plan_digest(passes, preview, preview_contours),
        dark_trial=dark_trial,
        preview_contours=preview_contours,
    )
    check_plan(plan, limits, field, dark_trial=dark_trial)
    return plan


def _preview_contours_from_region(
    region: Region, *, start_tolerance_mm: float = 0.25
) -> tuple[tuple[Point, ...], ...]:
    """Simplified artwork contours in FACE millimetres for the red-dot outline preview.

    Returns ``()`` when the artwork is effectively its own axis-aligned bounding box (so the
    box alone already shows the exact outline). Otherwise extracts exterior rings and major
    holes, simplifies progressively so the whole route stays within
    ``MAX_PREVIEW_CONTOUR_JUMPS`` (one 256-command list packet with fast redraw), and orders
    rings by nearest neighbour from the first box corner to minimise travel lines."""
    import shapely  # noqa: PLC0415  (keeps planner import free of shapely)

    geom = region.to_shapely()
    if geom.is_empty:
        return ()
    bounds = region.bounds
    box_geom = shapely.box(*bounds)
    if geom.symmetric_difference(box_geom).area <= 1e-3 * max(box_geom.area, 1.0):
        return ()

    polygons = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
    polygons = [p for p in polygons if not p.is_empty and p.area > 0]
    if not polygons:
        return ()
    polygons.sort(key=lambda p: p.area, reverse=True)
    largest_area = polygons[0].area

    exteriors = [(p.area, p.exterior) for p in polygons]
    holes: list[tuple[float, object]] = []
    for poly in polygons:
        for hole in poly.interiors:
            hole_area = shapely.Polygon(hole).area
            if hole_area >= 0.015 * largest_area and hole.length >= 2.0:
                holes.append((hole_area, hole))
    holes.sort(key=lambda item: item[0], reverse=True)

    def _clean_coords(coords: Sequence[Sequence[float]]) -> tuple[Point, ...]:
        pts: list[Point] = []
        for coord in coords:
            pt = (float(coord[0]), float(coord[1]))
            if not pts or pt != pts[-1]:
                pts.append(pt)
        if len(pts) >= 2 and pts[-1] == pts[0]:
            pts.pop()
        return tuple(pts)

    def _simplify_ring(ring: object, tol: float) -> tuple[Point, ...]:
        orig = _clean_coords(ring.coords)  # type: ignore[attr-defined]
        if len(orig) < 3:
            return ()
        if tol <= 0.0:
            return orig
        simplified = shapely.simplify(ring, tol, preserve_topology=False)  # type: ignore[arg-type]
        pts = _clean_coords(simplified.coords)
        if len(pts) >= 3:
            return pts
        return orig if len(orig) <= 12 else ()

    def _try_all(
        items: Sequence[tuple[float, object]], tolerances: Sequence[float]
    ) -> list[tuple[Point, ...]] | None:
        if len(items) > MAX_PREVIEW_CONTOURS:
            return None
        for tol in tolerances:
            rings = [r for _, raw in items if (r := _simplify_ring(raw, tol))]
            if rings and sum(len(r) + 1 for r in rings) <= MAX_PREVIEW_CONTOUR_JUMPS:
                return rings
        return None

    base_tol = max(0.05, float(start_tolerance_mm))
    full_tols = tuple(
        sorted({base_tol, *(t for t in (0.15, 0.25, 0.4, 0.6, 0.9, 1.3, 2.0) if t > base_tol)})
    )
    ext_base = max(base_tol, 0.25)
    ext_tols = tuple(sorted({ext_base, *(t for t in (0.25, 0.5, 0.9, 1.5, 2.5) if t > ext_base)}))
    chosen = _try_all([*exteriors, *holes], full_tols)
    if chosen is None:
        chosen = _try_all(exteriors, ext_tols)
    if chosen is None:
        chosen = []
        used = 0
        for _, raw in exteriors:
            if len(chosen) >= MAX_PREVIEW_CONTOURS:
                break
            ring = _simplify_ring(raw, max(0.8, base_tol)) or _simplify_ring(raw, ext_base)
            if not ring:
                continue
            cost = len(ring) + 1
            if used + cost > MAX_PREVIEW_CONTOUR_JUMPS:
                ring = _simplify_ring(raw, 2.0)
                if not ring or used + len(ring) + 1 > MAX_PREVIEW_CONTOUR_JUMPS:
                    continue
                cost = len(ring) + 1
            chosen.append(ring)
            used += cost
    if not chosen:
        hull = region.hull()
        if len(hull) >= 3:
            hull_ring = _simplify_ring(shapely.LinearRing(hull), 0.3)
            if hull_ring and len(hull_ring) + 1 <= MAX_PREVIEW_CONTOUR_JUMPS:
                chosen = [hull_ring]
    if not chosen:
        return ()

    # Nearest-neighbour ordering + per-ring start rotation to keep travel lines short.
    remaining = list(chosen)
    ordered: list[tuple[Point, ...]] = []
    cursor: Point = (bounds[0], bounds[1])
    while remaining:
        best_idx = 0
        best_rot = 0
        best_dist = math.inf
        for idx, ring in enumerate(remaining):
            for rot, pt in enumerate(ring):
                d = math.dist(cursor, pt)
                if d < best_dist:
                    best_dist = d
                    best_idx = idx
                    best_rot = rot
        picked = remaining.pop(best_idx)
        rotated = picked[best_rot:] + picked[:best_rot]
        ordered.append(rotated)
        cursor = rotated[0]
    return tuple(ordered)


def split_path(
    points: Sequence[Point], *, max_length_mm: float | None = None
) -> list[tuple[Point, ...]]:
    """Cut a polyline into pieces of at most ``MAX_PATH_POINTS`` points (and, when
    ``max_length_mm`` is given, at most ``max_length_mm`` of travel per piece).

    Each piece starts at the point where the last one ended, so together they draw the
    same line with no gap. Every piece has at least two points.
    """
    if max_length_mm is None:
        pieces = []
        start = 0
        while start < len(points) - 1:
            pieces.append(tuple(points[start : start + MAX_PATH_POINTS]))
            start += MAX_PATH_POINTS - 1
        return pieces
    if not (is_finite_number(max_length_mm) and max_length_mm > 0):
        raise ValueError(f"max_length_mm must be a positive finite number, got {max_length_mm!r}.")
    if len(points) < 2:
        return []
    pieces: list[tuple[Point, ...]] = []
    cur: list[Point] = [points[0]]
    cur_len = 0.0
    for pt in points[1:]:
        prev = cur[-1]
        seg = math.dist(prev, pt)
        if seg > max_length_mm:
            if len(cur) >= 2:
                pieces.append(tuple(cur))
            steps = math.ceil(seg / max_length_mm)
            ax, ay = prev
            bx, by = pt
            last = prev
            for step in range(1, steps):
                t = step / steps
                mid = (ax + (bx - ax) * t, ay + (by - ay) * t)
                pieces.append((last, mid))
                last = mid
            cur = [last, pt]
            cur_len = math.dist(last, pt)
            continue
        if len(cur) >= MAX_PATH_POINTS or (len(cur) >= 2 and cur_len + seg > max_length_mm):
            pieces.append(tuple(cur))
            cur = [prev]
            cur_len = 0.0
        cur.append(pt)
        cur_len += seg
    if len(cur) >= 2:
        pieces.append(tuple(cur))
    return pieces


# ------------------------------------------------------------------------------ checks


def check_limits(limits: PlanLimits) -> None:
    """Raise ``PlanError`` unless every limit is a usable number.

    A limit that is NaN would let every comparison against it fail silently, so it is
    refused here before anything is compared with it.
    """
    for name in (
        "max_seconds",
        "max_mark_length_mm",
        "max_power_pct",
        "min_power_pct",
        "min_frequency_khz",
        "max_frequency_khz",
        "max_dose_j_mm2",
        "rated_power_w",
        "jump_speed_mm_s",
        "max_line_energy_j_mm",
        "min_speed_mm_s",
        "max_speed_mm_s",
    ):
        value = getattr(limits, name)
        if not (is_finite_number(value) and value > 0):
            raise PlanError(
                f"The plan limit {name} of {value_text(value)} is not usable: it must be a finite "
                "number above zero."
            )
    if not (type(limits.max_paths) is int and limits.max_paths >= 1):
        raise PlanError(
            f"The plan limit max_paths of {value_text(limits.max_paths)} is not usable: it must "
            "be a "
            "whole number of 1 or more."
        )
    if limits.max_power_pct > 100:
        raise PlanError(
            f"The plan limit max_power_pct of {limits.max_power_pct!r} is not usable: power "
            "cannot be above 100 %."
        )
    for low, high, what in (
        ("min_power_pct", "max_power_pct", "power"),
        ("min_frequency_khz", "max_frequency_khz", "frequency"),
        ("min_speed_mm_s", "max_speed_mm_s", "speed"),
    ):
        if getattr(limits, low) > getattr(limits, high):
            raise PlanError(
                f"The plan limits {low} of {getattr(limits, low)!r} and {high} of "
                f"{getattr(limits, high)!r} leave no {what} that is allowed."
            )


def check_calibration(jig: JigCalibration, field: FieldCalibration) -> FaceToField:
    """Raise ``PlanError`` unless the jig and field calibrations are usable. Returns the
    jig's FACE to FIELD mapping.

    The field window must be a box of finite numbers. The jig must be finite, and its
    engrave window a box of finite numbers on the face.
    """
    _check_field_window(field)
    try:
        to_field = FaceToField(jig)
    except ValueError as failure:
        raise PlanError(f"The jig calibration cannot be used: {failure}.") from failure
    window = jig.engrave_window_mm
    if not _is_box(window):
        raise PlanError(
            f"The jig's engrave window {value_text(window)} mm is not a box of finite numbers "
            "with each "
            "minimum below its maximum."
        )
    min_x, min_y, max_x, max_y = window
    if not (
        min_x >= 0 and min_y >= 0 and max_x <= jig.face_width_mm and max_y <= jig.face_height_mm
    ):
        raise PlanError(
            f"The jig's engrave window {window!r} mm reaches outside the "
            f"{value_text(jig.face_width_mm)} x {value_text(jig.face_height_mm)} mm face."
        )
    return to_field


def check_pass(spec: PassSpec, limits: PlanLimits, where: str) -> None:
    """Raise ``PlanError`` unless one pass keeps every limit. ``where`` starts the message,
    for example "Pass 'fill'".

    Power, frequency and speed must be finite numbers inside the limits. There is no pulse
    width (the B4 20W's source is Q-switched). A hatch pass also needs a spacing
    ``geometry.hatch`` accepts, a finite angle, a true-or-false direction flag, and a dose
    at most ``max_dose_j_mm2``. Every pass puts at most ``max_line_energy_j_mm`` on each
    millimetre of line. The dose is checked before the line energy, so a hatch over both
    is refused naming the dose.
    """
    if not isinstance(spec.name, str):
        raise PlanError(f"{where} has a name that is not text: {value_text(spec.name)}.")
    if spec.kind not in ("hatch", "contour"):
        raise PlanError(
            f"{where} is of kind {value_text(spec.kind)}; only 'hatch' and 'contour' exist."
        )
    _check_params(spec.params, limits, where)
    if spec.kind == "hatch":
        _check_hatch(spec, limits, where)
    _check_line_energy(spec.params, limits, where)


def line_energy(params: LaserParams, limits: PlanLimits) -> float:
    """The energy a pass puts on each millimetre of line it marks, in J/mm.

    ``rated_power_w * power_pct / 100 / speed_mm_s``. The caller has checked that the speed
    is positive and finite.
    """
    return limits.rated_power_w * params.power_pct / 100.0 / params.speed_mm_s


def hatch_dose(spec: PassSpec, limits: PlanLimits) -> float:
    """The energy a hatch pass puts into each square millimetre, in J/mm2.

    ``rated_power_w * power_pct / 100 / (speed_mm_s * line_spacing_mm)``. The caller has
    checked that speed and spacing are positive and finite, and that their product is not
    zero.
    """
    params = spec.params
    return (
        limits.rated_power_w * params.power_pct / 100.0 / (params.speed_mm_s * spec.line_spacing_mm)
    )


def pass_dose(spec: PassSpec, limits: PlanLimits) -> float:
    """The most one pass puts into a square millimetre of the part, in J/mm2.

    A marked line is taken to be ``max_line_energy_j_mm / max_dose_j_mm2`` wide, so a line
    puts ``line_energy * max_dose_j_mm2 / max_line_energy_j_mm`` into the area it covers. A
    hatch pass puts in that or its ``hatch_dose``, whichever is larger. The caller has
    checked the pass with ``check_pass``.
    """
    line = _line_dose(line_energy(spec.params, limits), limits)
    if spec.kind == "hatch":
        return max(hatch_dose(spec, limits), line)
    return line


def _line_dose(energy: float, limits: PlanLimits) -> float:
    return energy * limits.max_dose_j_mm2 / limits.max_line_energy_j_mm


def _check_params(params: LaserParams, limits: PlanLimits, where: str) -> None:
    """Power, frequency and speed against the limits, and no pulse width."""
    if not isinstance(params, LaserParams):
        raise PlanError(f"{where} has no laser settings.")
    for value, what in (
        (params.power_pct, "a power of {} %"),
        (params.frequency_khz, "a frequency of {} kHz"),
        (params.speed_mm_s, "a speed of {} mm/s"),
    ):
        if not is_finite_number(value):
            raise PlanError(
                f"{where} has {what.format(value_text(value))}, which is not a finite number."
            )
    if params.pulse_width_ns is not None:
        raise PlanError(
            f"{where} asks for a pulse width of {value_text(params.pulse_width_ns)} ns, but the "
            "B4 20W's "
            "Q-switched source has none."
        )
    for value, low, high, unit, what in (
        (params.power_pct, "min_power_pct", "max_power_pct", "%", "power"),
        (params.frequency_khz, "min_frequency_khz", "max_frequency_khz", "kHz", "frequency"),
        (params.speed_mm_s, "min_speed_mm_s", "max_speed_mm_s", "mm/s", "speed"),
    ):
        if value < getattr(limits, low):
            raise PlanError(
                f"{where} asks for a {what} of {value!r} {unit}, below the limit {low} of "
                f"{getattr(limits, low)!r} {unit}."
            )
        if value > getattr(limits, high):
            raise PlanError(
                f"{where} asks for a {what} of {value!r} {unit}, above the limit {high} of "
                f"{getattr(limits, high)!r} {unit}."
            )


def _check_line_energy(params: LaserParams, limits: PlanLimits, where: str) -> None:
    energy = line_energy(params, limits)
    if not energy <= limits.max_line_energy_j_mm:
        raise PlanError(
            f"{where} would put {energy!r} J on each millimetre of line, above the limit "
            f"max_line_energy_j_mm of {limits.max_line_energy_j_mm!r} J/mm."
        )


def _check_hatch(spec: PassSpec, limits: PlanLimits, where: str) -> None:
    spacing = spec.line_spacing_mm
    if not (is_finite_number(spacing) and MIN_SPACING_MM <= spacing <= MAX_SPACING_MM):
        raise PlanError(
            f"{where} has a line spacing of {value_text(spacing)} mm; it must be between "
            f"{MIN_SPACING_MM} and {MAX_SPACING_MM} mm."
        )
    if not is_finite_number(spec.angle_deg):
        raise PlanError(
            f"{where} has a hatch angle of {value_text(spec.angle_deg)}, which is not finite."
        )
    if type(spec.bidirectional) is not bool:
        raise PlanError(
            f"{where} must say true or false for hatching in both directions, not "
            f"{value_text(spec.bidirectional)}."
        )
    swept = spec.params.speed_mm_s * spacing
    if not (swept > 0.0 and math.isfinite(swept)):
        raise PlanError(
            f"{where} has a speed of {spec.params.speed_mm_s!r} mm/s and a line spacing of "
            f"{spacing!r} mm, too small together to work out a dose from."
        )
    dose = hatch_dose(spec, limits)
    if not dose <= limits.max_dose_j_mm2:
        raise PlanError(
            f"{where} would put {dose!r} J per square millimetre into the part, above the "
            f"limit max_dose_j_mm2 of {limits.max_dose_j_mm2!r}."
        )


def _check_passes_together(profile: MaterialProfile, limits: PlanLimits) -> None:
    """Every pass of a profile marks the same artwork, so their doses add up.

    Counted for every pass, also one that ends up with no line on this artwork, so the
    answer belongs to the profile and not to the artwork. One pass alone is already held
    to the limits by ``check_pass``.
    """
    if len(profile.passes) < 2:
        return
    total = math.fsum(pass_dose(spec, limits) for spec in profile.passes)
    if not total <= limits.max_dose_j_mm2:
        raise PlanError(
            f"Together the {len(profile.passes)} passes of the profile {profile.name!r} would "
            f"put up to {total!r} J per square millimetre into the part where they all mark, "
            f"above the limit max_dose_j_mm2 of {limits.max_dose_j_mm2!r}."
        )


def _region_inside_window(artwork: Artwork, jig: JigCalibration) -> Region:
    """The artwork's filled area, checked against the face size and the engrave window."""
    from laserstation.geometry.region import Region  # noqa: PLC0415  (loads numpy and shapely)

    if (artwork.face_width_mm, artwork.face_height_mm) != (jig.face_width_mm, jig.face_height_mm):
        raise ArtworkError(
            f"The artwork is drawn for a face of {value_text(artwork.face_width_mm)} x "
            f"{value_text(artwork.face_height_mm)} mm, but the jig holds a face of "
            f"{value_text(jig.face_width_mm)} x {value_text(jig.face_height_mm)} mm."
        )
    try:
        region = Region.from_artwork(artwork)
    except ValueError as failure:
        raise ArtworkError(f"The artwork cannot be filled: {failure}.") from failure
    if region.is_empty:
        raise ArtworkError("The artwork has nothing to engrave: its filled area is empty.")
    bounds = region.bounds
    window = jig.engrave_window_mm
    inside = (
        window[0] <= bounds[0]
        and window[1] <= bounds[1]
        and bounds[2] <= window[2]
        and bounds[3] <= window[3]
    )
    if not inside:
        raise ArtworkError(
            f"The artwork covers {bounds!r} mm of the face, outside the engrave window "
            f"{window!r} mm."
        )
    return region


def _hatch_lines(region: Region, spec: PassSpec) -> tuple[tuple[Point, Point], ...]:
    try:
        return hatch(region, spec.line_spacing_mm, spec.angle_deg, spec.bidirectional)
    except ValueError as failure:
        raise PlanError(f"Pass {spec.name!r} cannot be hatched: {failure}.") from failure


def _to_field(to_field: FaceToField, face_points: Sequence[Point]) -> tuple[Point, ...]:
    try:
        return to_field.points(face_points)
    except ValueError as failure:
        raise PlanError(
            f"A point of the plan cannot be placed in the field: {failure}."
        ) from failure


def _check_field_window(field: FieldCalibration) -> None:
    if not _is_box(field.window_mm):
        raise PlanError(
            f"The field window {value_text(field.window_mm)} mm is not a box of finite numbers "
            "with "
            "each minimum below its maximum."
        )


def _check_in_field(point: Point, window: Bounds, what: str) -> None:
    x, y = point
    min_x, min_y, max_x, max_y = window
    if not (min_x <= x <= max_x and min_y <= y <= max_y):
        raise PlanError(
            f"{what} at ({x!r}, {y!r}) mm in the field, outside the field window {window!r} mm."
        )


def _float_params(params: LaserParams) -> LaserParams:
    return LaserParams(
        power_pct=float(params.power_pct),
        speed_mm_s=float(params.speed_mm_s),
        frequency_khz=float(params.frequency_khz),
        pulse_width_ns=None,
    )


def _measure(passes: Sequence[PlanPass]) -> tuple[Bounds, float, float, float]:
    """Bounding box, mark length, jump length and marking time of a plan's passes.

    ``make_plan``, ``plan_from_json`` and ``check_plan`` all use this one function, so a
    plan read back from a file gives bit-identical figures.
    """
    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    mark_length = jump_length = mark_seconds = 0.0
    position = FIELD_CENTRE
    for plan_pass in passes:
        pass_length = 0.0
        for path in plan_pass.paths:
            points = path.points
            jump_length += math.dist(position, points[0])
            for start, end in itertools.pairwise(points):
                pass_length += math.dist(start, end)
            for x, y in points:
                min_x, max_x = min(min_x, x), max(max_x, x)
                min_y, max_y = min(min_y, y), max(max_y, y)
            position = points[-1]
        mark_length += pass_length
        mark_seconds += pass_length / plan_pass.params.speed_mm_s
    jump_length += math.dist(position, FIELD_CENTRE)
    return (min_x, min_y, max_x, max_y), mark_length, jump_length, mark_seconds


# ------------------------------------------------------------ the station's own check


def check_plan(
    plan: CompiledPlan, limits: PlanLimits, field: FieldCalibration, *, dark_trial: bool = False
) -> None:
    """Raise ``PlanError`` unless ``plan`` keeps every limit, whoever made it.

    The worker child makes plans and is not trusted, so the station checks each plan it
    hands back with this function before the job is offered (station-addendum, section 4).
    It reads only the plan, the limits and the field window, and uses only the standard
    library, so nothing in it can crash the way the geometry library might. It refuses:

    - a plan that is not whole and self-consistent (what ``plan_from_json`` checks: types,
      finite numbers, the digest, the bounding box and both lengths);
    - more than ``max_paths`` paths or ``max_mark_length_mm`` of line;
    - a pass whose power, frequency or speed is outside the limits, that asks for a pulse
      width, or that puts more than ``max_line_energy_j_mm`` on each millimetre of line;
    - a mark point or preview corner outside ``field.window_mm``;
    - an ``est_seconds`` other than the time worked out again with this station's
      ``jump_speed_mm_s``, or above ``max_seconds``;
    - a hatch over ``max_dose_j_mm2``. A plan carries no line spacing, so a pass made only of
      parallel straight lines is taken to be a hatch, and its spacing is measured from the
      lines: the smallest distance across between two neighbouring lines. Lines that lie on
      top of each other along any stretch are refused outright;
    - passes whose marks come within ``OVERLAP_REACH_MM`` of each other and together put more
      than ``max_dose_j_mm2`` into the part, each counted as in ``pass_dose`` (with the
      measured spacing for a hatch);
    - a plan whose passes are so many and so close together that checking them would take
      more than ``MAX_OVERLAP_WORK`` comparisons.

    Doses worked out from a measured spacing may exceed ``max_dose_j_mm2`` by
    ``MEASURE_SLACK``, because the plan's coordinates are rounded.

    What it does not see: a pass that is not made of parallel straight lines (an outline,
    label strokes) is taken to mark each place once. A pass like that which runs over its
    own line again, or lays lines closer together than a spot, is not caught here.

    **The dark-mark trial.** ``dark_trial`` is the caller's word, never the plan's: the
    station passes True only for a local test job whose stored grid spec asks for the trial
    (``testgrid.check_grid_job``). A plan whose own ``dark_trial`` flag differs from it is
    refused, either way round, so a plan cannot claim the raised cap for itself and a
    caller that does not know about the trial refuses every such plan. With True, a hatch
    (a pass of parallel straight lines, on at least two lines) may put up to
    ``DARK_TRIAL_MAX_DOSE_J_MM2`` into the part and ``DARK_TRIAL_MAX_LINE_ENERGY_J_MM`` on
    each millimetre of line, and passes that mark the same place may together put in
    ``DARK_TRIAL_PASSES_PER_PLACE`` times that dose. Every other limit is unchanged, and a
    pass that is not a hatch keeps ``max_line_energy_j_mm``.
    """
    if type(dark_trial) is not bool:
        raise PlanError("Whether a plan is checked as a dark-mark trial must be true or false.")
    check_limits(limits)
    _check_field_window(field)
    bounds, _, jump_length, mark_seconds = _check_plan(plan)
    if plan.dark_trial != dark_trial:
        if plan.dark_trial:
            raise PlanError(
                "The plan says it is a dark-mark trial with a raised dose cap, but this job "
                "is not one."
            )
        raise PlanError("This job is a dark-mark trial, but its plan does not say so.")

    path_count = sum(len(plan_pass.paths) for plan_pass in plan.passes)
    if path_count > limits.max_paths:
        raise PlanError(
            f"The plan has {path_count} paths, above the limit max_paths of {limits.max_paths}."
        )
    for plan_pass in plan.passes:
        where = f"Pass {plan_pass.name!r}"
        _check_params(plan_pass.params, limits, where)
        if not dark_trial:
            _check_line_energy(plan_pass.params, limits, where)

    window = field.window_mm
    min_x, min_y, max_x, max_y = bounds
    if not (
        window[0] <= min_x and window[1] <= min_y and max_x <= window[2] and max_y <= window[3]
    ):
        raise PlanError(
            f"The plan marks across {bounds!r} mm in the field, outside the field window "
            f"{window!r} mm."
        )
    for corner in plan.preview:
        _check_in_field(corner, window, "The preview has a corner")
    for ring in plan.preview_contours:
        for point in ring:
            _check_in_field(point, window, "A preview contour has a point")
    if not plan.mark_length_mm <= limits.max_mark_length_mm:
        raise PlanError(
            f"The plan marks {plan.mark_length_mm!r} mm of line, above the limit "
            f"max_mark_length_mm of {limits.max_mark_length_mm!r} mm."
        )

    est_seconds = mark_seconds + jump_length / limits.jump_speed_mm_s
    if plan.est_seconds != est_seconds:
        raise PlanError(
            f"The plan says it takes {plan.est_seconds!r} s, but its paths take "
            f"{est_seconds!r} s at this station's jump speed of {limits.jump_speed_mm_s!r} mm/s."
        )
    if not est_seconds <= limits.max_seconds:
        raise PlanError(
            f"The plan would take about {est_seconds!r} s, above the limit max_seconds of "
            f"{limits.max_seconds!r} s."
        )

    pass_segments = [_segments(plan_pass) for plan_pass in plan.passes]
    if not dark_trial:
        doses = [
            _measured_pass_dose(plan_pass, limits, segments)
            for plan_pass, segments in zip(plan.passes, pass_segments, strict=True)
        ]
        _check_overlapping_passes(plan.passes, doses, limits, pass_segments=pass_segments)
        return
    doses = [
        _measured_dark_trial_dose(plan_pass, limits, segments)
        for plan_pass, segments in zip(plan.passes, pass_segments, strict=True)
    ]
    _check_overlapping_passes(
        plan.passes,
        doses,
        limits,
        most=DARK_TRIAL_PASSES_PER_PLACE * DARK_TRIAL_MAX_DOSE_J_MM2,
        what=(
            f"the dark-mark trial's limit of {DARK_TRIAL_PASSES_PER_PLACE} passes of "
            f"{DARK_TRIAL_MAX_DOSE_J_MM2!r}"
        ),
        pass_segments=pass_segments,
    )


def measured_pass_dose(plan_pass: PlanPass, limits: PlanLimits) -> float:
    """The dose ``plan_pass`` puts into the part, checked against the station's ordinary caps."""
    _check_line_energy(plan_pass.params, limits, f"Pass {plan_pass.name!r}")
    return _measured_pass_dose(plan_pass, limits, _segments(plan_pass))


def _measured_pass_dose(
    plan_pass: PlanPass, limits: PlanLimits, segments: Sequence[_Segment] | None = None
) -> float:
    """``pass_dose`` of a plan pass, with a hatch's spacing measured from its lines."""
    where = f"Pass {plan_pass.name!r}"
    energy = line_energy(plan_pass.params, limits)
    line = _line_dose(energy, limits)
    if segments is None:
        segments = _segments(plan_pass)
    spacing = _measured_spacing(segments) if segments else None
    if spacing is None:
        return line
    if spacing == 0.0:
        raise PlanError(
            f"{where} marks some of its lines on top of each other, so those lines would be "
            "marked twice."
        )
    dose = energy / spacing
    if not dose <= limits.max_dose_j_mm2 * (1.0 + MEASURE_SLACK):
        raise PlanError(
            f"{where} lays its lines {spacing!r} mm apart, so it would put {dose!r} J per "
            f"square millimetre into the part, above the limit max_dose_j_mm2 of "
            f"{limits.max_dose_j_mm2!r}."
        )
    return max(dose, line)


def _measured_dark_trial_dose(
    plan_pass: PlanPass, limits: PlanLimits, segments: Sequence[_Segment] | None = None
) -> float:
    """``_measured_pass_dose`` for a plan checked as a dark-mark trial.

    A hatch, taken here to be parallel straight lines on at least two different lines, is
    held to the trial's two constants. Any other pass (label strokes, a single line) is held
    to the station's own line energy limit, as in every other plan.
    """
    where = f"Pass {plan_pass.name!r}"
    energy = line_energy(plan_pass.params, limits)
    line = _line_dose(energy, limits)
    if segments is None:
        segments = _segments(plan_pass)
    spacing = _measured_spacing(segments) if segments else None
    if spacing == 0.0:
        raise PlanError(
            f"{where} marks some of its lines on top of each other, so those lines would be "
            "marked twice."
        )
    if spacing is None or not math.isfinite(spacing):
        _check_line_energy(plan_pass.params, limits, where)
        return line
    if not energy <= DARK_TRIAL_MAX_LINE_ENERGY_J_MM:
        raise PlanError(
            f"{where} would put {energy!r} J on each millimetre of line, above the dark-mark "
            f"trial's limit of {DARK_TRIAL_MAX_LINE_ENERGY_J_MM!r} J/mm."
        )
    dose = energy / spacing
    if not dose <= DARK_TRIAL_MAX_DOSE_J_MM2 * (1.0 + MEASURE_SLACK):
        raise PlanError(
            f"{where} lays its lines {spacing!r} mm apart, so it would put {dose!r} J per "
            f"square millimetre into the part, above the dark-mark trial's limit of "
            f"{DARK_TRIAL_MAX_DOSE_J_MM2!r}."
        )
    return max(dose, line)


def measured_pass_spacing(plan_pass: PlanPass) -> float | None:
    """The line spacing measured across ``plan_pass``'s segments, ``math.inf`` when it has
    no marks or lies on one line, ``0.0`` when lines overlap, or ``None`` when its segments
    are not all parallel."""
    segments = _segments(plan_pass)
    if not segments:
        return math.inf
    return _measured_spacing(segments)


def _segments(plan_pass: PlanPass) -> list[_Segment]:
    return [
        (x0, y0, x1, y1)
        for path in plan_pass.paths
        for (x0, y0), (x1, y1) in itertools.pairwise(path.points)
    ]


def _measured_spacing(segments: Sequence[_Segment]) -> float | None:
    """The line spacing of a pass made only of parallel straight segments.

    Returns None when the segments are not all parallel (or all have no length): the pass
    is then not a hatch. Returns 0.0 when two segments on one line overlap along it by more
    than ``_SAME_LINE_MM``, ``math.inf`` when every segment lies on one line, and otherwise
    the smallest distance across between two neighbouring lines.
    """
    longest = max(segments, key=lambda s: math.hypot(s[2] - s[0], s[3] - s[1]))
    length = math.hypot(longest[2] - longest[0], longest[3] - longest[1])
    if length == 0.0:
        return None
    along_x = (longest[2] - longest[0]) / length
    along_y = (longest[3] - longest[1]) / length
    lines = []
    for x0, y0, x1, y1 in segments:
        dx, dy = x1 - x0, y1 - y0
        if abs(dx * along_y - dy * along_x) > _PARALLEL * (math.hypot(dx, dy) + 1.0):
            return None
        across = ((y0 + y1) * along_x - (x0 + x1) * along_y) / 2.0
        start = x0 * along_x + y0 * along_y
        end = x1 * along_x + y1 * along_y
        lines.append((across, min(start, end), max(start, end)))
    lines.sort()

    gaps = []
    groups: list[list[tuple[float, float]]] = []
    previous = None
    for across, start, end in lines:
        if previous is None or across - previous > _SAME_LINE_MM:
            if previous is not None:
                gaps.append(across - previous)
            groups.append([])
        groups[-1].append((start, end))
        previous = across
    for pieces in groups:
        pieces.sort()
        reach = -math.inf
        for start, end in pieces:
            if start < reach - _SAME_LINE_MM:
                return 0.0
            reach = max(reach, end)
    return min(gaps, default=math.inf)


class _Work:
    """Counts the comparisons ``check_plan`` makes and gives up past ``MAX_OVERLAP_WORK``."""

    def __init__(self) -> None:
        self.done = 0

    def spend(self, amount: int) -> None:
        self.done += amount
        if self.done > MAX_OVERLAP_WORK:
            raise PlanError(
                "The plan has too many marks close together for the station to check that "
                f"their doses add up to no more than the limit (more than {MAX_OVERLAP_WORK} "
                "comparisons)."
            )


def _check_overlapping_passes(
    passes: Sequence[PlanPass],
    doses: Sequence[float],
    limits: PlanLimits,
    *,
    most: float | None = None,
    what: str | None = None,
    pass_segments: Sequence[list[_Segment]] | None = None,
) -> None:
    """Passes that mark the same place must not together put more than the limit into it.

    For each pass, the passes whose marks come within ``OVERLAP_REACH_MM`` of its own are
    added to it. That bounds every place: wherever several passes mark, each of them comes
    that close to all the others. Passes whose bounding boxes are that close are added up
    first; only when that is over the limit are their segments compared one by one.

    The limit is ``max_dose_j_mm2`` unless ``most`` gives another (the dark-mark trial),
    which ``what`` then names in the message.
    """
    marking = [index for index, plan_pass in enumerate(passes) if plan_pass.paths]
    if len(marking) < 2:
        return
    if most is None or what is None:
        most = limits.max_dose_j_mm2
        what = f"the limit max_dose_j_mm2 of {limits.max_dose_j_mm2!r}"
    ceiling = most * (1.0 + MEASURE_SLACK)
    work = _Work()
    if pass_segments is None:
        pass_segments = [_segments(plan_pass) for plan_pass in passes]
    boxes = {index: _box(pass_segments[index]) for index in marking}
    near = _near_boxes(marking, boxes, work)
    pieces: dict[int, list[tuple[_Segment, Bounds]]] = {}

    for index in marking:
        if math.fsum([doses[index], *(doses[other] for other in near[index])]) <= ceiling:
            continue
        together = [index]
        for other in sorted(near[index], key=lambda other: (-doses[other], other)):
            for one in (index, other):
                if one not in pieces:
                    pieces[one] = sorted(
                        (_segment_with_box(seg) for seg in pass_segments[one]),
                        key=lambda item: item[1][0],
                    )
            if not _marks_meet(pieces[index], boxes[index], pieces[other], boxes[other], work):
                continue
            together.append(other)
            total = math.fsum(doses[one] for one in together)
            if total > ceiling:
                names = ", ".join(repr(passes[one].name) for one in together)
                raise PlanError(
                    f"Passes {names} mark within {OVERLAP_REACH_MM} mm of each other and "
                    f"together would put up to {total!r} J per square millimetre into the "
                    f"part there, above {what}."
                )


def _near_boxes(
    marking: Sequence[int], boxes: dict[int, Bounds], work: _Work
) -> dict[int, list[int]]:
    """For each pass, the others whose bounding boxes come within ``OVERLAP_REACH_MM``."""
    near: dict[int, list[int]] = {index: [] for index in marking}
    order = sorted(marking, key=lambda index: (boxes[index][0], index))
    for position, index in enumerate(order):
        box = boxes[index]
        for other in order[position + 1 :]:
            other_box = boxes[other]
            if other_box[0] - box[2] > OVERLAP_REACH_MM:
                break
            work.spend(1)
            if _box_gap(box, other_box) <= OVERLAP_REACH_MM:
                near[index].append(other)
                near[other].append(index)
    return near


def _marks_meet(
    first: Sequence[tuple[_Segment, Bounds]],
    first_box: Bounds,
    second: Sequence[tuple[_Segment, Bounds]],
    second_box: Bounds,
    work: _Work,
) -> bool:
    """True if a segment of one pass comes within ``OVERLAP_REACH_MM`` of one of the other."""
    work.spend(len(first) + len(second))
    first_near = [item for item in first if _box_gap(item[1], second_box) <= OVERLAP_REACH_MM]
    second_near = [item for item in second if _box_gap(item[1], first_box) <= OVERLAP_REACH_MM]
    for segment, box in first_near:
        limit_x = box[2] + OVERLAP_REACH_MM
        checked = 0
        for other, other_box in second_near:
            checked += 1
            if other_box[0] > limit_x:
                break
            if _box_gap(box, other_box) > OVERLAP_REACH_MM:
                continue
            if _segment_distance(segment, other) <= OVERLAP_REACH_MM:
                work.spend(checked)
                return True
        work.spend(checked)
    return False


def _segment_with_box(segment: _Segment) -> tuple[_Segment, Bounds]:
    x0, y0, x1, y1 = segment
    return (
        segment,
        (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)),
    )


def _box(segments: Sequence[_Segment]) -> Bounds:
    x0, y0, x1, y1 = segments[0]
    min_x, max_x = (x0, x1) if x0 <= x1 else (x1, x0)
    min_y, max_y = (y0, y1) if y0 <= y1 else (y1, y0)
    for ax, ay, bx, by in segments[1:]:
        if ax < min_x:
            min_x = ax
        elif ax > max_x:
            max_x = ax
        if bx < min_x:
            min_x = bx
        elif bx > max_x:
            max_x = bx
        if ay < min_y:
            min_y = ay
        elif ay > max_y:
            max_y = ay
        if by < min_y:
            min_y = by
        elif by > max_y:
            max_y = by
    return (min_x, min_y, max_x, max_y)


def _box_gap(first: Bounds, second: Bounds) -> float:
    """How far apart two boxes are along x or y, whichever is more; negative if they meet."""
    return max(
        second[0] - first[2], first[0] - second[2], second[1] - first[3], first[1] - second[3]
    )


def _segment_distance(first: _Segment, second: _Segment) -> float:
    """The shortest distance between two segments."""
    a, b = (first[0], first[1]), (first[2], first[3])
    c, d = (second[0], second[1]), (second[2], second[3])
    if _turn(c, d, a) * _turn(c, d, b) < 0.0 and _turn(a, b, c) * _turn(a, b, d) < 0.0:
        return 0.0
    return min(
        _point_distance(a, c, d),
        _point_distance(b, c, d),
        _point_distance(c, a, b),
        _point_distance(d, a, b),
    )


def _turn(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _point_distance(point: Point, start: Point, end: Point) -> float:
    """The shortest distance from a point to a segment."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length2 = dx * dx + dy * dy
    if length2 == 0.0:
        return math.dist(point, start)
    t = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length2
    t = min(1.0, max(0.0, t))
    return math.dist(point, (start[0] + t * dx, start[1] + t * dy))


# ---------------------------------------------------------------------------- digest


def plan_digest(
    passes: Sequence[PlanPass],
    preview: Sequence[Point],
    preview_contours: Sequence[Sequence[Point]] = (),
) -> str:
    """Hex SHA-256 of the plan's canonical form.

    The canonical form is ASCII text, one line per item, each line ended by "\\n" and
    its fields separated by one tab:

    - first the line ``laserstation plan digest 1``;
    - for each pass, in order: ``pass``, the pass name written as a JSON string with every
      non-ASCII character escaped, then power_pct, speed_mm_s, frequency_khz, and the pulse
      width or the word ``none``;
    - after each pass line, one line per path of that pass, in order: ``path`` followed by
      x and y of each point in turn;
    - last, ``preview`` followed by x and y of each preview point in turn.

    Every number is written as ``repr(round(float(x), 4) + 0.0)``: rounded to 4 decimals,
    in Python's shortest exact form, with negative zero written as ``0.0``. Python writes
    floats the same way on every platform, so the same plan gives the same digest on
    Windows and on Linux arm64, and a value that differs only in the last bit after a
    rotation still agrees. A change of 0.0001 or more in any number, or any change of
    name, order, pass or path, changes the digest; a change smaller than 0.00005 may not.
    That is far below what the galvo can resolve (about 0.002 mm per step). The laser
    settings get no special precision: the limits keep power at 10 % or more, frequency at
    30 kHz or more and speed at 10 mm/s or more, so four decimals are always at least six
    significant figures of them.

    Raises ``PlanError`` for a number that is not finite or a name that is not text.
    """
    digest = hashlib.sha256()
    digest.update((_DIGEST_HEADER + "\n").encode("ascii"))
    for plan_pass in passes:
        if not isinstance(plan_pass.name, str):
            raise PlanError(f"A pass name of the plan is not text: {value_text(plan_pass.name)}.")
        params = plan_pass.params
        pulse = "none" if params.pulse_width_ns is None else _canonical(params.pulse_width_ns)
        fields = [
            "pass",
            json.dumps(plan_pass.name, ensure_ascii=True),
            _canonical(params.power_pct),
            _canonical(params.speed_mm_s),
            _canonical(params.frequency_khz),
            pulse,
        ]
        digest.update(("\t".join(fields) + "\n").encode("ascii"))
        for path in plan_pass.paths:
            digest.update(
                ("\t".join(["path", *_canonical_points(path.points)]) + "\n").encode("ascii")
            )
    digest.update(("\t".join(["preview", *_canonical_points(preview)]) + "\n").encode("ascii"))
    for ring in preview_contours:
        digest.update(
            ("\t".join(["preview_contour", *_canonical_points(ring)]) + "\n").encode("ascii")
        )
    return digest.hexdigest()


def _canonical(value: object) -> str:
    if not is_finite_number(value):
        raise PlanError(f"The plan holds {value_text(value)} where a finite number belongs.")
    return repr(round(float(value), 4) + 0.0)


def _canonical_points(points: Sequence[Point]) -> list[str]:
    fields = []
    for point in points:
        if len(point) != 2:
            raise PlanError(
                f"The plan holds a point that is not an (x, y) pair: {value_text(point)}."
            )
        fields.extend(_canonical(value) for value in point)
    return fields


# ------------------------------------------------------------------------------ JSON

_PLAN_KEYS = (
    "format",
    "job_id",
    "attempt",
    "material",
    "passes",
    "preview",
    "bounds_mm",
    "mark_length_mm",
    "jump_length_mm",
    "est_seconds",
    "digest",
)
DARK_TRIAL_KEY = "dark_trial"
"""Present in a plan file, and in a grid spec, only for a dark-mark trial, and then only as
JSON ``true``. It records the raised dose cap; it does not grant it (``check_plan``)."""
PREVIEW_CONTOURS_KEY = "preview_contours"
"""Present in a plan file only when the plan carries simplified design contours for the red-dot
preview, so every box-only plan's bytes are unchanged."""
_PASS_KEYS = ("name", "params", "paths")
_PARAM_KEYS = ("power_pct", "speed_mm_s", "frequency_khz", "pulse_width_ns")


def plan_to_json(plan: CompiledPlan) -> bytes:
    """The plan as compact ASCII JSON, the same bytes for the same plan on every platform.

    Raises ``PlanError`` if the plan is not one ``plan_from_json`` would accept: wrong
    types, a number that is not finite, a path of fewer than 2 or more than
    ``MAX_PATH_POINTS`` points, nothing to mark, or a digest, bounding box or length that
    does not match the passes.
    """
    _check_plan(plan)
    return _encode(plan)


def plan_from_json(data: bytes) -> CompiledPlan:
    """Read a plan written by ``plan_to_json``. Strict.

    Refuses, with ``PlanError``: anything that is not ASCII JSON, a repeated key, an
    unknown or missing key, a wrong type (a whole number where a decimal belongs, true for
    a number, a string for a number), NaN or an infinity, anything ``plan_to_json`` would
    refuse (see there), and bytes that are not exactly what ``plan_to_json`` writes for the
    plan they describe. The digest is computed again from the passes and the preview and
    must match.

    The file does not say what jump speed its ``est_seconds`` was worked out with, so here
    it is only required to be at least the marking time. It says nothing either way about
    the station's limits: the station checks those, and the time with its own jump speed,
    with ``check_plan``.
    """
    if not isinstance(data, bytes | bytearray):
        raise PlanError("A plan file must be read as bytes.")
    if len(data) > MAX_PLAN_JSON_BYTES:
        raise PlanError(
            f"The plan file is {len(data)} bytes, larger than the most a plan may be "
            f"({MAX_PLAN_JSON_BYTES} bytes)."
        )
    raw = bytes(data)
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as failure:
        raise PlanError("The plan file is not plain ASCII text.") from failure
    try:
        document = json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError) as failure:
        raise PlanError(f"The plan file is not valid JSON: {failure}.") from failure

    plan = _plan_from_document(document)
    _check_plan(plan)
    if _encode(plan) != raw:
        raise PlanError("The plan file is not in the exact form this station writes.")
    return plan


def _encode(plan: CompiledPlan) -> bytes:
    document = {
        "format": PLAN_FORMAT,
        "job_id": plan.job_id,
        "attempt": plan.attempt,
        "material": plan.material,
        "passes": [
            {
                "name": plan_pass.name,
                "params": {
                    "power_pct": float(plan_pass.params.power_pct),
                    "speed_mm_s": float(plan_pass.params.speed_mm_s),
                    "frequency_khz": float(plan_pass.params.frequency_khz),
                    "pulse_width_ns": None,
                },
                "paths": [_json_points(path.points) for path in plan_pass.paths],
            }
            for plan_pass in plan.passes
        ],
        "preview": _json_points(plan.preview),
        "bounds_mm": [float(value) for value in plan.bounds_mm],
        "mark_length_mm": float(plan.mark_length_mm),
        "jump_length_mm": float(plan.jump_length_mm),
        "est_seconds": float(plan.est_seconds),
        "digest": plan.digest,
    }
    if plan.dark_trial:
        # Written only for a dark-mark trial, so every other plan's bytes are unchanged.
        document[DARK_TRIAL_KEY] = True
    if plan.preview_contours:
        # Written only when non-empty, so box-only plans stay byte-identical.
        document[PREVIEW_CONTOURS_KEY] = [_json_points(ring) for ring in plan.preview_contours]
    text = json.dumps(document, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return text.encode("ascii")


def _json_points(points: Sequence[Point]) -> list[list[float]]:
    return [[float(x), float(y)] for x, y in points]


def _check_plan(plan: CompiledPlan) -> tuple[Bounds, float, float, float]:
    """Raise ``PlanError`` unless ``plan`` is a whole, self-consistent plan.

    Returns what ``_measure`` gives for its passes, which the plan's own figures match.
    """
    if not isinstance(plan, CompiledPlan):
        raise PlanError("The object given is not a plan.")
    if not isinstance(plan.job_id, str) or not isinstance(plan.material, str):
        raise PlanError("The plan's job id and material must be text.")
    if type(plan.dark_trial) is not bool:
        raise PlanError("The plan must say true or false for being a dark-mark trial.")
    if not (type(plan.attempt) is int and plan.attempt >= 1):
        raise PlanError(
            f"The plan's attempt {value_text(plan.attempt)} is not a whole number of 1 or more."
        )
    if not isinstance(plan.passes, tuple | list) or not plan.passes:
        raise PlanError("The plan has no passes.")

    path_count = 0
    for index, plan_pass in enumerate(plan.passes):
        if not isinstance(plan_pass, PlanPass):
            raise PlanError(f"Pass {index} of the plan is not a plan pass.")
        if not isinstance(plan_pass.name, str):
            raise PlanError(f"Pass {index} of the plan has a name that is not text.")
        _check_plan_params(plan_pass.params, index)
        if not isinstance(plan_pass.paths, tuple | list):
            raise PlanError(f"Pass {index} of the plan has no list of paths.")
        for path in plan_pass.paths:
            if not isinstance(path, MarkPath):
                raise PlanError(f"Pass {index} of the plan holds something that is not a path.")
            _check_points(path.points, 2, MAX_PATH_POINTS, f"A path of pass {index}")
        path_count += len(plan_pass.paths)
    if path_count == 0:
        raise PlanError("The plan has nothing to mark.")
    _check_points(plan.preview, 3, MAX_PATH_POINTS, "The preview")
    _check_preview_contours(plan.preview_contours)

    if not (isinstance(plan.digest, str) and _HEX_DIGEST.fullmatch(plan.digest)):
        raise PlanError("The plan's digest is not 64 lowercase hex characters.")
    if plan.digest != plan_digest(plan.passes, plan.preview, plan.preview_contours):
        raise PlanError("The plan's digest does not match its passes and preview.")

    measured = _measure(plan.passes)
    bounds, mark_length, jump_length, mark_seconds = measured
    if not (isinstance(plan.bounds_mm, tuple | list) and tuple(plan.bounds_mm) == bounds):
        raise PlanError(
            f"The plan's bounds {value_text(plan.bounds_mm)} are not the bounds of its paths, "
            f"{bounds!r}."
        )
    if plan.mark_length_mm != mark_length:
        raise PlanError(
            f"The plan's mark length of {value_text(plan.mark_length_mm)} mm is not the length "
            f"of its paths, {mark_length!r} mm."
        )
    if plan.jump_length_mm != jump_length:
        raise PlanError(
            f"The plan's jump length of {value_text(plan.jump_length_mm)} mm is not the "
            f"distance between its paths, {jump_length!r} mm."
        )
    est = plan.est_seconds
    if not (is_finite_number(est) and est >= mark_seconds):
        raise PlanError(
            f"The plan's estimated time of {value_text(est)} s is not a finite time at least as "
            f"long as its marking alone, {mark_seconds!r} s."
        )
    return measured


def _check_plan_params(params: LaserParams, index: int) -> None:
    if not isinstance(params, LaserParams):
        raise PlanError(f"Pass {index} of the plan has no laser settings.")
    values = (params.power_pct, params.speed_mm_s, params.frequency_khz)
    if not all(is_finite_number(value) for value in values):
        raise PlanError(
            f"Pass {index} of the plan has a laser setting that is not a finite number."
        )
    if not (0 < params.power_pct <= 100 and params.speed_mm_s > 0 and params.frequency_khz > 0):
        raise PlanError(
            f"Pass {index} of the plan has a power outside 0 to 100 %, or a speed or "
            "frequency that is not above zero."
        )
    if params.pulse_width_ns is not None:
        raise PlanError(
            f"Pass {index} of the plan asks for a pulse width, which this station never sets."
        )


def _check_points(points: object, fewest: int, most: int, what: str) -> None:
    if not isinstance(points, tuple | list) or not fewest <= len(points) <= most:
        raise PlanError(f"{what} must have between {fewest} and {most} points.")
    for point in points:
        if not (isinstance(point, tuple | list) and len(point) == 2):
            raise PlanError(
                f"{what} holds a point that is not an (x, y) pair: {value_text(point)}."
            )
        if not all(is_finite_number(value) for value in point):
            raise PlanError(
                f"{what} holds a point that is not two finite numbers: {value_text(point)}."
            )


def _check_preview_contours(contours: object) -> None:
    if not isinstance(contours, tuple | list):
        raise PlanError("The plan's preview contours must be a list of rings.")
    if len(contours) > MAX_PREVIEW_CONTOURS:
        raise PlanError(
            f"The plan has {len(contours)} preview contours; at most {MAX_PREVIEW_CONTOURS} "
            "are allowed."
        )
    total_jumps = 0
    for index, ring in enumerate(contours):
        _check_points(ring, 3, MAX_PREVIEW_CONTOUR_JUMPS, f"Preview contour {index}")
        total_jumps += len(ring) + 1
    if total_jumps > MAX_PREVIEW_CONTOUR_JUMPS:
        raise PlanError(
            f"The plan's preview contours need {total_jumps} jumps; at most "
            f"{MAX_PREVIEW_CONTOUR_JUMPS} are allowed."
        )


def _plan_from_document(document: object) -> CompiledPlan:
    """Build a plan from parsed JSON, checking every key and every type on the way."""
    dark_trial = False
    preview_contours: tuple[tuple[Point, ...], ...] = ()
    if type(document) is dict and DARK_TRIAL_KEY in document:
        if document[DARK_TRIAL_KEY] is not True:
            raise PlanError(
                f"The plan file's {DARK_TRIAL_KEY} must be true or left out, not "
                f"{value_text(document[DARK_TRIAL_KEY])}."
            )
        dark_trial = True
        document = {key: value for key, value in document.items() if key != DARK_TRIAL_KEY}
    if type(document) is dict and PREVIEW_CONTOURS_KEY in document:
        raw_contours = document[PREVIEW_CONTOURS_KEY]
        if type(raw_contours) is not list or not raw_contours:
            raise PlanError(
                f"The plan file's {PREVIEW_CONTOURS_KEY} must be a non-empty list of rings or "
                "left out."
            )
        preview_contours = tuple(
            _json_points_in(ring, f"Preview contour {index} of the plan file")
            for index, ring in enumerate(raw_contours)
        )
        document = {key: value for key, value in document.items() if key != PREVIEW_CONTOURS_KEY}
    top = _json_object(document, _PLAN_KEYS, "The plan file")
    if top["format"] != PLAN_FORMAT:
        raise PlanError(
            f"The plan file's format {value_text(top['format'])} is not {PLAN_FORMAT!r}."
        )
    attempt = top["attempt"]
    if not (type(attempt) is int and attempt >= 1):
        raise PlanError(
            f"The plan file's attempt {value_text(attempt)} is not a whole number of 1 or more."
        )
    for key in ("job_id", "material", "digest"):
        if type(top[key]) is not str:
            raise PlanError(f"The plan file's {key} is not text.")
    if type(top["passes"]) is not list:
        raise PlanError("The plan file's passes are not a list.")

    passes = []
    for index, item in enumerate(top["passes"]):
        what = f"Pass {index} of the plan file"
        entry = _json_object(item, _PASS_KEYS, what)
        if type(entry["name"]) is not str:
            raise PlanError(f"{what} has a name that is not text.")
        params = _json_object(entry["params"], _PARAM_KEYS, f"The settings of {what.lower()}")
        if params["pulse_width_ns"] is not None:
            raise PlanError(f"{what} asks for a pulse width, which this station never sets.")
        if type(entry["paths"]) is not list:
            raise PlanError(f"{what} has paths that are not a list.")
        passes.append(
            PlanPass(
                name=entry["name"],
                params=LaserParams(
                    power_pct=_json_float(params["power_pct"], f"The power of {what.lower()}"),
                    speed_mm_s=_json_float(params["speed_mm_s"], f"The speed of {what.lower()}"),
                    frequency_khz=_json_float(
                        params["frequency_khz"], f"The frequency of {what.lower()}"
                    ),
                ),
                paths=tuple(
                    MarkPath(_json_points_in(path, f"A path of {what.lower()}"))
                    for path in entry["paths"]
                ),
            )
        )

    bounds = top["bounds_mm"]
    if not (type(bounds) is list and len(bounds) == 4):
        raise PlanError("The plan file's bounds_mm is not a list of four numbers.")
    return CompiledPlan(
        job_id=top["job_id"],
        attempt=attempt,
        material=top["material"],
        passes=tuple(passes),
        preview=_json_points_in(top["preview"], "The plan file's preview"),
        bounds_mm=tuple(_json_float(value, "The plan file's bounds_mm") for value in bounds),
        mark_length_mm=_json_float(top["mark_length_mm"], "The plan file's mark_length_mm"),
        jump_length_mm=_json_float(top["jump_length_mm"], "The plan file's jump_length_mm"),
        est_seconds=_json_float(top["est_seconds"], "The plan file's est_seconds"),
        digest=top["digest"],
        dark_trial=dark_trial,
        preview_contours=preview_contours,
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


def _json_float(value: object, what: str) -> float:
    if not (type(value) is float and math.isfinite(value)):
        raise PlanError(f"{what} is {value_text(value)}, not a finite decimal number.")
    return value


def _json_points_in(value: object, what: str) -> tuple[Point, ...]:
    if type(value) is not list:
        raise PlanError(f"{what} is not a list of points.")
    points = []
    for item in value:
        if not (type(item) is list and len(item) == 2):
            raise PlanError(
                f"{what} holds a point that is not a pair of numbers: {value_text(item)}."
            )
        points.append((_json_float(item[0], what), _json_float(item[1], what)))
    return tuple(points)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document: dict[str, object] = {}
    for key, value in pairs:
        if key in document:
            raise PlanError(f"The plan file repeats the key {key!r}.")
        document[key] = value
    return document


def _no_constant(name: str) -> float:
    raise PlanError(f"The plan file holds {name}, which is not a finite number.")


# --------------------------------------------------------------------------- helpers


def is_finite_number(value: object) -> bool:
    """True for an int or a float, not True or False, whose value is a finite float.

    A whole number too large for a float (10**400) is not: ``math.isfinite`` would raise
    ``OverflowError`` on it, and no limit can be compared with it as a float.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def value_text(value: object) -> str:
    """``repr(value)`` for a message, cut to at most 60 characters.

    The values in a message may come from a hostile file. Python will not write out a whole
    number of more than 4300 digits at all (it raises ``ValueError``), so such a number is
    described instead of written.
    """
    try:
        text = repr(value)
    except ValueError:
        return "a whole number too long to write out"
    return text if len(text) <= 60 else text[:57] + "..."


def _is_box(box: object) -> bool:
    """True for (min_x, min_y, max_x, max_y) of finite numbers with each min below its max."""
    if not (isinstance(box, tuple | list) and len(box) == 4):
        return False
    if not all(is_finite_number(value) for value in box):
        return False
    return box[0] < box[2] and box[1] < box[3]
