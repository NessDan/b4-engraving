"""The web page's child process: what is done with an upload, away from the server.

    python -P -m laserstation.web.child FOLDER

It reads ``FOLDER/request.json`` (``{"op", "params", "station"}``) and ``FOLDER/upload.svg``,
and writes ``FOLDER/result.json``, and ``FOLDER/profile.svg`` when a conversion succeeds. The
server (``web.runner``) starts one at a time, with a time limit; on Linux the child limits its
own address space first. A file built to crash or exhaust the converter takes down only this
process. It has no laser: it loads the geometry and the planner, nothing that reaches USB.

Two operations:

``inspect``
    The upload's natural size in millimetres and the paint colours it uses. The size comes
    from the root's ``width`` and ``height`` (px when no unit, 96 px to the inch), else from its
    ``viewBox`` taken as px; a size in percent, or neither, is refused. The colours are found
    by converting a copy with a 1 mm black square drawn first, which ``normalize`` then reports
    every other colour against (owed after Part D: a public colour scan in ``normalize``).

``convert``
    The upload placed on the face: its own root becomes a nested ``<svg>`` of the given width
    and height, centred on (``cx_mm``, ``cy_mm``) and turned ``rotation_deg`` clockwise, inside
    a root in face millimetres. That is converted with ``normalize_svg`` in the chosen colours,
    checked with ``parse_profile_svg`` against the station's face and engrave window, and,
    with a material, planned with ``make_plan`` for the time estimate. A refusal at any step is
    the converter's, the profile's or the planner's own sentence, passed on unchanged.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from xml.etree import ElementTree

from laserstation.errors import ArtworkError, PlanError
from laserstation.geometry.normalize import MAX_INPUT_BYTES, normalize_paths, normalize_svg
from laserstation.geometry.profile import ProfileLimits, parse_profile_svg
from laserstation.jobs.planner import (
    PlanLimits,
    hatch_dose,
    line_energy,
    make_plan,
    pass_dose,
)
from laserstation.jobs.testgrid import (
    AXIS_NAMES,
    GridAxis,
    GridSpec,
    grid_bounds,
    grid_preview_geometry,
    grid_spec_to_json,
    make_test_grid,
)
from laserstation.model import (
    FieldCalibration,
    JigCalibration,
    Job,
    JobState,
    LaserParams,
    MaterialProfile,
    PassSpec,
)
from laserstation.spool import check_passes
from laserstation.web.stationfile import StationSettings

HIGH_DOSE_WARN_J_MM2 = 1.5
"""Dose above which the UI shows a non-blocking amber warning (use extraction, check focus)."""
LONG_JOB_WARN_S = 300.0
"""Duration above which the UI shows a non-blocking amber reminder."""

REQUEST_NAME = "request.json"
UPLOAD_NAME = "upload.svg"
RESULT_NAME = "result.json"
PROFILE_NAME = "profile.svg"
MEMORY_LIMIT_BYTES = 800 * 1024 * 1024
"""On Linux. Not measured on the Pi: the station's worker uses 600 MB for the same libraries
without svgelements."""
WHITE_FROM = 0xE6
"""A colour with every channel at least this light is not engraved unless chosen."""
SCAN_SIZE_MM = 40.0
"""The colour scan places the upload this large: its colours do not depend on its size."""

SVG_NS = "http://www.w3.org/2000/svg"
_SVG = "{" + SVG_NS + "}"
_PX_PER = {"px": 1.0, "mm": 96 / 25.4, "cm": 96 / 2.54, "in": 96.0, "pt": 96 / 72, "pc": 16.0}
_PX_PER["q"] = 96 / 101.6
_LENGTH = re.compile(r"\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([a-zA-Z%]*)\s*")
_COLOUR = re.compile(r"#[0-9a-f]{6}")
_PAINT_KEY = re.compile(r"(?:fill|stroke) (#[0-9a-f]{6})")


# ------------------------------------------------------------------------ the two operations


def inspect_upload(data: bytes, settings: StationSettings) -> dict[str, object]:
    """The upload's natural size and colours. Raises ArtworkError with one sentence."""
    root = _read(data)
    width_mm, height_mm = natural_size_mm(root)
    face_w, face_h = settings.face_mm
    scale = SCAN_SIZE_MM / max(width_mm, height_mm)
    placement = {
        "cx_mm": face_w / 2,
        "cy_mm": face_h / 2,
        "width_mm": width_mm * scale,
        "height_mm": height_mm * scale,
        "rotation_deg": 0.0,
    }
    wrapped = wrap(root, placement, settings.face_mm, black_square=True)
    _paths, report = normalize_paths(
        wrapped,
        face_width_mm=face_w,
        face_height_mm=face_h,
        engrave_colors=frozenset({"#000000"}),
    )
    colours = {
        match.group(1)
        for reason, _count in report.ignored
        if (match := _PAINT_KEY.fullmatch(reason)) is not None
    }
    if report.engraved_shapes > 1:  # the black square is one
        colours.add("#000000")
    ordered = sorted(colours)
    return {
        "width_mm": width_mm,
        "height_mm": height_mm,
        "colours": ordered,
        "default_colours": [c for c in ordered if not _is_white(c)],
    }


