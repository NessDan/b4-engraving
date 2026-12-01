"""The dark-mark trial has one way in: ``laserctl testgrid --dark-trial``.

Added 2026-11-28 (``docs/superpowers/specs/contracts/jobs.md``, "The dark-mark trial").
These tests try the other ways a job reaches the station and the other places a limit can
be set: the configuration file, the fetcher, the web page and the worker child's inputs.
The spool, the journal and the station's own check are tried in
``test_station_supervisor.py``; ``laserctl enqueue`` in ``test_station_cli.py``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import tomllib
from pathlib import Path

import pytest

import laserstation
from laserstation.config import station_config_from_dict
from laserstation.errors import ArtworkError, ConfigError, PlanError
from laserstation.jobs import worker
from laserstation.jobs.planner import PlanLimits, plan_from_json
from laserstation.jobs.testgrid import GridAxis, GridSpec, grid_artwork, grid_spec_to_json
from laserstation.model import Job, JobState, PassSpec
from laserstation.spool import SpoolJob

PACKAGE = Path(laserstation.__file__).resolve().parent
EXAMPLE = PACKAGE.parents[1] / "config" / "station.example.toml"


def example() -> dict:
    return tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))


def refused(document: dict) -> str:
    with pytest.raises(ConfigError) as info:
        station_config_from_dict(document, source="test.toml")
    return str(info.value)


# ------------------------------------------------------------------ the configuration


@pytest.mark.parametrize("value", [100.1, 150.0, 500.0])
def test_the_configuration_cannot_raise_the_dose_cap(value: float) -> None:
    document = example()
    document["plan_limits"]["max_dose_j_mm2"] = value

    assert "max_dose_j_mm2" in refused(document)


def test_the_configuration_cannot_raise_the_line_energy_cap() -> None:
    document = example()
    document["plan_limits"]["max_line_energy_j_mm"] = 5.1

    assert "max_line_energy_j_mm" in refused(document)


@pytest.mark.parametrize(
    ("where", "key"),
    [
        (("plan_limits",), "dark_trial"),
        (("plan_limits",), "dark_trial_max_dose_j_mm2"),
        (("mark_limits",), "dark_trial"),
        (("materials", "gold"), "dark_trial"),
        ((), "dark_trial"),
    ],
)
def test_the_configuration_has_no_key_for_the_trial(where: tuple[str, ...], key: str) -> None:
    document = example()
    table = document
    for name in where:
        table = table[name]
    table[key] = True

    assert key in refused(document)


def test_a_material_pass_cannot_exceed_the_configured_dose_limit() -> None:
    document = example()
    first = document["materials"]["gold"]["passes"][0]
    first.update(power_pct=100.0, speed_mm_s=50.0, line_spacing_mm=0.01)

    assert "gold" in refused(document)


# --------------------------------------------------------- the spool and the web page


def test_a_spool_job_has_no_field_for_dark_trial() -> None:
    names = [field.name for field in dataclasses.fields(SpoolJob)]

    assert "dark_trial" not in names
    assert "passes" in names
    assert "test_spec" in names


def test_the_spool_and_the_web_page_never_name_the_trial() -> None:
    """None of the code that brings a job in from outside knows the dark-mark trial flag:
    there is nothing in it that could pass one on."""
    sources = [PACKAGE / "spool.py"]
    sources += [
        path
        for path in sorted((PACKAGE / "web").rglob("*"))
        if path.suffix in (".py", ".js", ".html")
    ]
    assert len(sources) > 10
    word = re.compile(r"dark_trial|dark-trial|darkTrial", re.I)

    named = [str(path) for path in sources if word.search(path.read_text(encoding="utf-8"))]

    assert named == []


def test_the_web_page_hands_jobs_over_only_as_spool_files() -> None:
    """The page's server process never opens the station's journal and never imports testgrid."""
    imports = re.compile(r"^\s*(?:from|import)\s+(laserstation[\w.]*)", re.M)
    found: set[str] = set()
    for path in sorted((PACKAGE / "web").rglob("*.py")):
        if path.name == "child.py":
            continue
        found.update(imports.findall(path.read_text(encoding="utf-8")))

    assert found
    assert not {name for name in found if name.startswith("laserstation.jobs.store")}
    assert not {name for name in found if name.startswith("laserstation.jobs.testgrid")}
    assert not {name for name in found if name.startswith("laserstation.station")}


# ------------------------------------------------------------------- the worker child


def dark_spec(config) -> GridSpec:
    gold = config.materials["gold"].passes[0]
    return GridSpec(
        grid_id="D",
        rows=GridAxis("speed_mm_s", (150.0,)),
        columns=GridAxis("frequency_khz", (30.0,)),
        base=dataclasses.replace(
            gold, params=dataclasses.replace(gold.params, power_pct=100.0), line_spacing_mm=0.02
        ),
        label=PassSpec(name="label", kind="contour", params=gold.params),
        cell_mm=2.5,
        gap_mm=0.5,
        dark_trial=True,
    )


def local_job(artwork: bytes, **changes: object) -> Job:
    job = Job(
        id="local-d",
        attempt=1,
        source="local",
        kind="test",
        label="D",
        order_ref="",
        material="gold",
        artwork_sha256=hashlib.sha256(artwork).hexdigest(),
        state=JobState.QUEUED,
        created_at="",
    )
    return dataclasses.replace(job, **changes)


def prepare(config, job: Job, artwork: bytes, spec: GridSpec | None):
    return worker.prepare_job(
        job,
        artwork,
        config.materials["gold"],
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
        test_spec=None if spec is None else grid_spec_to_json(spec),
    )


def test_the_child_refuses_a_trial_spec_on_a_job_not_made_as_one() -> None:
    config = station_config_from_dict(example(), source="test.toml")
    spec = dark_spec(config)
    plain_artwork = grid_artwork(dataclasses.replace(spec, dark_trial=False), config.jig)

    with pytest.raises(PlanError, match="was not made as one"):
        prepare(config, local_job(plain_artwork), plain_artwork, spec)


def test_the_child_refuses_a_trial_spec_on_a_backend_job() -> None:
    config = station_config_from_dict(example(), source="test.toml")
    spec = dark_spec(config)
    artwork = grid_artwork(spec, config.jig)

    with pytest.raises(PlanError, match="Only a local test job"):
        prepare(config, local_job(artwork, source="backend", kind="order"), artwork, spec)


def test_the_childs_inputs_cannot_carry_a_limit_the_station_does_not_have(
    tmp_path: Path,
) -> None:
    """The child builds its limits from the keys of ``inputs.json``. A key for the trial
    there is not a limit, so the child stops instead of reading it."""
    config = station_config_from_dict(example(), source="test.toml")
    spec = dark_spec(config)
    artwork = grid_artwork(spec, config.jig)
    worker.write_inputs(
        tmp_path,
        local_job(artwork),
        artwork,
        config.materials["gold"],
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
        test_spec=grid_spec_to_json(spec),
    )
    inputs = tmp_path / worker.INPUTS_NAME
    document = json.loads(inputs.read_text(encoding="ascii"))
    assert set(document["limits"]) == {field.name for field in dataclasses.fields(PlanLimits)}
    document["limits"]["dark_trial"] = True
    inputs.write_text(json.dumps(document), encoding="ascii")

    with pytest.raises(ArtworkError):
        worker.run_worker(tmp_path, timeout_s=120.0)
    assert not (tmp_path / worker.PLAN_NAME).exists()


def test_the_plan_file_of_a_trial_carries_the_flag_back_to_the_parent(tmp_path: Path) -> None:
    config = station_config_from_dict(example(), source="test.toml")
    spec = dark_spec(config)
    artwork = grid_artwork(spec, config.jig)
    job = local_job(artwork)
    worker.write_inputs(
        tmp_path,
        job,
        artwork,
        config.materials["gold"],
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
        test_spec=grid_spec_to_json(spec),
    )

    worker.run_worker(tmp_path, timeout_s=120.0)

    data = (tmp_path / worker.PLAN_NAME).read_bytes()
    assert json.loads(data)["dark_trial"] is True
    assert plan_from_json(data).dark_trial is True
    assert worker.read_results(tmp_path, job, config.controller).plan.dark_trial is True
