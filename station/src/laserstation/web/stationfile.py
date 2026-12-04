"""The station's configuration as the web page reads it: read-only, lenient, never refused.

The station reads ``station.toml`` strictly (``laserstation.config``) and will not start on a
fault. The web page must not import that module, which loads the laser side, and must keep
working when the file is missing or broken. So it reads the file again here, with ``tomllib``,
and takes only what it shows and what the planner's time estimate needs:

- for the setup page: the mode, the commissioning record, whether the pedal is known, the
  correction file's name;
- the materials: names, the names people see, whether calibrated, their passes;
- the face and its engrave window: the work area the page draws;
- the field, the jig's place and the plan limits: for the estimate in the child process.

Nothing here is checked as the station checks it, because the station decides. A material
whose table cannot be read is left out. A file that cannot be read gives the defaults, no
materials, and ``error`` set to one sentence. Under systemd the page reads a private copy of
the file (``settings.station_config_path``), made when the service starts.
"""

from __future__ import annotations

import dataclasses
import math
import os
import re
import threading
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from laserstation.model import Bounds

MAX_STATION_FILE_BYTES = 1_000_000
UNKNOWN = "unknown"
_MATERIAL = re.compile(r"[a-z0-9-]{1,40}")
_FIELD_KEYS = (
    "field_size_mm",
    "scale_x",
    "scale_y",
    "swap_xy",
    "flip_x",
    "flip_y",
    "window_mm",
    "red_offset_mm",
    "red_scale",
)
_PEDAL_KEYS = ("pedal_bit", "pedal_pressed_level", "idle_input_word", "board_serial")


@dataclass(frozen=True)
class PassInfo:
    name: str
    kind: str
    """"hatch" or "contour"."""
    power_pct: float
    speed_mm_s: float
    frequency_khz: float
    line_spacing_mm: float = 0.05
    angle_deg: float = 0.0
    bidirectional: bool = True


@dataclass(frozen=True)
class MaterialInfo:
    name: str
    display_name: str
    calibrated: bool
    calibration_note: str = ""
    lamp: str = ""
    led_rgb: tuple[float, float, float] = (1.0, 1.0, 1.0)
    passes: tuple[PassInfo, ...] = ()


@dataclass(frozen=True)
class LensInfo:
    name: str
    display_name: str
    focal_distance_mm: float
    field_size_mm: float
    scale_x: float
    scale_y: float
    swap_xy: bool
    flip_x: bool
    flip_y: bool
    window_mm: Bounds
    red_offset_mm: tuple[float, float]
    red_scale: tuple[float, float]
    cor_label: str
    cor_sha256: str | None
    face_width_mm: float
    face_height_mm: float
    centre_mm: tuple[float, float]
    rotation_deg: float
    engrave_window_mm: Bounds
    note: str = ""