def convert_upload(
    data: bytes, params: Mapping[str, object], settings: StationSettings
) -> tuple[dict[str, object], bytes | None]:
    """The upload placed and converted: (result, profile bytes or None when refused)."""
    result: dict[str, object] = {
        "refusal": None,
        "sha256": None,
        "paths": [],
        "engraved_shapes": 0,
        "ignored": [],
        "bounds_mm": None,
        "estimate_s": None,
        "mark_length_mm": None,
        "pass_count": 0,
        "total_dose_j_mm2": None,
        "max_line_energy_j_mm": None,
        "warnings": [],
    }
    colours = params["colours"]
    if not isinstance(colours, list) or not colours:
        result["refusal"] = "Choose at least one colour to engrave."
        return result, None
    if not all(isinstance(c, str) and _COLOUR.fullmatch(c) for c in colours):
        result["refusal"] = "A colour to engrave is not written as #rrggbb."
        return result, None
    face_w, face_h = settings.face_mm
    try:
        wrapped = wrap(_read(data), params, settings.face_mm, black_square=False)
        profile, report = normalize_svg(
            wrapped,
            face_width_mm=face_w,
            face_height_mm=face_h,
            engrave_colors=frozenset(colours),
        )
    except ArtworkError as error:
        result["refusal"] = str(error)
        return result, None
    result["paths"] = _profile_paths(profile)
    result["engraved_shapes"] = report.engraved_shapes
    result["ignored"] = [[reason, count] for reason, count in report.ignored]
    result["bounds_mm"] = None if report.bounds_mm is None else list(report.bounds_mm)
    limits = ProfileLimits(
        face_width_mm=face_w, face_height_mm=face_h, engrave_window_mm=settings.engrave_window_mm
    )
    try:
        artwork = parse_profile_svg(profile, limits)
        material = params.get("material")
        raw_passes = params.get("passes")
        if raw_passes is not None or (
            isinstance(material, str) and settings.material(material) is not None
        ):
            job, chosen, jig, field, plan_limits = _plan_inputs(
                settings,
                material if isinstance(material, str) else "custom",
                artwork.sha256,
                raw_passes=raw_passes,
            )
            plan = make_plan(job, artwork, chosen, jig, field, plan_limits)
            total_dose = math.fsum(pass_dose(p, plan_limits) for p in chosen.passes)
            max_line = max(line_energy(p.params, plan_limits) for p in chosen.passes)
            result["estimate_s"] = round(plan.est_seconds, 1)
            result["mark_length_mm"] = round(plan.mark_length_mm, 1)
            result["pass_count"] = len(chosen.passes)
            result["total_dose_j_mm2"] = round(total_dose, 3)
            result["max_line_energy_j_mm"] = round(max_line, 4)
            result["warnings"] = _energy_warnings(total_dose, plan.est_seconds)
    except (ArtworkError, PlanError, ValueError) as error:
        result["refusal"] = str(error)
        return result, None
    result["sha256"] = hashlib.sha256(profile).hexdigest()
    return result, profile


