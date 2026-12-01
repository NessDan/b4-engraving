"""Prepares a job in a child process, so that strange artwork cannot take the station down.

The contract is ``docs/superpowers/specs/contracts/jobs.md``, section ``worker.py``.

``prepare_job`` does three things, each also callable on its own:

1. ``write_inputs``: a new temporary folder gets the job, the material profile, the jig and
   field calibrations, the controller settings and the plan limits as plain JSON
   (``inputs.json``), and the artwork exactly as it came (``artwork.svg``).
2. ``run_worker``: ``python -P -m laserstation.jobs.worker FOLDER``, with a time limit. On
   Linux the child first limits its own address space to 600 MB (``limit_address_space``),
   before it reads anything. It parses the artwork (for a test grid: reads the grid's spec
   instead), makes the plan, compiles the mark job and the red-dot preview, and writes
   ``plan.json`` (``planner.plan_to_json``) and, for each compiled job, a manifest
   (``mark.json``, ``preview.json``) and its list packets as raw bytes (``mark.bin``,
   ``preview.bin``). When the job is refused (``ArtworkError``, ``PlanError``,
   ``ConfigError``) the child writes the reason to ``error.json`` and exits with
   ``REFUSED_EXIT``; the parent raises the same kind of error with that sentence. Running
   past the time limit is an ``ArtworkError`` ("This design took too long to prepare.");
   any other end of the child is a crash, also an ``ArtworkError``.
3. ``read_results``: strict parsers, no ``pickle``. Every file must be exactly what the
   child writes: known keys only, the right types, sizes that add up, a digest that matches
   the bytes, and a plan for this job.

``check_artwork`` checks new artwork from the backend against the engraving profile
(``parse_profile_svg``) in the same kind of child, ``python -P -m laserstation.jobs.worker
--check-artwork FOLDER`` with ``check.json`` (the profile's limits) and ``artwork.svg``. The
station's process then never parses hostile artwork itself: a big file costs it neither
memory nor time on its own threads. A refusal comes back as ``ArtworkError`` with the
profile's reason; running past the time limit or crashing is an ``ArtworkError`` too.

**The parent does not trust the child.** ``read_results`` checks only that what came back
is well formed. It does not check what it asks of the laser. Before the job is offered, the
caller must check the plan with ``jobs.planner.check_plan(plan, limits, field)`` and the
bytes with ``lmc.verify.verify_preview`` and ``verify_mark``; ``SafeLink.prepare`` verifies
the bytes again.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from pathlib import Path

import laserstation
from laserstation.errors import ArtworkError, ConfigError, PlanError
from laserstation.geometry.profile import ProfileLimits, parse_profile_svg
from laserstation.jobs.planner import (
    MAX_PLAN_JSON_BYTES,
    PlanLimits,
    make_plan,
    plan_from_json,
    plan_to_json,
)
from laserstation.jobs.testgrid import grid_spec_from_json, make_test_grid
from laserstation.lmc.compiler import (
    Chunk,
    CompiledJob,
    compile_mark,
    compile_preview,
    job_digest,
)
from laserstation.lmc.packets import LIST_BYTES
from laserstation.model import (
    CompiledPlan,
    ControllerSettings,
    FieldCalibration,
    JigCalibration,
    Job,
    JobState,
    LaserParams,
    MaterialProfile,
    PassSpec,
)

WORKER_MODULE = "laserstation.jobs.worker"
MEMORY_LIMIT_BYTES = 600 * 1024 * 1024
DEFAULT_TIMEOUT_S = 120.0
REFUSED_EXIT = 3
"""The child's exit code when it refused the job and wrote the reason to ``error.json``."""

INPUTS_NAME = "inputs.json"
ARTWORK_NAME = "artwork.svg"
PLAN_NAME = "plan.json"
ERROR_NAME = "error.json"
STDERR_NAME = "worker-stderr.txt"
INPUTS_FORMAT = "laserstation-worker-inputs-1"
COMPILED_FORMAT = "laserstation-compiled-1"

MAX_INPUTS_BYTES = 1_000_000
MAX_ARTWORK_BYTES = 2_000_000
MAX_MANIFEST_BYTES = 1_000_000
MAX_ERROR_BYTES = 4096
MAX_MESSAGE_CHARS = 500

