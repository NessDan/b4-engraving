"""laserstation.jobs.worker: preparing a job in a child process that is not trusted.

The contract's worker line (jobs.md): a normal job; a child that runs past a tiny time
limit; a child that crashes; output tampered with on disk and caught by the verifier. Every
test here starts a real child process (``python -m laserstation.jobs.worker``).
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

import laserstation
import laserstation.jobs.worker as worker_module
from laserstation.config import StationConfig, load_station_config
from laserstation.errors import ArtworkError, PlanError
from laserstation.geometry.profile import ProfileLimits, parse_profile_svg
from laserstation.jobs.planner import check_plan, make_plan, plan_to_json
from laserstation.jobs.testgrid import GridAxis, GridSpec, grid_spec_to_json
from laserstation.jobs.worker import (
    MEMORY_LIMIT_BYTES,
    Prepared,
    check_artwork,
    prepare_job,
    read_results,
    run_worker,
    write_inputs,
)
from laserstation.lmc import opcodes as op
from laserstation.lmc.compiler import compile_mark, compile_preview
from laserstation.lmc.packets import COMMAND_BYTES, LIST_BYTES
from laserstation.lmc.verify import verify_mark, verify_preview
from laserstation.model import Job, JobState, LaserParams, PassSpec

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "station.example.toml"

HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n'
ROOT = (
    'xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90" '
    'data-engraving-profile="1"'
)


def svg(path: str) -> bytes:
    return f'{HEADER}<svg {ROOT}><path d="{path}"/></svg>\n'.encode("ascii")


SMALL = svg("M30 25 L40 25 L40 30 L30 30 Z")
"""A 10 x 5 mm rectangle inside the engrave window."""


@pytest.fixture(scope="module")
def config() -> StationConfig:
    return load_station_config(EXAMPLE)


def order(artwork: bytes, **changes: object) -> Job:
    job = Job(
        id="j_8Hw2",
        attempt=1,
        source="backend",
        kind="order",
        label="NESSDAN",
        order_ref="#1042",
        material="gold",
        artwork_sha256=hashlib.sha256(artwork).hexdigest(),
        state=JobState.READY,
        created_at="2026-11-16T15:04:05Z",
    )
    return replace(job, **changes)


def prepare(config: StationConfig, job: Job, artwork: bytes, **kwargs: object) -> Prepared:
    return prepare_job(
        job,
        artwork,
        config.materials[job.material],
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
        **kwargs,  # type: ignore[arg-type]
    )


def assert_trusted_checks_pass(config: StationConfig, prepared: Prepared) -> None:
    """What the caller must do with what the child hands back."""
    check_plan(prepared.plan, config.plan_limits, config.field)
    verify_preview(prepared.preview, config.field, config.controller)
    verify_mark(prepared.mark, prepared.plan, config.field, config.controller, config.mark_limits)


def prepared_in_folder(config: StationConfig, folder: Path, job: Job, artwork: bytes) -> None:
    write_inputs(
        folder,
        job,
        artwork,
        config.materials[job.material],
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
    )
    run_worker(folder, timeout_s=120.0)


# ------------------------------------------------------------------------ a normal job


def test_a_normal_job_is_prepared_in_a_child_and_passes_the_trusted_checks(
    config: StationConfig,
) -> None:
    job = order(SMALL)

    prepared = prepare(config, job, SMALL)

    assert (prepared.plan.job_id, prepared.plan.attempt) == (job.id, job.attempt)
    assert prepared.plan.material == "gold"
    assert prepared.mark.kind == "mark"
    assert prepared.preview.kind == "preview"
    assert prepared.mark.plan_digest == prepared.plan.digest
    assert prepared.preview.plan_digest == prepared.plan.digest
    assert all(type(packet) is bytes for c in prepared.mark.chunks for packet in c.packets)
    assert_trusted_checks_pass(config, prepared)


def test_the_child_makes_exactly_what_the_station_would_make_itself(
    config: StationConfig,
) -> None:
    job = order(SMALL)
    limits = ProfileLimits(
        face_width_mm=config.jig.face_width_mm,
        face_height_mm=config.jig.face_height_mm,
        engrave_window_mm=config.jig.engrave_window_mm,
    )
    plan = make_plan(
        job,
        parse_profile_svg(SMALL, limits),
        config.materials["gold"],
        config.jig,
        config.field,
        config.plan_limits,
    )

    prepared = prepare(config, job, SMALL)

    assert prepared.plan == plan
    assert prepared.mark == compile_mark(plan, config.field, config.controller)
    assert prepared.preview == compile_preview(plan, config.field, config.controller)


def test_a_test_grid_job_is_prepared_from_its_spec(config: StationConfig) -> None:
    gold = config.materials["gold"].passes[0]
    spec = GridSpec(
        grid_id="G1-GOLD-A",
        rows=GridAxis("power_pct", (40.0, 50.0)),
        columns=GridAxis("speed_mm_s", (1200.0, 1500.0)),
        base=gold,
        label=PassSpec("label", "contour", LaserParams(30.0, 1000.0, 45.0)),
    )
    job = order(SMALL, id="grid_1", source="local", kind="test", order_ref="")

    prepared = prepare(config, job, SMALL, test_spec=grid_spec_to_json(spec))

    names = [p.name for p in prepared.plan.passes]
    assert sorted(names[:4]) == ["cell r1 c1", "cell r1 c2", "cell r2 c1", "cell r2 c2"]
    assert names[4:] == ["label"]
    assert_trusted_checks_pass(config, prepared)


def test_artwork_outside_the_window_is_refused_with_the_childs_reason(
    config: StationConfig,
) -> None:
    outside = svg("M0.5 25 L10 25 L10 30 L0.5 30 Z")

    with pytest.raises(ArtworkError, match="window"):
        prepare(config, order(outside), outside)


def test_a_grid_on_an_order_is_refused_with_the_childs_reason(config: StationConfig) -> None:
    gold = config.materials["gold"].passes[0]
    spec = GridSpec(
        grid_id="G1",
        rows=GridAxis("power_pct", (40.0,)),
        columns=GridAxis("speed_mm_s", (1200.0,)),
        base=gold,
        label=PassSpec("label", "contour", LaserParams(30.0, 1000.0, 45.0)),
    )

    with pytest.raises(PlanError, match="test job"):
        prepare(config, order(SMALL), SMALL, test_spec=grid_spec_to_json(spec))


# ---------------------------------------------------------------- a child that fails


def test_a_child_that_runs_past_a_tiny_time_limit_is_stopped(config: StationConfig) -> None:
    with pytest.raises(ArtworkError, match="took too long"):
        prepare(config, order(SMALL), SMALL, timeout_s=0.01)


def test_a_child_that_crashes_is_an_artwork_error(tmp_path: Path) -> None:
    """Nothing to read in its folder: the child stops with an exception."""
    with pytest.raises(ArtworkError, match="could not be prepared"):
        run_worker(tmp_path, timeout_s=120.0)


def test_a_child_given_damaged_inputs_crashes_and_is_an_artwork_error(
    config: StationConfig, tmp_path: Path
) -> None:
    job = order(SMALL)
    write_inputs(
        tmp_path,
        job,
        SMALL,
        config.materials["gold"],
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
    )
    inputs = json.loads((tmp_path / "inputs.json").read_text(encoding="ascii"))
    inputs["field"]["laser"] = "on"
    (tmp_path / "inputs.json").write_text(json.dumps(inputs), encoding="ascii")

    with pytest.raises(ArtworkError, match="could not be prepared"):
        run_worker(tmp_path, timeout_s=120.0)


@pytest.mark.parametrize("timeout_s", [0.0, -1.0, float("nan"), float("inf")])
def test_a_time_limit_that_is_not_a_positive_number_is_refused(
    config: StationConfig, timeout_s: float
) -> None:
    with pytest.raises(ValueError, match="time limit"):
        prepare(config, order(SMALL), SMALL, timeout_s=timeout_s)


def test_nothing_is_left_behind_in_the_temporary_folder(
    config: StationConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    prepare(config, order(SMALL), SMALL)
    with pytest.raises(ArtworkError):
        prepare(config, order(SMALL), SMALL, timeout_s=0.01)

    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------- checking new artwork in a child


def window_of(config: StationConfig) -> ProfileLimits:
    jig = config.jig
    return ProfileLimits(
        face_width_mm=jig.face_width_mm,
        face_height_mm=jig.face_height_mm,
        engrave_window_mm=jig.engrave_window_mm,
    )


def test_artwork_in_the_profile_passes_the_check_in_a_child(config: StationConfig) -> None:
    check_artwork(SMALL, window_of(config))


@pytest.mark.parametrize(
    "artwork",
    [
        svg("M0.5 25 L10 25 L10 30 L0.5 30 Z"),
        b"<svg>not the engraving profile</svg>",
        b"\x00\xff" * 100,
    ],
    ids=["outside the window", "not the profile", "not text"],
)
def test_artwork_the_profile_refuses_is_refused_with_the_same_reason(
    config: StationConfig, artwork: bytes
) -> None:
    """The child's reason is exactly the one parse_profile_svg gives in this process."""
    limits = window_of(config)
    with pytest.raises(ArtworkError) as here:
        parse_profile_svg(artwork, limits)

    with pytest.raises(ArtworkError) as child:
        check_artwork(artwork, limits)

    assert str(child.value) == str(here.value)[: worker_module.MAX_MESSAGE_CHARS]