def check_testgrid(
    params: Mapping[str, object], settings: StationSettings
) -> tuple[dict[str, object], bytes | None]:
    """Validate, auto-center, and preview a 2-axis parameter sweep test grid."""
    result: dict[str, object] = {
        "refusal": None,
        "sha256": None,
        "test_spec": None,
        "grid_id": "",
        "origin_mm": None,
        "bounds_mm": None,
        "cell_count": 0,
        "rows": None,
        "columns": None,
        "cells": [],
        "label_strokes": [],
        "estimate_s": None,
        "min_dose_j_mm2": None,
        "max_dose_j_mm2": None,
        "max_line_energy_j_mm": None,
        "warnings": [],
    }
    try:
        jig, field, plan_limits = _calibration_inputs(settings)
        spec = _build_grid_spec(params, jig, plan_limits)
        spec_json = grid_spec_to_json(spec)
        squares, strokes = grid_preview_geometry(spec)
        svg = _grid_thumbnail_svg(spec, squares, strokes, settings.face_mm)
        sha256 = hashlib.sha256(svg).hexdigest()
        material = params.get("material")
        mat_name = material if isinstance(material, str) and material else "custom"
        probe = Job(
            id="web-grid-preview",
            attempt=1,
            source="backend",
            kind="test",
            label=spec.grid_id,
            order_ref="web",
            material=mat_name,
            artwork_sha256=sha256,
            state=JobState.QUEUED,
            created_at="",
        )
        plan = make_test_grid(probe, spec, jig, field, plan_limits)
        bounds = grid_bounds(spec)
        cells_out, min_dose, max_dose, max_le = _grid_cells_summary(spec, squares, plan_limits)
        result.update(
            sha256=sha256,
            test_spec=spec_json,
            grid_id=spec.grid_id,
            origin_mm=[round(spec.origin_face_mm[0], 2), round(spec.origin_face_mm[1], 2)],
            bounds_mm=[round(v, 2) for v in bounds],
            cell_count=len(cells_out),
            rows={"name": spec.rows.name, "values": list(spec.rows.values)},
            columns={"name": spec.columns.name, "values": list(spec.columns.values)},
            cells=cells_out,
            label_strokes=[_polyline_d(stroke) for stroke in strokes],
            estimate_s=round(plan.est_seconds, 1),
            min_dose_j_mm2=round(min_dose, 3),
            max_dose_j_mm2=round(max_dose, 3),
            max_line_energy_j_mm=round(max_le, 4),
            warnings=_energy_warnings(max_dose, plan.est_seconds),
        )
        return result, svg
    except (ArtworkError, PlanError, ValueError, TypeError) as error:
        result["refusal"] = str(error)
        return result, None


# ----------------------------------------------------------------------------- the pieces


def natural_size_mm(root: ElementTree.Element) -> tuple[float, float]:
    """The root's size in millimetres, as a browser would draw it at 96 px to the inch."""
    view_box = _view_box(root)
    width = _length_px(root.get("width"), "width")
    height = _length_px(root.get("height"), "height")
    if width is None and height is None:
        if view_box is None:
            raise ArtworkError(
                "The file gives neither its size nor a viewBox, so its size is unknown."
            )
        width, height = view_box[2], view_box[3]
    elif width is None or height is None:
        if view_box is None:
            raise ArtworkError("The file gives only one of its width and height, and no viewBox.")
        aspect = view_box[2] / view_box[3]
        width = height * aspect if width is None else width  # type: ignore[operator]
        height = width / aspect if height is None else height
    if not (width > 0 and height > 0):
        raise ArtworkError("The file's width and height must be more than zero.")
    return width * 25.4 / 96, height * 25.4 / 96