TOO_LONG = "This design took too long to prepare."
CRASHED = "This design could not be prepared: the step that prepares it stopped with an error."
UNREADABLE = "This design's prepared files could not be read, so it was not prepared."

CHECK_ARG = "--check-artwork"
CHECK_NAME = "check.json"
CHECK_FORMAT = "laserstation-worker-check-1"
CHECK_TIMEOUT_S = 60.0
CHECK_TOO_LONG = "This design took too long to check."
CHECK_CRASHED = "This design could not be checked: the step that checks it stopped with an error."

_REFUSALS: dict[str, type[Exception]] = {
    "ArtworkError": ArtworkError,
    "PlanError": PlanError,
    "ConfigError": ConfigError,
}
_INPUT_KEYS = ("format", "job", "profile", "jig", "field", "settings", "limits", "test_spec")
_MANIFEST_KEYS = (
    "format",
    "kind",
    "dialect",
    "digest",
    "plan_digest",
    "commands",
    "marks",
    "est_seconds",
    "chunks",
)
_CHUNK_KEYS = ("packets", "est_seconds", "marks")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_PLAIN = re.compile(r"[^\x00-\x1f\x7f]+")
_ERROR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,79}")

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Prepared:
    """What the child handed back, parsed but not trusted. See the module docstring."""

    plan: CompiledPlan
    mark: CompiledJob
    preview: CompiledJob


# ------------------------------------------------------------------------ the parent