def test_a_check_that_runs_past_its_time_limit_is_a_refusal(config: StationConfig) -> None:
    with pytest.raises(ArtworkError, match="took too long"):
        check_artwork(SMALL, window_of(config), timeout_s=0.01)


def test_a_check_child_given_damaged_inputs_crashes_and_is_an_artwork_error(
    tmp_path: Path,
) -> None:
    (tmp_path / "check.json").write_text('{"format": "something else"}', encoding="ascii")
    (tmp_path / "artwork.svg").write_bytes(SMALL)

    result = subprocess.run(
        [sys.executable, "-P", "-m", "laserstation.jobs.worker", "--check-artwork", str(tmp_path)],
        env=worker_module._child_environment(),
        capture_output=True,
        timeout=60,
        check=False,
    )

    assert result.returncode not in (0, worker_module.REFUSED_EXIT)


def test_a_check_leaves_nothing_behind_in_the_temporary_folder(
    config: StationConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    check_artwork(SMALL, window_of(config))
    with pytest.raises(ArtworkError):
        check_artwork(SMALL, window_of(config), timeout_s=0.01)

    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------------------------ tampered output


def first_mark_record(data: bytes) -> int:
    """The byte offset of the first listMarkTo in a run of list packets."""
    for offset in range(0, len(data), COMMAND_BYTES):
        if int.from_bytes(data[offset : offset + 2], "little") == op.listMarkTo:
            return offset
    raise AssertionError("no mark in the job")


def forge_digest(folder: Path, stem: str) -> None:
    """Make the manifest agree with its bytes again, as a hostile child would."""
    manifest = json.loads((folder / f"{stem}.json").read_text(encoding="ascii"))
    data = (folder / f"{stem}.bin").read_bytes()
    text = manifest["kind"] + manifest["dialect"]
    manifest["digest"] = hashlib.sha256(text.encode("ascii") + data).hexdigest()
    (folder / f"{stem}.json").write_text(json.dumps(manifest), encoding="ascii")


def test_a_mark_moved_on_disk_by_a_hostile_child_is_caught_by_the_verifier(
    config: StationConfig, tmp_path: Path
) -> None:
    job = order(SMALL)
    prepared_in_folder(config, tmp_path, job, SMALL)
    data = bytearray((tmp_path / "mark.bin").read_bytes())
    offset = first_mark_record(bytes(data))
    word = int.from_bytes(data[offset + 2 : offset + 4], "little")
    data[offset + 2 : offset + 4] = (word + 40).to_bytes(2, "little")
    (tmp_path / "mark.bin").write_bytes(bytes(data))
    forge_digest(tmp_path, "mark")

    prepared = read_results(tmp_path, job, config.controller)

    check_plan(prepared.plan, config.plan_limits, config.field)
    with pytest.raises(PlanError):
        verify_mark(
            prepared.mark, prepared.plan, config.field, config.controller, config.mark_limits
        )


def test_a_preview_given_a_mark_on_disk_is_caught_by_the_verifier(
    config: StationConfig, tmp_path: Path
) -> None:
    job = order(SMALL)
    prepared_in_folder(config, tmp_path, job, SMALL)
    data = bytearray((tmp_path / "preview.bin").read_bytes())
    for offset in range(0, len(data), COMMAND_BYTES):
        if int.from_bytes(data[offset : offset + 2], "little") == op.listJumpTo:
            data[offset : offset + 2] = op.listMarkTo.to_bytes(2, "little")
            break
    (tmp_path / "preview.bin").write_bytes(bytes(data))
    forge_digest(tmp_path, "preview")

    prepared = read_results(tmp_path, job, config.controller)

    with pytest.raises(PlanError):
        verify_preview(prepared.preview, config.field, config.controller)


def test_a_whole_plan_forged_on_disk_is_caught_by_the_verifier(
    config: StationConfig, tmp_path: Path
) -> None:
    """A plan made over again by a hostile child, self-consistent and inside the limits, but
    hotter than the bytes it sits beside."""
    job = order(SMALL)
    prepared_in_folder(config, tmp_path, job, SMALL)
    honest = read_results(tmp_path, job, config.controller)
    gold = config.materials["gold"]
    hotter = replace(gold.passes[0], params=LaserParams(60.0, 600.0, 45.0))
    limits = ProfileLimits(
        face_width_mm=config.jig.face_width_mm,
        face_height_mm=config.jig.face_height_mm,
        engrave_window_mm=config.jig.engrave_window_mm,
    )
    forged = make_plan(
        job,
        parse_profile_svg(SMALL, limits),
        replace(gold, passes=(hotter,)),
        config.jig,
        config.field,
        config.plan_limits,
    )
    (tmp_path / "plan.json").write_bytes(plan_to_json(forged))

    prepared = read_results(tmp_path, job, config.controller)

    assert prepared.plan != honest.plan
    with pytest.raises(PlanError):
        verify_mark(
            prepared.mark, prepared.plan, config.field, config.controller, config.mark_limits
        )


@pytest.mark.parametrize(
    "damage",
    [
        "mark bytes changed",
        "mark bytes cut short",
        "mark bytes grown",
        "mark manifest extra key",
        "mark manifest wrong kind",
        "mark manifest wrong dialect",
        "mark manifest no chunks",
        "mark manifest not json",
        "preview manifest missing",
        "plan digest changed",
        "plan for another job",
        "plan missing",
    ],
)
def test_output_damaged_on_disk_is_refused_by_the_parent(
    config: StationConfig, tmp_path: Path, damage: str
) -> None:
    job = order(SMALL)
    prepared_in_folder(config, tmp_path, job, SMALL)
    mark_bin, mark_json = tmp_path / "mark.bin", tmp_path / "mark.json"
    manifest = json.loads(mark_json.read_text(encoding="ascii"))
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="ascii"))
    if damage == "mark bytes changed":
        data = bytearray(mark_bin.read_bytes())
        data[first_mark_record(bytes(data)) + 2] ^= 1
        mark_bin.write_bytes(bytes(data))
    elif damage == "mark bytes cut short":
        mark_bin.write_bytes(mark_bin.read_bytes()[:-1])
    elif damage == "mark bytes grown":
        mark_bin.write_bytes(mark_bin.read_bytes() + bytes(LIST_BYTES))
    elif damage == "mark manifest extra key":
        manifest["fire"] = True
        mark_json.write_text(json.dumps(manifest), encoding="ascii")
    elif damage == "mark manifest wrong kind":
        manifest["kind"] = "preview"
        mark_json.write_text(json.dumps(manifest), encoding="ascii")
    elif damage == "mark manifest wrong dialect":
        manifest["dialect"] = "galvoplotter"
        mark_json.write_text(json.dumps(manifest), encoding="ascii")
    elif damage == "mark manifest no chunks":
        manifest["chunks"] = []
        mark_json.write_text(json.dumps(manifest), encoding="ascii")
    elif damage == "mark manifest not json":
        mark_json.write_bytes(b"\x80\x81 not json")
    elif damage == "preview manifest missing":
        (tmp_path / "preview.json").unlink()
    elif damage == "plan digest changed":
        plan["digest"] = "0" * 64
        (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="ascii")
    elif damage == "plan for another job":
        plan["job_id"] = "j_other"
        (tmp_path / "plan.json").write_text(
            json.dumps(plan, separators=(",", ":")), encoding="ascii"
        )
    elif damage == "plan missing":
        (tmp_path / "plan.json").unlink()

    with pytest.raises(ArtworkError, match="could not be read"):
        read_results(tmp_path, job, config.controller)