def wrap(
    root: ElementTree.Element,
    placement: Mapping[str, object],
    face_mm: tuple[float, float],
    *,
    black_square: bool,
) -> bytes:
    """A file in face millimetres with ``root`` placed on it, for ``normalize``."""
    if root.get("transform") is not None:
        raise ArtworkError("The file's outermost <svg> has a transform, which is not accepted.")
    cx, cy, width, height, turn = (
        _finite(placement, key)
        for key in ("cx_mm", "cy_mm", "width_mm", "height_mm", "rotation_deg")
    )
    if not (width > 0 and height > 0):
        raise ArtworkError("The artwork's width and height must be more than zero.")
    if _view_box(root) is None:
        px_w, px_h = (size * 96 / 25.4 for size in natural_size_mm(root))
        root.set("viewBox", f"0 0 {px_w!r} {px_h!r}")
    for name in ("x", "y"):
        root.attrib.pop(name, None)
    root.set("x", "0")
    root.set("y", "0")
    root.set("width", repr(width))
    root.set("height", repr(height))
    face_w, face_h = face_mm
    outer = ElementTree.Element(
        _SVG + "svg",
        {
            "width": f"{face_w!r}mm",
            "height": f"{face_h!r}mm",
            "viewBox": f"0 0 {face_w!r} {face_h!r}",
        },
    )
    if black_square:
        ElementTree.SubElement(
            outer,
            _SVG + "rect",
            {"x": "0", "y": "0", "width": "1", "height": "1", "fill": "#000000"},
        )
    group = ElementTree.SubElement(
        outer,
        _SVG + "g",
        {
            "transform": f"translate({cx!r} {cy!r}) rotate({turn!r}) "
            f"translate({-width / 2!r} {-height / 2!r})"
        },
    )
    group.append(root)
    return ElementTree.tostring(outer)


def _read(data: bytes) -> ElementTree.Element:
    if len(data) > MAX_INPUT_BYTES:
        raise ArtworkError(f"The file is larger than {MAX_INPUT_BYTES:,} bytes.")
    if b"<!ENTITY" in data:
        raise ArtworkError("The file declares XML entities, which are not accepted.")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise ArtworkError("The file is not well-formed XML.") from None
    if root.tag != _SVG + "svg":
        raise ArtworkError("The file is not an SVG drawing: its outermost element is not <svg>.")
    return root


def _length_px(text: str | None, name: str) -> float | None:
    if text is None:
        return None
    match = _LENGTH.fullmatch(text)
    if match is None:
        raise ArtworkError(f"The file's {name} is not a length.")
    number, unit = float(match.group(1)), match.group(2).lower()
    if unit == "%":
        raise ArtworkError(f"The file gives its {name} in percent, so its real size is unknown.")
    if unit not in _PX_PER and unit != "":
        raise ArtworkError(f"The file gives its {name} in {unit}, which has no fixed size.")
    return number * _PX_PER.get(unit, 1.0)


def _view_box(root: ElementTree.Element) -> tuple[float, float, float, float] | None:
    text = root.get("viewBox")
    if text is None:
        return None
    parts = [part for part in re.split(r"[\s,]+", text.strip()) if part]
    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        raise ArtworkError("The file's viewBox is not four numbers.") from None
    if len(numbers) != 4 or not all(math.isfinite(n) for n in numbers):
        raise ArtworkError("The file's viewBox is not four numbers.")
    if numbers[2] <= 0 or numbers[3] <= 0:
        raise ArtworkError("The file's viewBox has no width or no height.")
    return numbers[0], numbers[1], numbers[2], numbers[3]


def _finite(placement: Mapping[str, object], key: str) -> float:
    value = placement.get(key)
    if type(value) not in (int, float) or not math.isfinite(value):  # type: ignore[arg-type]
        raise ArtworkError(f"The placement's {key} is not a number.")
    return float(value)  # type: ignore[arg-type]


def _is_white(colour: str) -> bool:
    return all(int(colour[i : i + 2], 16) >= WHITE_FROM for i in (1, 3, 5))


def _profile_paths(profile: bytes) -> list[dict[str, str]]:
    root = ElementTree.fromstring(profile)
    return [
        {"d": element.get("d", ""), "fill_rule": element.get("fill-rule", "nonzero")}
        for element in root
        if element.tag == _SVG + "path"
    ]


def _energy_warnings(dose_j_mm2: float, est_seconds: float) -> list[str]:
    warnings: list[str] = []
    if dose_j_mm2 > HIGH_DOSE_WARN_J_MM2:
        warnings.append(
            f"High energy ({dose_j_mm2:.2f} J/mm\u00b2): marks deep or dark. "
            "Run with fume extraction and verify focus."
        )
    if est_seconds > LONG_JOB_WARN_S:
        mins = max(1, round(est_seconds / 60.0))
        warnings.append(f"Long job (~{mins} min): keep extraction running and stay nearby.")
    return warnings