@dataclass(frozen=True)
class StationSettings:
    station_id: str = ""
    mode: str = UNKNOWN
    commissioned: bool | None = None
    allow_no_correction: bool = False
    mark_button: str = UNKNOWN
    replays_by_itself: str = UNKNOWN
    pedal_known: bool = False
    correction: str = UNKNOWN
    """"none", or the correction file's name (not its folder)."""
    cor_sha256: str | None = None
    face_mm: tuple[float, float] = (90.0, 90.0)
    engrave_window_mm: Bounds = (1.0, 1.0, 89.0, 89.0)
    jig_centre_mm: tuple[float, float] = (0.0, 0.0)
    jig_rotation_deg: float = 0.0
    field: dict[str, object] = dataclasses.field(default_factory=dict)
    """The ``[field]`` keys the planner needs, as the file gives them."""
    plan_limits: dict[str, float | int] = dataclasses.field(default_factory=dict)
    preview_mode: str = "two-list"
    preview_speed_mm_s: float = 4000.0
    preview_outline: bool = True
    preview_tolerance_mm: float = 0.25
    warmup_s: float = 15.0
    auto_arm: bool = False
    auto_preview: bool = False
    materials: tuple[MaterialInfo, ...] = ()
    lenses: tuple[LensInfo, ...] = ()
    read_at: str = ""
    error: str | None = None

    def material(self, name: str) -> MaterialInfo | None:
        return next((m for m in self.materials if m.name == name), None)

    def lens(self, name: str) -> LensInfo | None:
        return next((item for item in self.lenses if item.name == name), None)

    def to_json(self) -> dict[str, object]:
        return {
            "station_id": self.station_id,
            "mode": self.mode,
            "commissioned": self.commissioned,
            "allow_no_correction": self.allow_no_correction,
            "mark_button": self.mark_button,
            "replays_by_itself": self.replays_by_itself,
            "pedal_known": self.pedal_known,
            "correction": self.correction,
            "cor_sha256": self.cor_sha256,
            "face_mm": list(self.face_mm),
            "engrave_window_mm": list(self.engrave_window_mm),
            "jig_centre_mm": list(self.jig_centre_mm),
            "jig_rotation_deg": self.jig_rotation_deg,
            "field": dict(self.field),
            "plan_limits": dict(self.plan_limits),
            "preview_mode": self.preview_mode,
            "preview_speed_mm_s": self.preview_speed_mm_s,
            "preview_outline": self.preview_outline,
            "preview_tolerance_mm": self.preview_tolerance_mm,
            "warmup_s": self.warmup_s,
            "auto_arm": self.auto_arm,
            "auto_preview": self.auto_preview,
            "materials": [_material_json(m) for m in self.materials],
            "lenses": [_lens_json(item) for item in self.lenses],
            "read_at": self.read_at,
            "error": self.error,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> StationSettings:
        """The settings back from ``to_json``. For the child process, which trusts its parent."""
        return cls(
            station_id=str(data["station_id"]),
            mode=str(data["mode"]),
            commissioned=data["commissioned"],  # type: ignore[arg-type]
            allow_no_correction=bool(data.get("allow_no_correction", False)),
            mark_button=str(data["mark_button"]),
            replays_by_itself=str(data["replays_by_itself"]),
            pedal_known=bool(data["pedal_known"]),
            correction=str(data["correction"]),
            cor_sha256=data.get("cor_sha256") if isinstance(data.get("cor_sha256"), str) else None,
            face_mm=tuple(data["face_mm"]),  # type: ignore[arg-type]
            engrave_window_mm=tuple(data["engrave_window_mm"]),  # type: ignore[arg-type]
            jig_centre_mm=tuple(data["jig_centre_mm"]),  # type: ignore[arg-type]
            jig_rotation_deg=float(data["jig_rotation_deg"]),  # type: ignore[arg-type]
            field=dict(data["field"]),  # type: ignore[call-overload]
            plan_limits=dict(data["plan_limits"]),  # type: ignore[call-overload]
            preview_mode=str(data.get("preview_mode", "two-list")),
            preview_speed_mm_s=_positive(data.get("preview_speed_mm_s"), 4000.0),
            preview_outline=bool(data.get("preview_outline", True)),
            preview_tolerance_mm=_positive(data.get("preview_tolerance_mm"), 0.25),
            warmup_s=_number(data.get("warmup_s"), 15.0),
            auto_arm=bool(data.get("auto_arm", False)),
            auto_preview=bool(data.get("auto_preview", False)),
            materials=tuple(_material_from_json(m) for m in data["materials"]),  # type: ignore[attr-defined]
            lenses=tuple(_lens_from_json(item) for item in data.get("lenses", ())),  # type: ignore[attr-defined]
            read_at=str(data["read_at"]),
            error=data["error"],  # type: ignore[arg-type]
        )


class SettingsFile:
    """The station's settings from one file, read again only when the file changes (its
    modification time or size). Safe to use from several threads."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._key: tuple[int, int, int] | None = None
        self._settings: StationSettings | None = None

    def get(self) -> StationSettings:
        try:
            info = os.stat(self._path)
            key: tuple[int, int, int] | None = (info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            key = None
        with self._lock:
            if self._settings is None or key is None or key != self._key:
                self._settings = read_station_settings(self._path)
                self._key = key
            return self._settings


def read_station_settings(path: str | Path, *, now: datetime | None = None) -> StationSettings:
    """The parts of ``station.toml`` the page uses. Never raises for what the file holds."""
    read_at = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_STATION_FILE_BYTES + 1)
    except FileNotFoundError:
        return StationSettings(
            read_at=read_at, error=f"The station's settings file {path} is not there."
        )
    except OSError:
        return StationSettings(
            read_at=read_at, error=f"The station's settings file {path} cannot be read."
        )
    if len(data) > MAX_STATION_FILE_BYTES:
        return StationSettings(
            read_at=read_at, error=f"The station's settings file {path} is too large."
        )
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return StationSettings(
            read_at=read_at, error=f"The station's settings file {path} is not valid TOML."
        )
    return _settings(document, read_at)


def _settings(document: Mapping[str, object], read_at: str) -> StationSettings:
    defaults = StationSettings()
    controller = _table(document, "controller")
    field_table = _table(document, "field")
    jig = _table(document, "jig")
    gate = _table(document, "gate")
    cor_file = field_table.get("cor_file")
    if cor_file == "none":
        correction = "none"
    elif isinstance(cor_file, str) and cor_file:
        correction = Path(cor_file).name
    else:
        correction = UNKNOWN
    raw_sha = field_table.get("cor_sha256")
    cor_sha256 = raw_sha if isinstance(raw_sha, str) and raw_sha != "none" else None
    commissioned = document.get("commissioned")
    allow_no_cor = document.get("allow_no_correction")
    return StationSettings(
        station_id=_text(document.get("station_id"), ""),
        mode=_text(document.get("mode"), UNKNOWN),
        commissioned=commissioned if isinstance(commissioned, bool) else None,
        allow_no_correction=allow_no_cor if isinstance(allow_no_cor, bool) else False,
        mark_button=_text(document.get("mark_button"), UNKNOWN),
        replays_by_itself=_text(document.get("replays_by_itself"), UNKNOWN),
        pedal_known=all(key in controller and controller[key] != UNKNOWN for key in _PEDAL_KEYS),
        correction=correction,
        cor_sha256=cor_sha256,
        face_mm=(
            _positive(jig.get("face_width_mm"), defaults.face_mm[0]),
            _positive(jig.get("face_height_mm"), defaults.face_mm[1]),
        ),
        engrave_window_mm=_numbers(jig.get("engrave_window_mm"), defaults.engrave_window_mm),  # type: ignore[arg-type]
        jig_centre_mm=_numbers(jig.get("centre_mm"), defaults.jig_centre_mm),  # type: ignore[arg-type]
        jig_rotation_deg=_number(jig.get("rotation_deg"), 0.0),
        field={key: field_table[key] for key in _FIELD_KEYS if key in field_table},
        plan_limits={
            key: value
            for key, value in _table(document, "plan_limits").items()
            if type(value) in (int, float) and math.isfinite(value)  # type: ignore[arg-type]
        },
        preview_mode=_text(controller.get("preview_mode"), "two-list"),
        preview_speed_mm_s=_positive(controller.get("preview_speed_mm_s"), 4000.0),
        preview_outline=controller.get("preview_outline")
        if isinstance(controller.get("preview_outline"), bool)
        else True,
        preview_tolerance_mm=_positive(controller.get("preview_tolerance_mm"), 0.25),
        warmup_s=_number(gate.get("warmup_s"), 15.0),
        auto_arm=gate.get("auto_arm") if isinstance(gate.get("auto_arm"), bool) else False,
        auto_preview=gate.get("auto_preview")
        if isinstance(gate.get("auto_preview"), bool)
        else False,
        materials=tuple(
            material
            for name, table in _table(document, "materials").items()
            if (material := _material(name, table)) is not None
        ),
        lenses=tuple(
            lens
            for name, table in _table(document, "lenses").items()
            if (lens := _lens(name, table)) is not None
        ),
        read_at=read_at,
    )


def _material(name: str, table: object) -> MaterialInfo | None:
    if not _MATERIAL.fullmatch(name) or not isinstance(table, dict):
        return None
    display_name = table.get("display_name")
    calibrated = table.get("calibrated")
    passes_table = table.get("passes")
    if not isinstance(display_name, str) or not isinstance(calibrated, bool):
        return None
    if not isinstance(passes_table, list) or not passes_table:
        return None
    passes = []
    for item in passes_table:
        step = _pass(item)
        if step is None:
            return None
        passes.append(step)
    rgb = _numbers(table.get("led_rgb"), (1.0, 1.0, 1.0))
    return MaterialInfo(
        name=name,
        display_name=display_name,
        calibrated=calibrated,
        calibration_note=_text(table.get("calibration_note"), ""),
        lamp=_text(table.get("lamp"), ""),
        led_rgb=(rgb[0], rgb[1], rgb[2]),
        passes=tuple(passes),
    )


def _pass(item: object) -> PassInfo | None:
    if not isinstance(item, dict):
        return None
    name, kind = item.get("name"), item.get("kind")
    numbers = [
        _number(item.get(key), math.nan) for key in ("power_pct", "speed_mm_s", "frequency_khz")
    ]
    if not isinstance(name, str) or kind not in ("hatch", "contour"):
        return None
    if any(math.isnan(value) for value in numbers):
        return None
    bidirectional = item.get("bidirectional", True)
    return PassInfo(
        name=name,
        kind=kind,
        power_pct=numbers[0],
        speed_mm_s=numbers[1],
        frequency_khz=numbers[2],
        line_spacing_mm=_number(item.get("line_spacing_mm"), 0.05),
        angle_deg=_number(item.get("angle_deg"), 0.0),
        bidirectional=bidirectional if isinstance(bidirectional, bool) else True,
    )


def _table(document: Mapping[str, object], key: str) -> dict[str, object]:
    value = document.get(key)
    return value if isinstance(value, dict) else {}


def _text(value: object, default: str) -> str:
    return value if isinstance(value, str) else default


def _number(value: object, default: float) -> float:
    if type(value) in (int, float) and math.isfinite(value):  # type: ignore[arg-type]
        return float(value)  # type: ignore[arg-type]
    return default


def _positive(value: object, default: float) -> float:
    parsed = _number(value, default)
    return parsed if parsed > 0.0 else default


def _numbers(value: object, default: tuple[float, ...]) -> tuple[float, ...]:
    if not isinstance(value, list) or len(value) != len(default):
        return default
    numbers = tuple(_number(item, math.nan) for item in value)
    return default if any(math.isnan(item) for item in numbers) else numbers


def _material_json(material: MaterialInfo) -> dict[str, object]:
    return {
        "name": material.name,
        "display_name": material.display_name,
        "calibrated": material.calibrated,
        "calibration_note": material.calibration_note,
        "lamp": material.lamp,
        "led_rgb": list(material.led_rgb),
        "passes": [
            {
                "name": p.name,
                "kind": p.kind,
                "power_pct": p.power_pct,
                "speed_mm_s": p.speed_mm_s,
                "frequency_khz": p.frequency_khz,
                "line_spacing_mm": p.line_spacing_mm,
                "angle_deg": p.angle_deg,
                "bidirectional": p.bidirectional,
            }
            for p in material.passes
        ],
    }


def _material_from_json(data: Mapping[str, object]) -> MaterialInfo:
    rgb = tuple(data["led_rgb"])  # type: ignore[call-overload]
    return MaterialInfo(
        name=str(data["name"]),
        display_name=str(data["display_name"]),
        calibrated=bool(data["calibrated"]),
        calibration_note=str(data["calibration_note"]),
        lamp=str(data["lamp"]),
        led_rgb=(rgb[0], rgb[1], rgb[2]),
        passes=tuple(PassInfo(**p) for p in data["passes"]),  # type: ignore[attr-defined]
    )


def _lens(name: str, table: object) -> LensInfo | None:
    if not _MATERIAL.fullmatch(name) or not isinstance(table, dict):
        return None
    display_name = table.get("display_name")
    if not isinstance(display_name, str) or not display_name.strip():
        return None
    field_size = _positive(table.get("field_size_mm"), math.nan)
    face_w = _positive(table.get("face_width_mm"), math.nan)
    face_h = _positive(table.get("face_height_mm"), math.nan)
    if any(math.isnan(v) for v in (field_size, face_w, face_h)):
        return None
    half = field_size / 2.0
    win = _numbers(table.get("window_mm"), (-half, -half, half, half))
    eng = _numbers(table.get("engrave_window_mm"), (1.0, 1.0, face_w - 1.0, face_h - 1.0))
    centre = _numbers(table.get("centre_mm"), (0.0, 0.0))
    red_off = _numbers(table.get("red_offset_mm"), (0.0, 0.0))
    red_sc = _numbers(table.get("red_scale"), (1.0, 1.0))
    cor_file = table.get("cor_file")
    cor_label = (
        "none"
        if cor_file == "none" or not isinstance(cor_file, str) or not cor_file
        else Path(cor_file).name
    )
    raw_sha = table.get("cor_sha256")
    cor_sha = raw_sha if isinstance(raw_sha, str) and raw_sha != "none" else None
    return LensInfo(
        name=name,
        display_name=display_name.strip(),
        focal_distance_mm=_positive(table.get("focal_distance_mm"), 203.0),
        field_size_mm=field_size,
        scale_x=_positive(table.get("scale_x"), 1.0),
        scale_y=_positive(table.get("scale_y"), 1.0),
        swap_xy=bool(table.get("swap_xy", True)),
        flip_x=bool(table.get("flip_x", False)),
        flip_y=bool(table.get("flip_y", False)),
        window_mm=(win[0], win[1], win[2], win[3]),
        red_offset_mm=(red_off[0], red_off[1]),
        red_scale=(red_sc[0], red_sc[1]),
        cor_label=cor_label,
        cor_sha256=cor_sha,
        face_width_mm=face_w,
        face_height_mm=face_h,
        centre_mm=(centre[0], centre[1]),
        rotation_deg=_number(table.get("rotation_deg"), 0.0),
        engrave_window_mm=(eng[0], eng[1], eng[2], eng[3]),
        note=_text(table.get("note"), ""),
    )


def _lens_json(lens: LensInfo) -> dict[str, object]:
    return {
        "name": lens.name,
        "display_name": lens.display_name,
        "focal_distance_mm": lens.focal_distance_mm,
        "field_size_mm": lens.field_size_mm,
        "scale_x": lens.scale_x,
        "scale_y": lens.scale_y,
        "swap_xy": lens.swap_xy,
        "flip_x": lens.flip_x,
        "flip_y": lens.flip_y,
        "window_mm": list(lens.window_mm),
        "red_offset_mm": list(lens.red_offset_mm),
        "red_scale": list(lens.red_scale),
        "cor_label": lens.cor_label,
        "cor_sha256": lens.cor_sha256,
        "face_width_mm": lens.face_width_mm,
        "face_height_mm": lens.face_height_mm,
        "centre_mm": list(lens.centre_mm),
        "rotation_deg": lens.rotation_deg,
        "engrave_window_mm": list(lens.engrave_window_mm),
        "note": lens.note,
    }


def _lens_from_json(data: Mapping[str, object]) -> LensInfo:
    win = tuple(float(v) for v in data["window_mm"])  # type: ignore[union-attr]
    eng = tuple(float(v) for v in data["engrave_window_mm"])  # type: ignore[union-attr]
    centre = tuple(float(v) for v in data["centre_mm"])  # type: ignore[union-attr]
    red_off = tuple(float(v) for v in data["red_offset_mm"])  # type: ignore[union-attr]
    red_sc = tuple(float(v) for v in data["red_scale"])  # type: ignore[union-attr]
    return LensInfo(
        name=str(data["name"]),
        display_name=str(data["display_name"]),
        focal_distance_mm=float(data["focal_distance_mm"]),  # type: ignore[arg-type]
        field_size_mm=float(data["field_size_mm"]),  # type: ignore[arg-type]
        scale_x=float(data["scale_x"]),  # type: ignore[arg-type]
        scale_y=float(data["scale_y"]),  # type: ignore[arg-type]
        swap_xy=bool(data["swap_xy"]),
        flip_x=bool(data["flip_x"]),
        flip_y=bool(data["flip_y"]),
        window_mm=(win[0], win[1], win[2], win[3]),
        red_offset_mm=(red_off[0], red_off[1]),
        red_scale=(red_sc[0], red_sc[1]),
        cor_label=str(data.get("cor_label", "none")),
        cor_sha256=data.get("cor_sha256") if isinstance(data.get("cor_sha256"), str) else None,
        face_width_mm=float(data["face_width_mm"]),  # type: ignore[arg-type]
        face_height_mm=float(data["face_height_mm"]),  # type: ignore[arg-type]
        centre_mm=(centre[0], centre[1]),
        rotation_deg=float(data["rotation_deg"]),  # type: ignore[arg-type]
        engrave_window_mm=(eng[0], eng[1], eng[2], eng[3]),
        note=str(data.get("note", "")),
    )