def prepare_job(  # noqa: PLR0917  (the contract in jobs.md fixes this signature)
    job: Job,
    artwork_svg: bytes,
    profile: MaterialProfile,
    jig: JigCalibration,
    field: FieldCalibration,
    settings: ControllerSettings,
    limits: PlanLimits,
    *,
    test_spec: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> Prepared:
    """Make the plan, the mark job and the preview of ``job`` in a child process.

    ``test_spec`` is a test grid's JSON (``testgrid.grid_spec_to_json``); the artwork is then
    not read. Raises ``ArtworkError`` for a crash, a timeout, a non-zero exit or output that
    cannot be read, and the child's own ``ArtworkError``, ``PlanError`` or ``ConfigError``
    when it refused the job. ``ValueError`` for a time limit that is not a positive number.

    **What comes back is not trusted.** The caller must run ``jobs.planner.check_plan`` on
    the plan and ``lmc.verify.verify_preview`` and ``verify_mark`` on the two jobs before
    offering it.
    """
    _check_timeout(timeout_s)
    with tempfile.TemporaryDirectory(prefix="laserstation-prepare-") as name:
        folder = Path(name)
        write_inputs(
            folder, job, artwork_svg, profile, jig, field, settings, limits, test_spec=test_spec
        )
        run_worker(folder, timeout_s=timeout_s)
        return read_results(folder, job, settings)


def write_inputs(  # noqa: PLR0917  (prepare_job's arguments, in its order)
    folder: str | os.PathLike[str],
    job: Job,
    artwork_svg: bytes,
    profile: MaterialProfile,
    jig: JigCalibration,
    field: FieldCalibration,
    settings: ControllerSettings,
    limits: PlanLimits,
    *,
    test_spec: str | None = None,
) -> None:
    """Write the child's inputs into ``folder``: ``inputs.json`` and ``artwork.svg``."""
    if type(artwork_svg) is not bytes:
        raise TypeError("the artwork must be given as bytes")
    if test_spec is not None and type(test_spec) is not str:
        raise TypeError("a test grid's spec must be given as text")
    document = {
        "format": INPUTS_FORMAT,
        "job": _plain(job),
        "profile": _plain(profile),
        "jig": _plain(jig),
        "field": _plain(field),
        "settings": _plain(settings),
        "limits": _plain(limits),
        "test_spec": test_spec,
    }
    data = json.dumps(document, ensure_ascii=True, allow_nan=False).encode("ascii")
    Path(folder, INPUTS_NAME).write_bytes(data)
    Path(folder, ARTWORK_NAME).write_bytes(artwork_svg)


def run_worker(folder: str | os.PathLike[str], *, timeout_s: float) -> None:
    """Run the child on ``folder`` and wait for it, at most ``timeout_s``.

    Returns when the child has written its results. Raises as ``prepare_job`` describes.
    """
    _check_timeout(timeout_s)
    _run_child([str(folder)], Path(folder), timeout_s, too_long=TOO_LONG, crashed=CRASHED)


def check_artwork(
    artwork_svg: bytes, limits: ProfileLimits, *, timeout_s: float = CHECK_TIMEOUT_S
) -> None:
    """Check new artwork against the engraving profile in a child process.

    Returns when ``parse_profile_svg(artwork_svg, limits)`` accepts it. Raises
    ``ArtworkError`` with the profile's own reason when it does not, and for a child that
    runs past ``timeout_s`` or stops any other way. ``ValueError`` for a time limit that is
    not a positive number.
    """
    _check_timeout(timeout_s)
    if type(artwork_svg) is not bytes:
        raise TypeError("the artwork must be given as bytes")
    with tempfile.TemporaryDirectory(prefix="laserstation-check-") as name:
        folder = Path(name)
        document = {"format": CHECK_FORMAT, "limits": _plain(limits)}
        data = json.dumps(document, ensure_ascii=True, allow_nan=False).encode("ascii")
        (folder / CHECK_NAME).write_bytes(data)
        (folder / ARTWORK_NAME).write_bytes(artwork_svg)
        _run_child(
            [CHECK_ARG, str(folder)],
            folder,
            timeout_s,
            too_long=CHECK_TOO_LONG,
            crashed=CHECK_CRASHED,
        )


def _run_child(
    args: list[str], folder: Path, timeout_s: float, *, too_long: str, crashed: str
) -> None:
    """``python -P -m laserstation.jobs.worker ARGS`` in ``folder``, at most ``timeout_s``.
    Returns on exit code 0; raises the child's refusal, or ``ArtworkError`` with
    ``too_long`` or ``crashed``."""
    command = [sys.executable, "-P", "-m", WORKER_MODULE, *args]
    with open(folder / STDERR_NAME, "wb") as stderr:
        try:
            result = subprocess.run(
                command,
                cwd=folder,
                env=_child_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            _LOG.warning(
                "A design's child process ran longer than %g s and was stopped.", timeout_s
            )
            raise ArtworkError(too_long) from None
    if result.returncode == 0:
        return
    if result.returncode == REFUSED_EXIT:
        raise _refusal(folder)
    _LOG.error(
        "A design's child process stopped with exit code %d (%s).",
        result.returncode,
        _error_name(folder / STDERR_NAME),
    )
    raise ArtworkError(crashed)


def read_results(
    folder: str | os.PathLike[str], job: Job, settings: ControllerSettings
) -> Prepared:
    """Read what the child wrote, strictly. ``ArtworkError`` unless every file is exactly
    what the child writes and the plan is for ``job``. Nothing here is trusted: see the
    module docstring."""
    folder = Path(folder)
    try:
        plan = plan_from_json(_read_file(folder / PLAN_NAME, MAX_PLAN_JSON_BYTES))
        mark = _read_compiled(folder, "mark", settings)
        preview = _read_compiled(folder, "preview", settings)
    except (OSError, ValueError, PlanError) as exc:
        _LOG.warning("The files of a prepared design could not be read (%s).", type(exc).__name__)
        raise ArtworkError(UNREADABLE) from exc
    if (plan.job_id, plan.attempt, plan.material) != (job.id, job.attempt, job.material):
        _LOG.warning("A prepared design came back with a plan for another job.")
        raise ArtworkError(UNREADABLE)
    return Prepared(plan=plan, mark=mark, preview=preview)


def _check_timeout(timeout_s: float) -> None:
    if type(timeout_s) not in (int, float) or not (math.isfinite(timeout_s) and timeout_s > 0):
        raise ValueError("the time limit for preparing a job must be a positive number of seconds")


def _child_environment() -> dict[str, str]:
    """The parent's environment, with the child importing this very copy of the package.

    One thread for the numeric libraries keeps their memory inside the child's limit.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(laserstation.__file__).resolve().parent.parent)
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    return env


def _refusal(folder: Path) -> Exception:
    """The child's refusal from ``error.json``, as the same kind of error; a crash if the
    file is not exactly a refusal."""
    try:
        document = _strict_json(_read_file(folder / ERROR_NAME, MAX_ERROR_BYTES))
        kind, message = document["kind"], document["message"]
        if (
            set(document) != {"kind", "message"}
            or kind not in _REFUSALS
            or type(message) is not str
            or len(message) > MAX_MESSAGE_CHARS
            or _PLAIN.fullmatch(message) is None
        ):
            raise ValueError("not a refusal")
    except (OSError, ValueError, KeyError, TypeError):
        _LOG.error("Preparing a design ended with a refusal that could not be read.")
        return ArtworkError(CRASHED)
    return _REFUSALS[kind](message)


def _error_name(path: Path) -> str:
    """The name of the exception on the last line of the child's error output, or a few
    words saying there was none. Never the message: it could hold part of a job."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 4096))
            tail = handle.read().decode("ascii", errors="replace")
    except OSError:
        return "no error output"
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    found = _ERROR_NAME.match(lines[-1]) if lines else None
    return found.group(0) if found else "no error name"


def _read_compiled(folder: Path, stem: str, settings: ControllerSettings) -> CompiledJob:
    """A compiled job from its manifest and its bytes. ``ValueError`` for anything else."""
    manifest = _strict_json(_read_file(folder / f"{stem}.json", MAX_MANIFEST_BYTES))
    _require(type(manifest) is dict and set(manifest) == set(_MANIFEST_KEYS), "manifest keys")
    _require(manifest["format"] == COMPILED_FORMAT, "manifest format")
    _require(manifest["kind"] == stem, "kind")
    _require(manifest["dialect"] == settings.dialect, "dialect")
    for key in ("digest", "plan_digest"):
        _require(type(manifest[key]) is str and _HEX64.fullmatch(manifest[key]), key)
    for key in ("commands", "marks"):
        _require(type(manifest[key]) is int and manifest[key] >= 0, key)
    _require(_is_seconds(manifest["est_seconds"]), "est_seconds")
    entries = manifest["chunks"]
    _require(type(entries) is list and 1 <= len(entries) <= settings.max_job_chunks, "chunks")
    for entry in entries:
        _require(type(entry) is dict and set(entry) == set(_CHUNK_KEYS), "chunk keys")
        packets = entry["packets"]
        _require(type(packets) is int and 1 <= packets <= settings.max_chunk_packets, "packets")
        _require(type(entry["marks"]) is int and entry["marks"] >= 0, "chunk marks")
        _require(_is_seconds(entry["est_seconds"]), "chunk est_seconds")

    size = sum(entry["packets"] for entry in entries) * LIST_BYTES
    data = _read_file(folder / f"{stem}.bin", size)
    _require(len(data) == size, "packet bytes")
    chunks = []
    offset = 0
    for entry in entries:
        packets = []
        for _ in range(entry["packets"]):
            packets.append(data[offset : offset + LIST_BYTES])
            offset += LIST_BYTES
        chunks.append(
            Chunk(packets=tuple(packets), est_seconds=entry["est_seconds"], marks=entry["marks"])
        )
    _require(job_digest(stem, settings.dialect, chunks) == manifest["digest"], "digest")
    return CompiledJob(
        kind=stem,  # type: ignore[arg-type]
        dialect=settings.dialect,
        chunks=tuple(chunks),
        digest=manifest["digest"],
        plan_digest=manifest["plan_digest"],
        commands=manifest["commands"],
        marks=manifest["marks"],
        est_seconds=manifest["est_seconds"],
    )


def _require(condition: object, what: str) -> None:
    if not condition:
        raise ValueError(f"the prepared files are wrong at: {what}")


def _is_seconds(value: object) -> bool:
    return type(value) is float and math.isfinite(value) and value >= 0


# ------------------------------------------------------------------- both sides


def _read_file(path: Path, limit: int) -> bytes:
    """At most ``limit`` bytes; ``ValueError`` if the file holds more."""
    with open(path, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name} is larger than it may be")
    return data


def _strict_json(data: bytes) -> object:
    """ASCII JSON with no repeated key and no NaN or infinity. ``ValueError`` otherwise."""
    return json.loads(data.decode("ascii"), object_pairs_hook=_unique, parse_constant=_constant)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document: dict[str, object] = {}
    for key, value in pairs:
        if key in document:
            raise ValueError(f"the key {key!r} appears twice")
        document[key] = value
    return document


def _constant(name: str) -> object:
    raise ValueError(f"{name} is not a number this station reads")


def _plain(value: object) -> object:
    """A frozen dataclass of the model as plain JSON data."""
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _plain(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, tuple | list):
        return [_plain(item) for item in value]
    if value is None or type(value) in (bool, int, float, str):
        return value
    raise TypeError(f"{type(value).__name__} cannot be handed to the worker")


def _tuples(value: object) -> object:
    """Lists back to tuples, as the model's dataclasses hold them."""
    if type(value) is list:
        return tuple(_tuples(item) for item in value)
    return value


def _fields_of(cls: type, value: object, what: str) -> dict[str, object]:
    """The values for ``cls``'s fields; ``ValueError`` unless ``value`` has exactly them."""
    names = [field.name for field in fields(cls)]
    if type(value) is not dict or set(value) != set(names):
        raise ValueError(f"{what} does not have exactly the fields of {cls.__name__}")
    return {name: _tuples(value[name]) for name in names}


# ------------------------------------------------------------------------- the child


@dataclass(frozen=True)
class _Inputs:
    job: Job
    artwork_svg: bytes
    profile: MaterialProfile
    jig: JigCalibration
    field: FieldCalibration
    settings: ControllerSettings
    limits: PlanLimits
    test_spec: str | None


def limit_address_space() -> None:
    """On Linux, limit this process's address space to ``MEMORY_LIMIT_BYTES`` (or to a lower
    limit already in force). Does nothing elsewhere."""
    if not sys.platform.startswith("linux"):
        return
    import resource  # noqa: PLC0415  (Linux only)

    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = MEMORY_LIMIT_BYTES if hard == resource.RLIM_INFINITY else min(hard, MEMORY_LIMIT_BYTES)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def main(argv: Sequence[str] | None = None) -> int:
    """The child: ``python -m laserstation.jobs.worker FOLDER`` prepares a job;
    ``... --check-artwork FOLDER`` only checks new artwork against the profile."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == CHECK_ARG:
        limit_address_space()
        return _check_in_child(Path(args[1]))
    if len(args) != 1:
        sys.stderr.write(f"usage: python -m laserstation.jobs.worker [{CHECK_ARG}] FOLDER\n")
        return 2
    limit_address_space()
    folder = Path(args[0])
    inputs = _read_inputs(folder)
    try:
        plan = _make_plan(inputs)
        mark = compile_mark(plan, inputs.field, inputs.settings)
        preview = compile_preview(plan, inputs.field, inputs.settings)
    except (ArtworkError, PlanError, ConfigError) as exc:
        return _refuse(folder, exc)
    (folder / PLAN_NAME).write_bytes(plan_to_json(plan))
    _write_compiled(folder, mark)
    _write_compiled(folder, preview)
    return 0


def _check_in_child(folder: Path) -> int:
    """Check ``artwork.svg`` with the limits in ``check.json``. A damaged ``check.json`` is a
    crash (``ValueError``), never a pass."""
    document = _strict_json(_read_file(folder / CHECK_NAME, MAX_INPUTS_BYTES))
    if type(document) is not dict or set(document) != {"format", "limits"}:
        raise ValueError("the check's inputs do not have exactly the expected keys")
    if document["format"] != CHECK_FORMAT:
        raise ValueError("the check's inputs are in another format")
    limits = ProfileLimits(**_fields_of(ProfileLimits, document["limits"], "the limits"))  # type: ignore[arg-type]
    try:
        parse_profile_svg(_read_file(folder / ARTWORK_NAME, MAX_ARTWORK_BYTES), limits)
    except ArtworkError as exc:
        return _refuse(folder, exc)
    return 0


def _refuse(folder: Path, exc: Exception) -> int:
    """Write the reason the job is refused to ``error.json``; the exit code to use."""
    kind = next(name for name, cls in _REFUSALS.items() if isinstance(exc, cls))
    refusal = {"kind": kind, "message": str(exc)[:MAX_MESSAGE_CHARS]}
    (folder / ERROR_NAME).write_bytes(json.dumps(refusal, ensure_ascii=True).encode("ascii"))
    return REFUSED_EXIT


def _read_inputs(folder: Path) -> _Inputs:
    """What the parent wrote. ``ValueError`` (a crash) for anything else."""
    document = _strict_json(_read_file(folder / INPUTS_NAME, MAX_INPUTS_BYTES))
    if type(document) is not dict or set(document) != set(_INPUT_KEYS):
        raise ValueError("the inputs do not have exactly the expected keys")
    if document["format"] != INPUTS_FORMAT:
        raise ValueError("the inputs are in another format")
    test_spec = document["test_spec"]
    if test_spec is not None and type(test_spec) is not str:
        raise ValueError("the test grid's spec is not text")

    job = _fields_of(Job, document["job"], "the job")
    job["state"] = JobState(job["state"])
    profile = _fields_of(MaterialProfile, document["profile"], "the material profile")
    passes = []
    for item in profile["passes"]:  # type: ignore[attr-defined]
        spec = _fields_of(PassSpec, item, "a pass")
        spec["params"] = LaserParams(**_fields_of(LaserParams, spec["params"], "a pass's params"))
        passes.append(PassSpec(**spec))  # type: ignore[arg-type]
    profile["passes"] = tuple(passes)
    return _Inputs(
        job=Job(**job),  # type: ignore[arg-type]
        artwork_svg=_read_file(folder / ARTWORK_NAME, MAX_ARTWORK_BYTES),
        profile=MaterialProfile(**profile),  # type: ignore[arg-type]
        jig=JigCalibration(**_fields_of(JigCalibration, document["jig"], "the jig")),  # type: ignore[arg-type]
        field=FieldCalibration(**_fields_of(FieldCalibration, document["field"], "the field")),  # type: ignore[arg-type]
        settings=ControllerSettings(
            **_fields_of(ControllerSettings, document["settings"], "the settings")  # type: ignore[arg-type]
        ),
        limits=PlanLimits(**_fields_of(PlanLimits, document["limits"], "the limits")),  # type: ignore[arg-type]
        test_spec=test_spec,
    )


def _make_plan(inputs: _Inputs) -> CompiledPlan:
    if inputs.test_spec is not None:
        spec = grid_spec_from_json(inputs.test_spec)
        return make_test_grid(inputs.job, spec, inputs.jig, inputs.field, inputs.limits)
    jig = inputs.jig
    profile_limits = ProfileLimits(
        face_width_mm=jig.face_width_mm,
        face_height_mm=jig.face_height_mm,
        engrave_window_mm=jig.engrave_window_mm,
    )
    artwork = parse_profile_svg(inputs.artwork_svg, profile_limits)
    return make_plan(
        inputs.job,
        artwork,
        inputs.profile,
        jig,
        inputs.field,
        inputs.limits,
        preview_outline=inputs.settings.preview_outline,
        preview_tolerance_mm=inputs.settings.preview_tolerance_mm,
    )


def _write_compiled(folder: Path, job: CompiledJob) -> None:
    """``<kind>.json``, the manifest, and ``<kind>.bin``, every packet in order."""
    manifest = {
        "format": COMPILED_FORMAT,
        "kind": job.kind,
        "dialect": job.dialect,
        "digest": job.digest,
        "plan_digest": job.plan_digest,
        "commands": job.commands,
        "marks": job.marks,
        "est_seconds": float(job.est_seconds),
        "chunks": [
            {"packets": len(c.packets), "est_seconds": float(c.est_seconds), "marks": c.marks}
            for c in job.chunks
        ],
    }
    data = json.dumps(manifest, ensure_ascii=True, allow_nan=False).encode("ascii")
    (folder / f"{job.kind}.json").write_bytes(data)
    with open(folder / f"{job.kind}.bin", "wb") as handle:
        for chunk in job.chunks:
            for packet in chunk.packets:
                handle.write(packet)


if __name__ == "__main__":
    sys.exit(main())