def _calibration_inputs(
    settings: StationSettings,
) -> tuple[JigCalibration, FieldCalibration, PlanLimits]:
    face_w, face_h = settings.face_mm
    jig = JigCalibration(
        face_width_mm=face_w,
        face_height_mm=face_h,
        centre_mm=settings.jig_centre_mm,
        rotation_deg=settings.jig_rotation_deg,
        engrave_window_mm=settings.engrave_window_mm,
    )
    field_names = {f.name for f in dataclasses.fields(FieldCalibration)}
    field = FieldCalibration(
        **{
            key: tuple(value) if isinstance(value, list) else value
            for key, value in settings.field.items()
            if key in field_names
        }
    )
    limit_names = {f.name for f in dataclasses.fields(PlanLimits)}
    limits = PlanLimits(**{k: v for k, v in settings.plan_limits.items() if k in limit_names})
    return jig, field, limits


def _passes_from_param(raw_passes: object) -> tuple[PassSpec, ...]:
    checked = check_passes(raw_passes)
    specs: list[PassSpec] = []
    for item in checked:
        params = LaserParams(
            power_pct=float(item["power_pct"]),  # type: ignore[arg-type]
            speed_mm_s=float(item["speed_mm_s"]),  # type: ignore[arg-type]
            frequency_khz=float(item["frequency_khz"]),  # type: ignore[arg-type]
        )
        if item["kind"] == "hatch":
            specs.append(
                PassSpec(
                    name=str(item["name"]),
                    kind="hatch",
                    params=params,
                    line_spacing_mm=float(item["line_spacing_mm"]),  # type: ignore[arg-type]
                    angle_deg=float(item["angle_deg"]),  # type: ignore[arg-type]
                    bidirectional=bool(item["bidirectional"]),
                )
            )
        else:
            specs.append(PassSpec(name=str(item["name"]), kind="contour", params=params))
    return tuple(specs)


def _plan_inputs(
    settings: StationSettings,
    material_name: str,
    sha256: str,
    *,
    raw_passes: object = None,
) -> tuple[Job, MaterialProfile, JigCalibration, FieldCalibration, PlanLimits]:
    material = settings.material(material_name)
    if raw_passes is not None:
        passes = _passes_from_param(raw_passes)
    elif material is not None:
        passes = tuple(
            PassSpec(
                name=p.name,
                kind=p.kind,  # type: ignore[arg-type]
                params=LaserParams(
                    power_pct=p.power_pct, speed_mm_s=p.speed_mm_s, frequency_khz=p.frequency_khz
                ),
                line_spacing_mm=p.line_spacing_mm,
                angle_deg=p.angle_deg,
                bidirectional=p.bidirectional,
            )
            for p in material.passes
        )
    else:
        raise PlanError(f"The station has no settings for the material {material_name}.")
    profile = MaterialProfile(
        name=material_name,
        display_name=material.display_name if material is not None else material_name,
        lamp=(material.lamp or "gold") if material is not None else "gold",
        led_rgb=material.led_rgb if material is not None else (1.0, 0.8, 0.2),
        calibrated=True,
        passes=passes,
        calibration_note=material.calibration_note if material is not None else "",
    )
    jig, field, limits = _calibration_inputs(settings)
    job = Job(
        id="web-estimate",
        attempt=1,
        source="backend",
        kind="order",
        label="",
        order_ref="",
        material=material_name,
        artwork_sha256=sha256,
        state=JobState.QUEUED,
        created_at="",
    )
    return job, profile, jig, field, limits


