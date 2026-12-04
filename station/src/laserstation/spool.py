"""The spool: the folder of small files between the fetcher and the station.

The contract is ``docs/superpowers/specs/contracts/jobs.md``. The fetcher (network, no
laser) and the station (laser, no network) share nothing but these folders::

    <spool>/inbox/    <job_id>.<attempt>.job.json      fetcher -> station
    <spool>/cancel/   <job_id>.<attempt>.cancel        fetcher -> station   (empty file)
    <spool>/rejects/  <job_id>.<attempt>.reject.json   fetcher -> station   {"reason": ...}
    <spool>/acks/     <event_id>.ack                   fetcher -> station   (empty file)
    <spool>/outbox/   <event_id>.event.json            station -> fetcher
    <spool>/state/    status.json                      station -> fetcher

Everything the fetcher writes is untrusted input to the station. The rules both sides
rely on:

Names
    ``job_id`` matches ``[A-Za-z0-9_-]{1,64}``, ``attempt`` is 1..9999 written without
    leading zeros, ``event_id`` is 32 lowercase hex characters. A name that does not parse
    back to exactly those parts is ignored by every reader. The station removes such names
    from the folders it reads (inbox, cancel, rejects, acks) and from the folders it writes
    (outbox, state). Only regular files count: a folder, symlink, FIFO or device with a
    valid name is removed the same way and never opened; a link is removed, never
    followed, and a planted folder is removed with what it holds (``shutil.rmtree``, which
    on Linux works through open folder handles, so a link swapped in while it works is
    removed and never followed; on Windows, which only runs the tests, it goes by path).
    A folder of the spool that is itself a symlink is neither read nor swept.

Writing
    Every write goes to a temporary file in the same folder whose name starts with a dot
    (``.<final name>.<16 hex>.tmp``), is flushed and fsynced, then moved into place; on
    POSIX the folder is fsynced afterwards. Readers ignore every name that starts with a
    dot. The station removes dot-files older than 10 minutes from the folders it reads
    and writes. The fetcher deletes nothing.

    ``write_job`` never replaces a file that is there (it returns False), and neither do
    ``write_cancel``, ``write_reject`` and ``write_ack``: they publish with ``os.link``
    (POSIX) or ``os.rename`` (Windows), which fail if the name exists, so of two writers
    racing for one name exactly one publishes. A pair is never both a job and a reject:
    ``write_job`` returns False while a reject for that pair waits, and ``write_reject``
    writes nothing while that pair's job file waits. ``write_event`` leaves an identical
    file alone and replaces a different or damaged one, and ``write_status`` always
    replaces, both with ``os.replace``; a folder planted under that name is removed first.
    Writers check every field and raise ``ValueError`` naming the field, before touching
    the disk. A missing folder makes a writer raise ``FileNotFoundError``, and other disk
    trouble (a full disk) raises ``OSError``; readers treat a missing folder as empty.
    ``discard`` and ``remove_event`` never raise for what is on disk: whatever stands
    under the name (a file, a link, a planted folder) is removed, and a failure is logged.

Order: "oldest first" without trusting the clock
    The Pi has no clock battery, so the clock can step back across a reboot. Order is
    therefore a sequence, not a time: every writer of a multi-file folder sets the new
    file's modification time (``st_mtime_ns``) to the later of "now" and "the newest file
    with a valid name already in that folder, plus 1 ms", before renaming it into place.
    Readers sort by ``(st_mtime_ns, name)``. Files present together are therefore always
    in the order they were written, whatever the clock did; once a folder is empty the
    sequence restarts from the clock, which does not matter because there is nothing left
    to compare with. Directory order is never used. The 1 ms step needs a file system with
    millisecond timestamps or better (ext4 and NTFS both qualify). ``status.json`` is not
    stamped: its modification time is the real clock time of the last write.

Files
    All JSON is written as ASCII (``ensure_ascii``), with no NaN, and read back strictly:
    the bytes must be ASCII, the object must have exactly the agreed keys, no key may
    appear twice, and every field is checked as on the write side.

    - job: ``job_id``, ``attempt``, ``kind`` (``order`` or ``test``), ``label`` (at most
      80 printable characters), ``order_ref`` (at most 40 printable characters),
      ``material`` (``[a-z0-9-]{1,40}``), ``artwork_sha256`` (64 lowercase hex),
      ``artwork_svg`` (ASCII text, at most 1,000,000 characters). The whole file is at
      most 1,500,000 bytes. Its name must agree with its ``job_id`` and ``attempt``.
    - reject: ``reason``, 1 to 500 printable characters. A reject whose file cannot be
      read is still a reject, with a fixed reason, because its name says which job.
    - event: ``event_id`` (must match the name), ``job_id``, ``attempt``, ``type`` (one of
      the device API's seven), ``at`` (1 to 64 printable ASCII characters, never
      compared), ``detail`` (any text of at most 500 characters).
    - status: ``station`` (a JSON object; values are None, bool, int, finite float, text,
      lists and objects with text keys), ``have`` (a list of objects with exactly
      ``job_id``, ``attempt``, ``state``, the state one of queued, ready, previewing,
      marking), ``written_at`` (as ``at``). At most 262,144 bytes.

Amounts of work
    ``take_jobs`` reads at most 20 files per call, never more than 1,500,000 bytes from
    one. ``take_cancels``, ``take_rejects`` and ``take_acks`` return at most 200 entries
    per call. Each call removes at most 100 junk entries per folder, so a flood is cleared
    over several calls. An entry that cannot be removed is logged once, not on every call.
    ``waiting`` tells the fetcher how much the station has not taken yet, so it can stop
    adding to a folder the station is not emptying.

Problems
    A job file that cannot be used comes back from ``take_jobs`` as ``(None, reason,
    path)``. The reason is one plain sentence chosen here; it never quotes the file. The
    station logs it and calls ``discard``. Nothing here interprets the artwork.

Windows
    The tests run on Windows, where a file that another handle has open cannot be replaced
    or deleted for a moment. There, and only there, replace, delete and open are retried
    on ``PermissionError`` for up to about a second.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

_LOG = logging.getLogger(__name__)

_T = TypeVar("_T")

INBOX = "inbox"
CANCEL = "cancel"
REJECTS = "rejects"
ACKS = "acks"
OUTBOX = "outbox"
STATE = "state"
FOLDERS = (INBOX, CANCEL, REJECTS, ACKS, OUTBOX, STATE)
STATUS_NAME = "status.json"
PREVIEW_NAME = "preview.json"
LENS_NAME = "lens.json"
COR_PREFIX = "cor-"

MAX_JOB_FILE_BYTES = 1_500_000
MAX_ARTWORK_BYTES = 1_000_000
MAX_PASSES = 32
MAX_TEST_SPEC_CHARS = 100_000
MAX_REJECT_FILE_BYTES = 4_096
MAX_EVENT_FILE_BYTES = 16_384
MAX_STATUS_FILE_BYTES = 262_144
MAX_PREVIEW_FILE_BYTES = 4_096
MAX_LENS_FILE_BYTES = 16_384
_COR_ENTRIES = 4225
_COR_FLOAT_LABEL = "LMC1COR_1.0".encode("utf-16-le")
_COR_INT_LABEL = b"JCZ_COR_2_1"
_COR_FLOAT_BYTES = 68_128
_COR_INT_BYTES = 33_840
_COR_SCALE = struct.Struct("<d")
_COR_FLOAT_PAIR = struct.Struct("<dd")
_COR_INT_PAIR = struct.Struct("<ii")
_COR_MAX_OFFSET = 0x7FFF
JOBS_PER_TAKE = 20
ENTRIES_PER_TAKE = 200
REMOVALS_PER_CALL = 100
STALE_TEMP_NS = 10 * 60 * 10**9
STAMP_STEP_NS = 1_000_000

JOB_KINDS = frozenset({"order", "test"})
EVENT_TYPES = frozenset(
    {"received", "rejected", "started", "done", "interrupted", "failed", "cancelled"}
)
HAVE_STATES = frozenset({"queued", "ready", "previewing", "marking"})

_JOB_ID = r"[A-Za-z0-9_-]{1,64}"
_ATTEMPT = r"[1-9][0-9]{0,3}"
_EVENT_ID = r"[0-9a-f]{32}"
_JOB_ID_RE = re.compile(_JOB_ID)
_EVENT_ID_RE = re.compile(_EVENT_ID)
_MATERIAL_RE = re.compile(r"[a-z0-9-]{1,40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_JOB_NAME = re.compile(rf"({_JOB_ID})\.({_ATTEMPT})\.job\.json")
_CANCEL_NAME = re.compile(rf"({_JOB_ID})\.({_ATTEMPT})\.cancel")
_REJECT_NAME = re.compile(rf"({_JOB_ID})\.({_ATTEMPT})\.reject\.json")
_ACK_NAME = re.compile(rf"({_EVENT_ID})\.ack")
_EVENT_NAME = re.compile(rf"({_EVENT_ID})\.event\.json")
_STATUS_NAME = re.compile(re.escape(STATUS_NAME))
_COR_BLOB_NAME = re.compile(rf"{re.escape(COR_PREFIX)}([0-9a-f]{{64}})\.cor")
_STATE_NAMES = re.compile(
    rf"(?:{re.escape(STATUS_NAME)}|{re.escape(PREVIEW_NAME)}|{re.escape(LENS_NAME)}"
    rf"|{re.escape(COR_PREFIX)}[0-9a-f]{{64}}\.cor)"
)
_LENS_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_COR_SOURCES = frozenset({"station", "path", "spool", "none"})
_LENS_KEYS = frozenset(
    {
        "lens_id",
        "display_name",
        "focal_distance_mm",
        "field_size_mm",
        "scale_x",
        "scale_y",
        "swap_xy",
        "flip_x",
        "flip_y",
        "window_mm",
        "red_offset_mm",
        "red_scale",
        "cor_source",
        "cor_sha256",
        "cor_label",
        "face_width_mm",
        "face_height_mm",
        "centre_mm",
        "rotation_deg",
        "engrave_window_mm",
    }
)
_INTAKE = {INBOX: _JOB_NAME, CANCEL: _CANCEL_NAME, REJECTS: _REJECT_NAME, ACKS: _ACK_NAME}

_JOB_KEYS = (
    "job_id",
    "attempt",
    "kind",
    "label",
    "order_ref",
    "material",
    "artwork_sha256",
    "artwork_svg",
)
_OPTIONAL_JOB_KEYS = ("passes", "test_spec", "preview")
_PREVIEW_KEYS = frozenset({"speed_mm_s", "outline", "tolerance_mm"})
MIN_PREVIEW_SPEED_MM_S = 100.0
MAX_PREVIEW_SPEED_MM_S = 20_000.0
MIN_PREVIEW_TOLERANCE_MM = 0.05
MAX_PREVIEW_TOLERANCE_MM = 3.0
_PASS_KINDS = frozenset({"hatch", "contour"})
_CONTOUR_PASS_KEYS = ("name", "kind", "power_pct", "speed_mm_s", "frequency_khz")
_HATCH_PASS_KEYS = (*_CONTOUR_PASS_KEYS, "line_spacing_mm", "angle_deg", "bidirectional")
_EVENT_KEYS = ("event_id", "job_id", "attempt", "type", "at", "detail")
_STATUS_KEYS = ("station", "have", "written_at")
_HAVE_KEYS = ("job_id", "attempt", "state")

_UNREADABLE_REJECT = "The fetcher could not pass this job on, and its reason could not be read."
_WINDOWS_RETRIES = 250
_MAX_JSON_DEPTH = 16
_MAX_REMEMBERED = 1000  # entries that could not be removed, remembered to log them once


@dataclass(frozen=True)
class SpoolJob:
    job_id: str
    attempt: int
    kind: str
    label: str
    order_ref: str
    material: str
    artwork_sha256: str
    artwork_svg: bytes
    passes: tuple[dict[str, object], ...] | None = None
    test_spec: str | None = None
    preview: dict[str, object] | None = None


@dataclass(frozen=True)
class SpoolEvent:
    event_id: str
    job_id: str
    attempt: int
    type: str
    at: str
    detail: str


@dataclass(frozen=True)
class SpoolStatus:
    station: dict[str, object]
    """The "station" block of the device API."""
    have: tuple[tuple[str, int, str], ...]
    """(job_id, attempt, state) for every unfinished backend job."""
    written_at: str


class _Unusable(Exception):
    """A file that a reader must not use. The message is safe to log."""


# ------------------------------------------------------------------------- field checks


def _check_job_id(value: object) -> str:
    if not isinstance(value, str) or not _JOB_ID_RE.fullmatch(value):
        raise ValueError("The job id must be 1 to 64 characters from A-Z, a-z, 0-9, _ and -.")
    return value


def _check_attempt(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 9999:
        raise ValueError("The attempt must be a whole number from 1 to 9999.")
    return value


def _check_event_id(value: object) -> str:
    if not isinstance(value, str) or not _EVENT_ID_RE.fullmatch(value):
        raise ValueError("The event id must be 32 lowercase hex characters.")
    return value


def _is_printable(value: object, max_len: int) -> bool:
    return isinstance(value, str) and len(value) <= max_len and value.isprintable()


def _is_unicode_text(value: object, max_len: int) -> bool:
    if not isinstance(value, str) or len(value) > max_len:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate
        return False
    return True


def _check_time(value: object, what: str) -> str:
    ok = isinstance(value, str) and 1 <= len(value) <= 64
    if not (ok and value.isascii() and value.isprintable()):
        raise ValueError(f"The {what} time must be 1 to 64 printable ASCII characters.")
    return value


def _is_one_of(value: object, allowed: frozenset[str]) -> bool:
    return isinstance(value, str) and value in allowed


def _finite_float(
    value: object, name: str, *, low: float, high: float, open_low: bool = False
) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):  # type: ignore[arg-type]
        raise ValueError(f"Pass {name} must be a finite number.")
    number = float(value)  # type: ignore[arg-type]
    ok = (low < number <= high) if open_low else (low <= number <= high)
    if not ok:
        raise ValueError(f"Pass {name} must be between {low:g} and {high:g}.")
    return number


def check_passes(passes: object) -> tuple[dict[str, object], ...]:
    """Validate and canonicalize a list of laser passes (1..MAX_PASSES). Raises ValueError."""
    if not isinstance(passes, list | tuple) or not 1 <= len(passes) <= MAX_PASSES:
        raise ValueError(f"A job must have 1 to {MAX_PASSES} laser passes.")
    seen: set[str] = set()
    out: list[dict[str, object]] = []
    for index, raw in enumerate(passes, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"Pass {index} must be a JSON object.")
        kind = raw.get("kind")
        if not _is_one_of(kind, _PASS_KINDS):
            raise ValueError(f'Pass {index} kind must be "hatch" or "contour".')
        expected = _HATCH_PASS_KEYS if kind == "hatch" else _CONTOUR_PASS_KEYS
        for key in expected:
            if key not in raw:
                raise ValueError(f'Pass {index} is missing "{key}".')
        for key in raw:
            if key not in expected:
                raise ValueError(f'Pass {index} has an unknown key "{key}".')
        name = raw["name"]
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= 40
            or not name.strip()
            or not (name.isascii() and name.isprintable())
        ):
            raise ValueError(f"Pass {index} name must be 1 to 40 printable ASCII characters.")
        if name in seen:
            raise ValueError(f"Two passes share the name {name!r}.")
        seen.add(name)
        item: dict[str, object] = {
            "name": name,
            "kind": kind,
            "power_pct": _finite_float(
                raw["power_pct"], "power_pct", low=0.0, high=100.0, open_low=True
            ),
            "speed_mm_s": _finite_float(
                raw["speed_mm_s"], "speed_mm_s", low=0.0, high=20_000.0, open_low=True
            ),
            "frequency_khz": _finite_float(
                raw["frequency_khz"], "frequency_khz", low=0.0, high=4_000.0, open_low=True
            ),
        }
        if kind == "hatch":
            item["line_spacing_mm"] = _finite_float(
                raw["line_spacing_mm"], "line_spacing_mm", low=0.001, high=10.0
            )
            item["angle_deg"] = _finite_float(raw["angle_deg"], "angle_deg", low=-360.0, high=360.0)
            if type(raw["bidirectional"]) is not bool:
                raise ValueError(f"Pass {index} bidirectional must be true or false.")
            item["bidirectional"] = raw["bidirectional"]
        out.append(item)
    return tuple(out)


def _check_test_spec(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= MAX_TEST_SPEC_CHARS
        or not value.isascii()
    ):
        raise ValueError(f"The test_spec must be 1 to {MAX_TEST_SPEC_CHARS:,} ASCII characters.")
    try:
        parsed = json.loads(
            value,
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constants,
            parse_int=_bounded_int,
        )
    except (_Unusable, ValueError, RecursionError):
        raise ValueError("The test_spec is not valid JSON.") from None
    if not isinstance(parsed, dict):
        raise ValueError("The test_spec must be a JSON object.")
    return value


def check_preview_settings(value: object) -> dict[str, object]:
    """Validate and canonicalize optional per-job red-preview settings. Raises ValueError."""
    if not isinstance(value, dict):
        raise ValueError("Preview settings must be a JSON object.")
    for key in value:
        if key not in _PREVIEW_KEYS:
            raise ValueError(f'Preview settings have an unknown key "{key}".')
    out: dict[str, object] = {}
    if "speed_mm_s" in value:
        raw = value["speed_mm_s"]
        if type(raw) not in (int, float) or not math.isfinite(raw):  # type: ignore[arg-type]
            raise ValueError("Preview speed_mm_s must be a finite number.")
        speed = float(raw)  # type: ignore[arg-type]
        if not MIN_PREVIEW_SPEED_MM_S <= speed <= MAX_PREVIEW_SPEED_MM_S:
            raise ValueError(
                f"Preview speed_mm_s must be between {MIN_PREVIEW_SPEED_MM_S:g} and "
                f"{MAX_PREVIEW_SPEED_MM_S:g}."
            )
        out["speed_mm_s"] = speed
    if "outline" in value:
        if type(value["outline"]) is not bool:
            raise ValueError("Preview outline must be true or false.")
        out["outline"] = value["outline"]
    if "tolerance_mm" in value:
        raw = value["tolerance_mm"]
        if type(raw) not in (int, float) or not math.isfinite(raw):  # type: ignore[arg-type]
            raise ValueError("Preview tolerance_mm must be a finite number.")
        tol = float(raw)  # type: ignore[arg-type]
        if not MIN_PREVIEW_TOLERANCE_MM <= tol <= MAX_PREVIEW_TOLERANCE_MM:
            raise ValueError(
                f"Preview tolerance_mm must be between {MIN_PREVIEW_TOLERANCE_MM:g} and "
                f"{MAX_PREVIEW_TOLERANCE_MM:g}."
            )
        out["tolerance_mm"] = tol
    return out


def inspect_cor_bytes(data: bytes) -> dict[str, object]:
    """Validate an EZCAD2 ``.cor`` binary table using stdlib only. Raises ValueError."""
    if not isinstance(data, bytes | bytearray):
        raise ValueError("The correction file must be raw bytes.")
    raw = bytes(data)
    if raw.startswith(_COR_INT_LABEL):
        layout, expected_bytes, scale_off, table_off, pair = (
            "int",
            _COR_INT_BYTES,
            0x1C,
            0x24,
            _COR_INT_PAIR,
        )
    elif raw.startswith(_COR_FLOAT_LABEL):
        layout, expected_bytes, scale_off, table_off, pair = (
            "float",
            _COR_FLOAT_BYTES,
            0x170,
            0x210,
            _COR_FLOAT_PAIR,
        )
    else:
        raise ValueError(
            "Not a recognized EZCAD2 .cor file (expected JCZ_COR_2_1 or LMC1COR_1.0 header)."
        )
    if len(raw) != expected_bytes:
        raise ValueError(
            f"The .cor file is {len(raw):,} bytes, but the {layout} layout must be exactly "
            f"{expected_bytes:,} bytes."
        )
    (scale,) = _COR_SCALE.unpack_from(raw, scale_off)
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError("The .cor file header has an invalid scale.")
    table = raw[table_off : table_off + _COR_ENTRIES * pair.size]
    for dx, dy in pair.iter_unpack(table):
        for offset in (dx, dy):
            if not math.isfinite(offset):
                raise ValueError("The .cor file contains a non-finite offset.")
            if abs(round(offset)) > _COR_MAX_OFFSET:
                raise ValueError("The .cor file contains an offset outside -32767..32767.")
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "layout": layout,
        "units_per_mm": float(scale),
        "implied_field_mm": round(65536.0 / float(scale), 3),
        "bytes": len(raw),
    }


def _finite_range(raw: object, name: str, low: float, high: float) -> float:
    if type(raw) not in (int, float) or not math.isfinite(raw):  # type: ignore[arg-type]
        raise ValueError(f"Lens {name} must be a finite number.")
    value = float(raw)  # type: ignore[arg-type]
    if not low <= value <= high:
        raise ValueError(f"Lens {name} must be between {low:g} and {high:g}.")
    return value


def _num_list(raw: object, name: str, count: int, low: float, high: float) -> list[float]:
    if not isinstance(raw, list | tuple) or len(raw) != count:
        raise ValueError(f"Lens {name} must be a list of {count} numbers.")
    return [_finite_range(item, name, low, high) for item in raw]


def check_lens_settings(value: object) -> dict[str, object]:
    """Validate and canonicalize active lens/galvo settings shared through ``state/lens.json``."""
    if not isinstance(value, dict):
        raise ValueError("Lens settings must be a JSON object.")
    for key in value:
        if key not in _LENS_KEYS:
            raise ValueError(f'Lens settings have an unknown key "{key}".')
    missing = [key for key in sorted(_LENS_KEYS) if key not in value]
    if missing:
        raise ValueError(f"Lens settings are missing {', '.join(missing)}.")

    lens_id = value["lens_id"]
    if not isinstance(lens_id, str) or not _LENS_ID_RE.fullmatch(lens_id):
        raise ValueError("Lens id must be 1 to 40 lowercase letters, digits or hyphens.")
    display_name = value["display_name"]
    if not isinstance(display_name, str) or not 1 <= len(display_name.strip()) <= 80:
        raise ValueError("Lens display_name must be 1 to 80 characters.")
    if not _is_unicode_text(display_name, 80):
        raise ValueError("Lens display_name must be printable text.")
    focal_distance_mm = _finite_range(value["focal_distance_mm"], "focal_distance_mm", 50.0, 1000.0)
    field_size_mm = _finite_range(value["field_size_mm"], "field_size_mm", 50.0, 400.0)
    scale_x = _finite_range(value["scale_x"], "scale_x", 0.5, 2.0)
    scale_y = _finite_range(value["scale_y"], "scale_y", 0.5, 2.0)
    for flag in ("swap_xy", "flip_x", "flip_y"):
        if type(value[flag]) is not bool:
            raise ValueError(f"Lens {flag} must be true or false.")
    half = field_size_mm / 2.0
    window_mm = _num_list(value["window_mm"], "window_mm", 4, -half, half)
    if not (window_mm[0] < window_mm[2] and window_mm[1] < window_mm[3]):
        raise ValueError("Lens window_mm minimums must be below their maximums.")
    red_offset_mm = _num_list(value["red_offset_mm"], "red_offset_mm", 2, -20.0, 20.0)
    red_scale = _num_list(value["red_scale"], "red_scale", 2, 0.5, 2.0)

    cor_source = value["cor_source"]
    if not isinstance(cor_source, str) or cor_source not in _COR_SOURCES:
        raise ValueError('Lens cor_source must be "station", "path", "spool" or "none".')
    cor_sha256 = value["cor_sha256"]
    if cor_source == "none":
        if cor_sha256 is not None:
            raise ValueError('Lens cor_sha256 must be null when cor_source is "none".')
    elif not isinstance(cor_sha256, str) or not _SHA256_RE.fullmatch(cor_sha256):
        raise ValueError("Lens cor_sha256 must be 64 lowercase hex characters.")
    cor_label = value["cor_label"]
    if not isinstance(cor_label, str) or not _is_unicode_text(cor_label, 80):
        raise ValueError("Lens cor_label must be printable text of at most 80 characters.")

    face_width_mm = _finite_range(value["face_width_mm"], "face_width_mm", 10.0, field_size_mm)
    face_height_mm = _finite_range(value["face_height_mm"], "face_height_mm", 10.0, field_size_mm)
    centre_mm = _num_list(value["centre_mm"], "centre_mm", 2, -half, half)
    if not (
        window_mm[0] <= centre_mm[0] <= window_mm[2]
        and window_mm[1] <= centre_mm[1] <= window_mm[3]
    ):
        raise ValueError("Lens centre_mm must lie inside window_mm.")
    rotation_deg = _finite_range(value["rotation_deg"], "rotation_deg", -360.0, 360.0)
    engrave_window_mm = _num_list(
        value["engrave_window_mm"],
        "engrave_window_mm",
        4,
        0.0,
        max(face_width_mm, face_height_mm),
    )
    ex0, ey0, ex1, ey1 = engrave_window_mm
    if not (0.0 <= ex0 < ex1 <= face_width_mm and 0.0 <= ey0 < ey1 <= face_height_mm):
        raise ValueError("Lens engrave_window_mm must lie inside the work area.")
    rad = math.radians(rotation_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    tol = 1e-6
    for fx, fy in ((ex0, ey0), (ex1, ey0), (ex1, ey1), (ex0, ey1)):
        dx = fx - face_width_mm / 2.0
        dy = face_height_mm / 2.0 - fy
        px = centre_mm[0] + dx * cos_a - dy * sin_a
        py = centre_mm[1] + dx * sin_a + dy * cos_a
        if not (
            window_mm[0] - tol <= px <= window_mm[2] + tol
            and window_mm[1] - tol <= py <= window_mm[3] + tol
        ):
            raise ValueError(
                "The work area's engrave window reaches outside the lens's field window."
            )

    return {
        "lens_id": lens_id,
        "display_name": display_name.strip(),
        "focal_distance_mm": focal_distance_mm,
        "field_size_mm": field_size_mm,
        "scale_x": scale_x,
        "scale_y": scale_y,
        "swap_xy": value["swap_xy"],
        "flip_x": value["flip_x"],
        "flip_y": value["flip_y"],
        "window_mm": window_mm,
        "red_offset_mm": red_offset_mm,
        "red_scale": red_scale,
        "cor_source": cor_source,
        "cor_sha256": cor_sha256,
        "cor_label": cor_label.strip(),
        "face_width_mm": face_width_mm,
        "face_height_mm": face_height_mm,
        "centre_mm": centre_mm,
        "rotation_deg": rotation_deg,
        "engrave_window_mm": engrave_window_mm,
    }


def _check_job_fields(job: SpoolJob) -> None:
    _check_job_id(job.job_id)
    _check_attempt(job.attempt)
    if not _is_one_of(job.kind, JOB_KINDS):
        raise ValueError('The job kind must be "order" or "test".')
    if not _is_printable(job.label, 80):
        raise ValueError("The label must be at most 80 printable characters.")
    if not _is_printable(job.order_ref, 40):
        raise ValueError("The order reference must be at most 40 printable characters.")
    if not isinstance(job.material, str) or not _MATERIAL_RE.fullmatch(job.material):
        raise ValueError("The material must be 1 to 40 characters from a-z, 0-9 and -.")
    if not isinstance(job.artwork_sha256, str) or not _SHA256_RE.fullmatch(job.artwork_sha256):
        raise ValueError("The artwork SHA-256 must be 64 lowercase hex characters.")
    if job.passes is not None:
        check_passes(job.passes)
    if job.test_spec is not None:
        if job.kind != "test":
            raise ValueError('Only a job of kind "test" may carry a test_spec.')
        if job.passes is not None:
            raise ValueError("A job cannot carry both passes and test_spec.")
        _check_test_spec(job.test_spec)
    if job.preview is not None:
        check_preview_settings(job.preview)


def _check_event(event: SpoolEvent) -> None:
    _check_event_id(event.event_id)
    _check_job_id(event.job_id)
    _check_attempt(event.attempt)
    if not _is_one_of(event.type, EVENT_TYPES):
        raise ValueError("The event type must be one of the seven types of the device API.")
    _check_time(event.at, "event")
    if not _is_unicode_text(event.detail, 500):
        raise ValueError("The event detail must be text of at most 500 characters.")


def _check_reason(value: object) -> str:
    if not (isinstance(value, str) and 1 <= len(value) <= 500 and value.isprintable()):
        raise ValueError("The reject reason must be 1 to 500 printable characters.")
    return value


def _check_json_value(value: object, depth: int = 0) -> None:
    bad = "The station block must be a JSON object with text keys and plain, finite values."
    if depth > _MAX_JSON_DEPTH:
        raise ValueError(bad)
    if value is None or isinstance(value, bool | int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(bad)
        return
    if isinstance(value, str):
        if not _is_unicode_text(value, MAX_STATUS_FILE_BYTES):
            raise ValueError(bad)
        return
    if isinstance(value, list | tuple):
        for item in value:
            _check_json_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not _is_unicode_text(key, 200):
                raise ValueError(bad)
            _check_json_value(item, depth + 1)
        return
    raise ValueError(bad)


def _check_station(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("The station block must be a JSON object.")
    _check_json_value(value)
    return value


def _check_have_entry(entry: object) -> tuple[str, int, str]:
    if not isinstance(entry, tuple | list) or len(entry) != 3:
        raise ValueError("Each have entry must be a (job_id, attempt, state) triple.")
    job_id, attempt, state = entry
    _check_job_id(job_id)
    _check_attempt(attempt)
    if not _is_one_of(state, HAVE_STATES):
        raise ValueError("The job state in have must be queued, ready, previewing or marking.")
    return (job_id, attempt, state)


# ------------------------------------------------------------------------ JSON in and out


def _dumps(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode(
        "ascii"
    )


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _Unusable("has a key twice")
        result[key] = value
    return result


def _no_constants(_name: str) -> object:
    raise _Unusable("holds NaN or Infinity")


def _bounded_int(text: str) -> int:
    if len(text) > 12:
        raise _Unusable("holds a number that is too long")
    return int(text)


def _loads(data: bytes, what: str) -> dict[str, object]:
    """Parse strict ASCII JSON into an object, or raise _Unusable with a safe message."""
    if not data.isascii():
        raise _Unusable(f"The {what} file is not plain ASCII.")
    try:
        obj = json.loads(
            data.decode("ascii"),
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constants,
            parse_int=_bounded_int,
        )
    except _Unusable as exc:
        raise _Unusable(f"The {what} file {exc}.") from None
    except (ValueError, RecursionError):
        raise _Unusable(f"The {what} file is not valid JSON.") from None
    if not isinstance(obj, dict):
        raise _Unusable(f"The {what} file is not a JSON object.")
    return obj


def _exact_keys(obj: dict[str, object], keys: tuple[str, ...], what: str) -> None:
    for key in keys:
        if key not in obj:
            raise _Unusable(f'The {what} file is missing "{key}".')
    if len(obj) != len(keys):
        raise _Unusable(f"The {what} file has a key that is not allowed.")


def _job_from_json(data: bytes, job_id: str, attempt: int) -> SpoolJob:
    obj = _loads(data, "job")
    for key in _JOB_KEYS:
        if key not in obj:
            raise _Unusable(f'The job file is missing "{key}".')
    allowed = (*_JOB_KEYS, *_OPTIONAL_JOB_KEYS)
    for key in obj:
        if key not in allowed:
            raise _Unusable("The job file has a key that is not allowed.")
    artwork = obj["artwork_svg"]
    if not (isinstance(artwork, str) and artwork.isascii() and len(artwork) <= MAX_ARTWORK_BYTES):
        raise _Unusable("The job's artwork is not ASCII text of at most 1,000,000 characters.")
    passes: tuple[dict[str, object], ...] | None = None
    if "passes" in obj:
        try:
            passes = check_passes(obj["passes"])
        except ValueError as exc:
            raise _Unusable(str(exc)) from None
    test_spec: str | None = None
    if "test_spec" in obj:
        try:
            test_spec = _check_test_spec(obj["test_spec"])
        except ValueError as exc:
            raise _Unusable(str(exc)) from None
    preview: dict[str, object] | None = None
    if "preview" in obj:
        try:
            preview = check_preview_settings(obj["preview"])
        except ValueError as exc:
            raise _Unusable(str(exc)) from None
    job = SpoolJob(
        job_id=obj["job_id"],  # type: ignore[arg-type]
        attempt=obj["attempt"],  # type: ignore[arg-type]
        kind=obj["kind"],  # type: ignore[arg-type]
        label=obj["label"],  # type: ignore[arg-type]
        order_ref=obj["order_ref"],  # type: ignore[arg-type]
        material=obj["material"],  # type: ignore[arg-type]
        artwork_sha256=obj["artwork_sha256"],  # type: ignore[arg-type]
        artwork_svg=artwork.encode("ascii"),
        passes=passes,
        test_spec=test_spec,
        preview=preview,
    )
    try:
        _check_job_fields(job)
    except ValueError as exc:
        raise _Unusable(str(exc)) from None
    if job.job_id != job_id or job.attempt != attempt:
        raise _Unusable("The job file's name does not match its job id and attempt.")
    return job


def _event_from_json(data: bytes, event_id: str) -> SpoolEvent:
    obj = _loads(data, "event")
    _exact_keys(obj, _EVENT_KEYS, "event")
    event = SpoolEvent(**obj)  # type: ignore[arg-type]
    try:
        _check_event(event)
    except ValueError as exc:
        raise _Unusable(str(exc)) from None
    if event.event_id != event_id:
        raise _Unusable("The event file's name does not match its event id.")
    return event


def _status_from_json(data: bytes) -> SpoolStatus:
    obj = _loads(data, "status")
    _exact_keys(obj, _STATUS_KEYS, "status")
    have_list = obj["have"]
    if not isinstance(have_list, list):
        raise _Unusable("The status file's have is not a list.")
    try:
        station = _check_station(obj["station"])
        have = []
        for item in have_list:
            if not isinstance(item, dict) or sorted(item) != sorted(_HAVE_KEYS):
                raise _Unusable("A have entry in the status file has the wrong keys.")
            have.append(_check_have_entry((item["job_id"], item["attempt"], item["state"])))
        written_at = _check_time(obj["written_at"], "status")
    except ValueError as exc:
        raise _Unusable(str(exc)) from None
    return SpoolStatus(station=station, have=tuple(have), written_at=written_at)


# ------------------------------------------------------------------------- file helpers


def _retry_on_windows(action: Callable[[], _T]) -> _T:
    """Run ``action``; on Windows, retry briefly while another handle holds the file."""
    if os.name != "nt":
        return action()
    for _ in range(_WINDOWS_RETRIES):
        try:
            return action()
        except PermissionError:
            time.sleep(0.004)
    return action()


def _read_flags() -> int:
    flags = os.O_RDONLY
    for name in ("O_BINARY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    return flags


def _read_regular(path: Path, cap: int, what: str) -> bytes:
    """Read a regular file of at most ``cap`` bytes without following a symlink.

    Raises FileNotFoundError if it vanished, _Unusable for anything else wrong.
    """
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise _Unusable(f"The {what} file is not a regular file.")
        fd = _retry_on_windows(lambda: os.open(path, _read_flags()))
    except FileNotFoundError:
        raise
    except OSError:
        raise _Unusable(f"The {what} file could not be opened.") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _Unusable(f"The {what} file is not a regular file.")
        if info.st_size > cap:
            raise _Unusable(f"The {what} file is larger than {cap:,} bytes.")
        chunks: list[bytes] = []
        size = 0
        while size <= cap:
            chunk = os.read(fd, min(65_536, cap + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > cap:
            raise _Unusable(f"The {what} file is larger than {cap:,} bytes.")
        return b"".join(chunks)
    except OSError:
        raise _Unusable(f"The {what} file could not be read.") from None
    finally:
        os.close(fd)


def _fsync_folder(folder: Path) -> None:
    if os.name != "posix":
        return  # Windows cannot open a folder for fsync; NTFS journals the rename.
    fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _is_real_folder(folder: Path) -> bool:
    """True if ``folder`` is a folder and not a symlink or junction to one."""
    try:
        info = os.lstat(folder)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not os.path.isjunction(folder)


def _publish_new(temp: Path, final: Path) -> bool:
    """Give ``temp`` the name ``final`` unless something has that name; True if it did.

    One atomic step that refuses an existing name, so of two writers racing for one name
    exactly one wins: a hard link on POSIX (``temp`` is then unlinked), a rename on
    Windows, where rename never replaces.
    """
    try:
        if os.name == "posix":
            os.link(temp, final, follow_symlinks=False)
        else:
            _retry_on_windows(lambda: os.rename(temp, final))
    except FileExistsError:
        return False
    if os.name == "posix":
        with contextlib.suppress(OSError):  # left behind, it is a stale dot-file
            os.unlink(temp)
    return True


def _safe_name(name: str) -> str:
    return repr(name[:80])


@dataclass(frozen=True)
class _Entry:
    order: int
    name: str
    match: re.Match[str]


class Spool:
    """Both ends of the spool. See the module docstring for the rules."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._root = Path(root)
        self._unremovable: set[str] = set()  # logged once each; see _remove

    def ensure_layout(self) -> None:
        """Create the spool folder and its six folders if they are missing."""
        self._root.mkdir(parents=True, exist_ok=True)
        for name in FOLDERS:
            (self._root / name).mkdir(exist_ok=True)

    # ------------------------------------------------------------------ fetcher side

    def write_job(self, job: SpoolJob) -> bool:
        """Put a job in the inbox. False, and nothing changed, if its file is there or a
        reject for the same pair is waiting."""
        _check_job_fields(job)
        artwork = job.artwork_svg
        if not (isinstance(artwork, bytes) and artwork.isascii()):
            raise ValueError("The artwork must be ASCII bytes.")
        if len(artwork) > MAX_ARTWORK_BYTES:
            raise ValueError("The artwork must be at most 1,000,000 bytes.")
        fields: dict[str, object] = {key: getattr(job, key) for key in _JOB_KEYS}
        fields["artwork_svg"] = artwork.decode("ascii")
        if job.passes is not None:
            fields["passes"] = list(check_passes(job.passes))
        if job.test_spec is not None:
            fields["test_spec"] = job.test_spec
        if job.preview is not None:
            fields["preview"] = check_preview_settings(job.preview)
        data = _dumps(fields)
        if len(data) > MAX_JOB_FILE_BYTES:
            raise ValueError("The job file would be larger than 1,500,000 bytes.")
        folder = self._root / INBOX
        name = f"{job.job_id}.{job.attempt}.job.json"
        reject = self._root / REJECTS / f"{job.job_id}.{job.attempt}.reject.json"
        if os.path.lexists(folder / name) or os.path.lexists(reject):
            return False
        return self._write(folder, name, data, _JOB_NAME, replace=False)

    def write_cancel(self, job_id: str, attempt: int) -> None:
        """Ask the station to cancel a job. An existing cancel is left as it is."""
        name = f"{_check_job_id(job_id)}.{_check_attempt(attempt)}.cancel"
        self._write_once(self._root / CANCEL, name, b"", _CANCEL_NAME)

    def write_reject(self, job_id: str, attempt: int, reason: str) -> None:
        """Tell the station about a job the fetcher could not pass on. Nothing is written
        while that pair's job file waits in the inbox: the first word on a pair stands."""
        pair = f"{_check_job_id(job_id)}.{_check_attempt(attempt)}"
        data = _dumps({"reason": _check_reason(reason)})
        if os.path.lexists(self._root / INBOX / f"{pair}.job.json"):
            _LOG.warning("Did not write a reject for %s: its job file is waiting.", pair)
            return
        self._write_once(self._root / REJECTS, f"{pair}.reject.json", data, _REJECT_NAME)

    def write_ack(self, event_id: str) -> None:
        """Tell the station the backend has this event on record."""
        name = f"{_check_event_id(event_id)}.ack"
        self._write_once(self._root / ACKS, name, b"", _ACK_NAME)

    def waiting(self, folder: str) -> int:
        """How many files with valid names wait in the inbox, cancel, rejects or acks
        folder: what the station has not taken yet. Removes nothing."""
        pattern = _INTAKE.get(folder)
        if pattern is None:
            raise ValueError("Only the inbox, cancel, rejects and acks folders can be counted.")
        return len(self._scan(self._root / folder, pattern, sweep=False))

    def outbox_event_ids(self, limit: int = 50) -> frozenset[str]:
        """Up to ``limit`` event ids waiting in the outbox (oldest first), from file names
        alone without reading or parsing the files."""
        if type(limit) is not int or limit < 0:
            raise ValueError("The limit must be a whole number of 0 or more.")
        if limit == 0:
            return frozenset()
        entries = self._scan(self._root / OUTBOX, _EVENT_NAME, sweep=False)[:limit]
        return frozenset(entry.match.group(1) for entry in entries)

    def read_events(self, limit: int = 50) -> list[SpoolEvent]:
        """Up to ``limit`` events from the outbox, oldest first. Removes nothing."""
        if type(limit) is not int or limit < 0:
            raise ValueError("The limit must be a whole number of 0 or more.")
        events: list[SpoolEvent] = []
        if limit == 0:
            return events
        folder = self._root / OUTBOX
        for entry in self._scan(folder, _EVENT_NAME, sweep=False):
            try:
                data = _read_regular(folder / entry.name, MAX_EVENT_FILE_BYTES, "event")
                events.append(_event_from_json(data, entry.match.group(1)))
            except FileNotFoundError:
                continue
            except _Unusable as exc:
                _LOG.warning("Skipped event file %s: %s", _safe_name(entry.name), exc)
                continue
            if len(events) >= limit:
                break
        return events

    def read_status(self) -> SpoolStatus | None:
        """The station's last status, or None if there is none or it cannot be used."""
        path = self._root / STATE / STATUS_NAME
        try:
            return _status_from_json(_read_regular(path, MAX_STATUS_FILE_BYTES, "status"))
        except FileNotFoundError:
            return None
        except _Unusable as exc:
            _LOG.warning("Ignored the status file: %s", exc)
            return None

    def write_preview_settings(self, settings: dict[str, object] | None) -> None:
        """Write or remove the shared non-emitting red-preview preferences in ``state/``.

        ``None`` removes the file so the station uses its ``station.toml`` defaults.
        """
        folder = self._root / STATE
        if settings is None:
            if _is_real_folder(folder):
                self._remove_quietly(folder, PREVIEW_NAME)
            return
        checked = check_preview_settings(settings)
        data = _dumps(checked)
        if len(data) > MAX_PREVIEW_FILE_BYTES:
            raise ValueError("The preview settings file is too large.")
        self._write(folder, PREVIEW_NAME, data, None, replace=True)

    def read_preview_settings(self) -> dict[str, object] | None:
        """The shared red-preview preferences from ``state/preview.json``, or None."""
        path = self._root / STATE / PREVIEW_NAME
        try:
            raw = _loads(_read_regular(path, MAX_PREVIEW_FILE_BYTES, "preview"), "preview")
            return check_preview_settings(raw)
        except FileNotFoundError:
            return None
        except (_Unusable, ValueError) as exc:
            _LOG.warning("Ignored the preview settings file: %s", exc)
            return None

    def cor_blob_path(self, sha256: str) -> Path:
        """Path to an uploaded ``.cor`` table inside ``state/``."""
        if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
            raise ValueError("The correction file SHA-256 must be 64 lowercase hex characters.")
        return self._root / STATE / f"{COR_PREFIX}{sha256}.cor"

    def has_cor_blob(self, sha256: str) -> bool:
        path = self.cor_blob_path(sha256)
        try:
            return stat.S_ISREG(path.stat(follow_symlinks=False).st_mode)
        except OSError:
            return False

    def write_cor_blob(self, data: bytes) -> dict[str, object]:
        """Validate and atomically store an uploaded ``.cor`` table in ``state/``."""
        info = inspect_cor_bytes(data)
        name = f"{COR_PREFIX}{info['sha256']}.cor"
        self._write(self._root / STATE, name, bytes(data), None, replace=True)
        return info

    def write_lens_settings(self, settings: dict[str, object] | None) -> None:
        """Write or remove the active lens override in ``state/lens.json``."""
        folder = self._root / STATE
        if settings is None:
            if _is_real_folder(folder):
                self._remove_quietly(folder, LENS_NAME)
            return
        checked = check_lens_settings(settings)
        data = _dumps(checked)
        if len(data) > MAX_LENS_FILE_BYTES:
            raise ValueError("The lens settings file is too large.")
        self._write(folder, LENS_NAME, data, None, replace=True)

    def read_lens_settings(self) -> dict[str, object] | None:
        """The active lens override from ``state/lens.json``, or None."""
        path = self._root / STATE / LENS_NAME
        try:
            raw = _loads(_read_regular(path, MAX_LENS_FILE_BYTES, "lens"), "lens")
            return check_lens_settings(raw)
        except FileNotFoundError:
            return None
        except (_Unusable, ValueError) as exc:
            _LOG.warning("Ignored the lens settings file: %s", exc)
            return None

    # ------------------------------------------------------------------ station side

    def take_jobs(self) -> list[tuple[SpoolJob | None, str, Path]]:
        """Up to 20 jobs from the inbox, oldest first, as (job, "", path) or
        (None, problem, path). Nothing is removed until the station calls ``discard``."""
        folder = self._root / INBOX
        result: list[tuple[SpoolJob | None, str, Path]] = []
        for entry in self._scan(folder, _JOB_NAME, sweep=True):
            if len(result) >= JOBS_PER_TAKE:
                break
            path = folder / entry.name
            job_id, attempt = entry.match.group(1), int(entry.match.group(2))
            try:
                data = _read_regular(path, MAX_JOB_FILE_BYTES, "job")
                result.append((_job_from_json(data, job_id, attempt), "", path))
            except FileNotFoundError:
                continue
            except _Unusable as exc:
                result.append((None, str(exc), path))
        return result

    def take_cancels(self) -> list[tuple[str, int, Path]]:
        """Up to 200 cancels, oldest first. A cancel means its name, whatever it holds."""
        folder = self._root / CANCEL
        entries = self._scan(folder, _CANCEL_NAME, sweep=True)[:ENTRIES_PER_TAKE]
        return [(e.match.group(1), int(e.match.group(2)), folder / e.name) for e in entries]

    def take_rejects(self) -> list[tuple[str, int, str, Path]]:
        """Up to 200 rejects, oldest first, as (job_id, attempt, reason, path)."""
        folder = self._root / REJECTS
        result: list[tuple[str, int, str, Path]] = []
        for entry in self._scan(folder, _REJECT_NAME, sweep=True)[:ENTRIES_PER_TAKE]:
            path = folder / entry.name
            try:
                data = _read_regular(path, MAX_REJECT_FILE_BYTES, "reject")
                obj = _loads(data, "reject")
                _exact_keys(obj, ("reason",), "reject")
                reason = _check_reason(obj["reason"])
            except FileNotFoundError:
                continue
            except (_Unusable, ValueError) as exc:
                _LOG.warning("Reject file %s has no usable reason: %s", _safe_name(entry.name), exc)
                reason = _UNREADABLE_REJECT
            result.append((entry.match.group(1), int(entry.match.group(2)), reason, path))
        return result

    def take_acks(self) -> list[tuple[str, Path]]:
        """Up to 200 acknowledged event ids, oldest first."""
        folder = self._root / ACKS
        entries = self._scan(folder, _ACK_NAME, sweep=True)[:ENTRIES_PER_TAKE]
        return [(e.match.group(1), folder / e.name) for e in entries]

    def write_event(self, event: SpoolEvent) -> None:
        """Put an event in the outbox. An identical file is left alone, so the station
        can call this for every unacknowledged event on every pass."""
        _check_event(event)
        data = _dumps({key: getattr(event, key) for key in _EVENT_KEYS})
        folder = self._root / OUTBOX
        name = f"{event.event_id}.event.json"
        try:
            if _read_regular(folder / name, MAX_EVENT_FILE_BYTES, "event") == data:
                return
        except (FileNotFoundError, _Unusable):
            pass
        self._scan(folder, _EVENT_NAME, sweep=True)
        self._write(folder, name, data, _EVENT_NAME, replace=True)

    def remove_event(self, event_id: str) -> None:
        """Remove an acknowledged event from the outbox. A missing file is fine; whatever
        else stands under that name is removed too, and a failure is logged, not raised."""
        name = f"{_check_event_id(event_id)}.event.json"
        if _is_real_folder(self._root / OUTBOX):
            self._remove_quietly(self._root / OUTBOX, name)

    def write_status(self, status: SpoolStatus) -> None:
        """Replace the status file."""
        station = _check_station(status.station)
        if not isinstance(status.have, tuple | list):
            raise ValueError("The have list must be a sequence of (job_id, attempt, state).")
        have = [_check_have_entry(entry) for entry in status.have]
        written_at = _check_time(status.written_at, "status")
        try:
            data = _dumps(
                {
                    "station": station,
                    "have": [dict(zip(_HAVE_KEYS, entry, strict=True)) for entry in have],
                    "written_at": written_at,
                }
            )
        except (TypeError, ValueError):
            raise ValueError("The station block could not be written as JSON.") from None
        if len(data) > MAX_STATUS_FILE_BYTES:
            raise ValueError("The status file would be larger than 262,144 bytes.")
        folder = self._root / STATE
        self._scan(folder, _STATE_NAMES, sweep=True)
        self._write(folder, STATUS_NAME, data, None, replace=True)

    def discard(self, path: Path) -> None:
        """Remove a file the station took from the inbox, cancel, rejects or acks folder.

        Anything else raises ValueError. A file that is already gone is fine. Whatever
        the fetcher put under that name since (a link, a folder) is removed too, and a
        failure is logged, never raised.
        """
        target = Path(path)
        allowed = False
        for folder_name, pattern in _INTAKE.items():
            folder = self._root / folder_name
            if target.parent == folder and pattern.fullmatch(target.name):
                allowed = _is_real_folder(folder)
                break
        if not allowed:
            raise ValueError(
                "The station may only discard files from the inbox, cancel, rejects and"
                " acks folders."
            )
        self._remove_quietly(target.parent, target.name)

    # ------------------------------------------------------------------------ helpers

    def _scan(self, folder: Path, pattern: re.Pattern[str], *, sweep: bool) -> list[_Entry]:
        """Regular files with valid names in ``folder``, oldest first.

        With ``sweep`` (station only), also removes up to 100 entries with bad names or
        of the wrong kind, and dot-files older than 10 minutes.
        """
        if not _is_real_folder(folder):
            if os.path.lexists(folder):
                _LOG.error("Spool folder %s is not a plain folder; not reading it.", folder)
            return []
        entries: list[_Entry] = []
        budget = REMOVALS_PER_CALL if sweep else 0
        stale_before = time.time_ns() - STALE_TEMP_NS
        try:
            listing = list(os.scandir(folder))
        except OSError:
            return []
        for item in listing:
            try:
                info = item.stat(follow_symlinks=False)
            except OSError:
                continue
            if item.name.startswith("."):
                if budget and info.st_mtime_ns < stale_before:
                    budget -= 1
                    self._remove(folder, item.name, info)
                continue
            match = pattern.fullmatch(item.name)
            if match is not None and stat.S_ISREG(info.st_mode):
                entries.append(_Entry(info.st_mtime_ns, item.name, match))
            elif budget:
                budget -= 1
                if self._remove(folder, item.name, info):
                    _LOG.warning(
                        "Removed %s from %s: not a spool file.", _safe_name(item.name), folder
                    )
        entries.sort(key=lambda entry: (entry.order, entry.name))
        return entries

    def _write_once(self, folder: Path, name: str, data: bytes, pattern: re.Pattern[str]) -> None:
        if not os.path.lexists(folder / name):
            self._write(folder, name, data, pattern, replace=False)

    def _write(
        self,
        folder: Path,
        name: str,
        data: bytes,
        pattern: re.Pattern[str] | None,
        *,
        replace: bool,
    ) -> bool:
        """Write ``data`` to ``folder/name`` atomically and durably; True if it was written.

        With ``pattern``, the file is stamped later than every file with a valid name
        already in the folder, which is what "oldest first" reads. Without ``replace``,
        nothing is written if the name exists by the time the file is published (False).
        """
        temp = folder / f".{name}.{secrets.token_hex(8)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        for extra in ("O_BINARY", "O_NOFOLLOW", "O_CLOEXEC"):
            flags |= getattr(os, extra, 0)
        fd = os.open(temp, flags, 0o660)
        try:
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
                os.fsync(fd)
            finally:
                os.close(fd)
            if pattern is not None:
                stamp = time.time_ns()
                for entry in self._scan(folder, pattern, sweep=False):
                    stamp = max(stamp, entry.order + STAMP_STEP_NS)
                os.utime(temp, ns=(stamp, stamp))
            if replace:
                self._replace(temp, folder, name)
                published = True
            else:
                published = _publish_new(temp, folder / name)
            if not published:
                os.unlink(temp)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise
        if published:
            _fsync_folder(folder)
        return published

    def _replace(self, temp: Path, folder: Path, name: str) -> None:
        """``os.replace`` onto ``folder/name``, removing a folder planted under that name
        first. A folder planted again in between is removed once more; then any error
        is raised."""
        final = folder / name
        for last in (False, True):
            info = _lstat_or_none(final)
            if info is not None and _is_planted_folder(final, info):
                self._remove(folder, name, info)
            try:
                _retry_on_windows(lambda: os.replace(temp, final))
                return
            except OSError:
                info = _lstat_or_none(final)
                if last or info is None or not _is_planted_folder(final, info):
                    raise

    def _remove_quietly(self, folder: Path, name: str) -> None:
        """Remove whatever stands under ``folder/name``; never raise. For ``discard`` and
        ``remove_event``, where the fetcher may have swapped the file for something else."""
        try:
            info = os.lstat(folder / name)
        except FileNotFoundError:
            return
        except OSError as exc:
            _LOG.warning("Could not look at %s in %s: %s", _safe_name(name), folder, exc)
            return
        self._remove(folder, name, info)

    def _remove(self, folder: Path, name: str, info: os.stat_result) -> bool:
        """Remove one entry without following it; True if it is gone. A link is removed,
        not followed; a folder (not a link to one) is removed with what it holds. Errors
        are logged, once per entry, and not raised."""
        path = folder / name
        try:
            if _is_planted_folder(path, info):
                shutil.rmtree(path)
            else:
                _retry_on_windows(lambda: os.unlink(path))
        except FileNotFoundError:
            pass
        except OSError as exc:
            key = str(path)
            if key not in self._unremovable:
                if len(self._unremovable) >= _MAX_REMEMBERED:
                    self._unremovable.clear()
                self._unremovable.add(key)
                _LOG.warning("Could not remove %s from %s: %s", _safe_name(name), folder, exc)
            return False
        self._unremovable.discard(str(path))
        return True


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _is_planted_folder(path: Path, info: os.stat_result) -> bool:
    """A real folder: not a symlink, and on Windows not a junction (whose lstat says
    folder). A link of either kind is removed as a link, never walked."""
    return stat.S_ISDIR(info.st_mode) and not os.path.isjunction(path)