# ------------------------------------------------------------------- the child's rules


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="address-space limits: Linux")
def test_the_child_limits_its_own_address_space_on_linux() -> None:
    script = (
        "import resource\n"
        "from laserstation.jobs.worker import limit_address_space\n"
        "limit_address_space()\n"
        "print(resource.getrlimit(resource.RLIMIT_AS)[0])\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(laserstation.__file__).resolve().parents[1])

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert int(result.stdout) == MEMORY_LIMIT_BYTES == 600 * 1024 * 1024


def test_the_worker_reads_nothing_with_pickle_or_marshal() -> None:
    tree = ast.parse(Path(worker_module.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")

    assert not imported & {"pickle", "marshal", "shelve", "dill", "cloudpickle"}


def test_a_streamed_preview_comes_through_the_child_with_its_four_chunks(
    config: StationConfig,
) -> None:
    """Added 2026-11-20 (lmc.md, "The streamed preview"). With ``preview_mode = "stream"``
    the child compiles the two packets of a stream after the two lists, and they reach the
    parent through the manifest like any chunk; the trusted checks pass. In the two-list
    mode the same job has the two lists alone."""
    job = order(SMALL)
    streaming = replace(
        config,
        controller=replace(config.controller, preview_mode="stream", preview_speed_mm_s=1000.0),
    )

    prepared = prepare(streaming, job, SMALL)

    assert len(prepared.preview.chunks) == 4
    assert all(len(chunk.packets) == 1 for chunk in prepared.preview.chunks)
    assert_trusted_checks_pass(streaming, prepared)
    two = prepare(
        replace(config, controller=replace(config.controller, preview_speed_mm_s=1000.0)),
        job,
        SMALL,
    )
    assert len(two.preview.chunks) == 2
    assert [c.packets for c in prepared.preview.chunks[:2]] == [
        c.packets for c in two.preview.chunks
    ]


def test_geometry_profile_and_testgrid_imports_stay_free_of_numpy_and_shapely() -> None:
    """stationd and worker --check-artwork only need stdlib profile/planner/testgrid code;
    importing them must not pull in numpy or shapely."""
    script = (
        "import sys\n"
        "import laserstation.geometry\n"
        "from laserstation.geometry.profile import parse_profile_svg\n"
        "from laserstation.jobs import planner, testgrid, worker\n"
        "loaded = set(sys.modules) & {'numpy', 'shapely'}\n"
        "assert not loaded, loaded\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(laserstation.__file__).resolve().parents[1])
    done = subprocess.run(
        [sys.executable, "-P", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