def _build_grid_spec(
    params: Mapping[str, object], jig: JigCalibration, limits: PlanLimits
) -> GridSpec:
    grid_id = str(params.get("grid_id", "")).strip().upper()
    row_axis = str(params.get("row_axis", ""))
    col_axis = str(params.get("col_axis", ""))
    if row_axis not in AXIS_NAMES or col_axis not in AXIS_NAMES:
        raise PlanError(f"Axes must be chosen from {', '.join(AXIS_NAMES)}.")
    raw_rows = params.get("row_values")
    raw_cols = params.get("col_values")
    if not isinstance(raw_rows, list) or not isinstance(raw_cols, list):
        raise PlanError("Row and column values must be lists of numbers.")
    row_values = tuple(_finite_value(v, "row value") for v in raw_rows)
    col_values = tuple(_finite_value(v, "column value") for v in raw_cols)
    base_raw = params.get("base")
    if not isinstance(base_raw, Mapping):
        raise PlanError("The grid's base settings are missing.")
    base_params = LaserParams(
        power_pct=_finite_value(base_raw.get("power_pct"), "base power_pct"),
        speed_mm_s=_finite_value(base_raw.get("speed_mm_s"), "base speed_mm_s"),
        frequency_khz=_finite_value(base_raw.get("frequency_khz"), "base frequency_khz"),
    )
    base = PassSpec(
        name="fill",
        kind="hatch",
        params=base_params,
        line_spacing_mm=_finite_value(base_raw.get("line_spacing_mm"), "base line_spacing_mm"),
        angle_deg=_finite_value(base_raw.get("angle_deg", 45.0), "base angle_deg"),
        bidirectional=bool(base_raw.get("bidirectional", True)),
    )
    label_raw = params.get("label")
    if isinstance(label_raw, Mapping):
        label_params = LaserParams(
            power_pct=_finite_value(label_raw.get("power_pct"), "label power_pct"),
            speed_mm_s=_finite_value(label_raw.get("speed_mm_s"), "label speed_mm_s"),
            frequency_khz=_finite_value(label_raw.get("frequency_khz"), "label frequency_khz"),
        )
    else:
        lbl_power = max(
            limits.min_power_pct, min(base_params.power_pct, 60.0, limits.max_power_pct)
        )
        lbl_speed = min(
            limits.max_speed_mm_s, max(base_params.speed_mm_s, 1000.0, limits.min_speed_mm_s)
        )
        lbl_freq = max(
            limits.min_frequency_khz, min(base_params.frequency_khz, limits.max_frequency_khz)
        )
        label_params = LaserParams(
            power_pct=lbl_power, speed_mm_s=lbl_speed, frequency_khz=lbl_freq
        )
    cell_mm = _finite_value(params.get("cell_mm", 5.0), "cell_mm")
    gap_mm = _finite_value(params.get("gap_mm", 1.0), "gap_mm")
    cross_hatch = bool(params.get("cross_hatch", False))
    auto_center = bool(params.get("auto_center", True))
    if auto_center:
        origin = (0.0, 0.0)
    else:
        raw_origin = params.get("origin_mm")
        if not isinstance(raw_origin, list) or len(raw_origin) != 2:
            raise PlanError("origin_mm must be two numbers [x, y].")
        origin = (
            _finite_value(raw_origin[0], "origin x"),
            _finite_value(raw_origin[1], "origin y"),
        )
    spec = GridSpec(
        grid_id=grid_id,
        rows=GridAxis(row_axis, row_values),  # type: ignore[arg-type]
        columns=GridAxis(col_axis, col_values),  # type: ignore[arg-type]
        base=base,
        label=PassSpec(name="label", kind="contour", params=label_params),
        cell_mm=cell_mm,
        gap_mm=gap_mm,
        origin_face_mm=origin,
        cross_hatch=cross_hatch,
    )
    if auto_center:
        b = grid_bounds(spec)
        wx0, wy0, wx1, wy1 = jig.engrave_window_mm
        dx = round(((wx0 + wx1) - (b[0] + b[2])) / 2.0, 2)
        dy = round(((wy0 + wy1) - (b[1] + b[3])) / 2.0, 2)
        spec = dataclasses.replace(spec, origin_face_mm=(dx, dy))
    return spec


def _finite_value(value: object, what: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):  # type: ignore[arg-type]
        raise PlanError(f"The {what} is not a finite number.")
    return float(value)  # type: ignore[arg-type]


def _grid_cells_summary(
    spec: GridSpec, squares: list[tuple[float, float, float, float]], limits: PlanLimits
) -> tuple[list[dict[str, object]], float, float, float]:
    out: list[dict[str, object]] = []
    min_dose = math.inf
    max_dose = 0.0
    max_le = 0.0
    mult = 2.0 if spec.cross_hatch else 1.0
    idx = 0
    for i, rv in enumerate(spec.rows.values, 1):
        for j, cv in enumerate(spec.columns.values, 1):
            cell_spec = spec.base
            for axis, val in ((spec.rows.name, rv), (spec.columns.name, cv)):
                if axis == "line_spacing_mm":
                    cell_spec = dataclasses.replace(cell_spec, line_spacing_mm=val)
                else:
                    cell_spec = dataclasses.replace(
                        cell_spec, params=dataclasses.replace(cell_spec.params, **{axis: val})
                    )
            dose = hatch_dose(cell_spec, limits) * mult
            le = line_energy(cell_spec.params, limits)
            min_dose = min(min_dose, dose)
            max_dose = max(max_dose, dose)
            max_le = max(max_le, le)
            x0, y0, x1, _y1 = squares[idx]
            idx += 1
            out.append(
                {
                    "row": i,
                    "col": j,
                    "row_value": rv,
                    "col_value": cv,
                    "x": round(x0, 3),
                    "y": round(y0, 3),
                    "size": round(x1 - x0, 3),
                    "dose_j_mm2": round(dose, 3),
                    "line_energy_j_mm": round(le, 4),
                }
            )
    return out, (0.0 if not out else min_dose), max_dose, max_le


def _polyline_d(points: Sequence[tuple[float, float]]) -> str:
    parts = [f"M{points[0][0]:.3f} {points[0][1]:.3f}"]
    parts.extend(f"L{x:.3f} {y:.3f}" for x, y in points[1:])
    return " ".join(parts)


def _grid_thumbnail_svg(
    spec: GridSpec,
    squares: Sequence[tuple[float, float, float, float]],
    strokes: Sequence[Sequence[tuple[float, float]]],
    face_mm: tuple[float, float],
) -> bytes:
    face_w, face_h = face_mm
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>\n',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{face_w:g}mm" height="{face_h:g}mm" '
        f'viewBox="0 0 {face_w:g} {face_h:g}">',
        f"<desc>Test grid {spec.grid_id}</desc>",
    ]
    for x0, y0, x1, y1 in squares:
        parts.append(
            f'<rect x="{x0:.3f}" y="{y0:.3f}" width="{x1 - x0:.3f}" height="{y1 - y0:.3f}" '
            'fill="#000000"/>'
        )
    if strokes:
        d = " ".join(_polyline_d(s) for s in strokes if len(s) >= 2)
        parts.append(
            f'<path d="{d}" fill="none" stroke="#000000" stroke-width="0.22" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    parts.append("</svg>\n")
    return "".join(parts).encode("ascii")


# --------------------------------------------------------------------------- the process


def limit_address_space() -> None:
    """On Linux, cap this process's address space at ``MEMORY_LIMIT_BYTES``."""
    if not sys.platform.startswith("linux"):
        return
    import resource  # noqa: PLC0415  (Linux only)

    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = MEMORY_LIMIT_BYTES if hard == resource.RLIM_INFINITY else min(hard, MEMORY_LIMIT_BYTES)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        sys.stderr.write("usage: python -m laserstation.web.child FOLDER\n")
        return 2
    limit_address_space()
    folder = Path(args[0])
    request = json.loads((folder / REQUEST_NAME).read_text(encoding="ascii"))
    data = (folder / UPLOAD_NAME).read_bytes()
    settings = StationSettings.from_json(request["station"])
    try:
        if request["op"] == "inspect":
            answer: dict[str, object] = {"ok": True, **inspect_upload(data, settings)}
        elif request["op"] == "convert":
            result, profile = convert_upload(data, request["params"], settings)
            if profile is not None:
                (folder / PROFILE_NAME).write_bytes(profile)
            answer = {"ok": True, **result}
        elif request["op"] == "testgrid":
            result, svg = check_testgrid(request["params"], settings)
            if svg is not None:
                (folder / PROFILE_NAME).write_bytes(svg)
            answer = {"ok": True, **result}
        else:
            sys.stderr.write("unknown operation\n")
            return 2
    except ArtworkError as error:
        answer = {"ok": False, "refusal": str(error)}
    (folder / RESULT_NAME).write_text(json.dumps(answer, allow_nan=False), encoding="ascii")
    return 0


if __name__ == "__main__":
    sys.exit(main())
