"""End-to-end tests for per-job custom passes, editable presets, and web test grids."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import laserstation
from laserstation.config import load_station_config
from laserstation.jobs.store import JobStore
from laserstation.jobs.worker import prepare_job
from laserstation.model import Job, JobState
from laserstation.spool import Spool
from laserstation.station import check_prepared, job_profile
from laserstation.web.auth import LoginThrottle, Sessions
from laserstation.web.runner import ChildRunner
from laserstation.web.server import WebApp
from laserstation.web.settings import WebConfig
from laserstation.web.stationfile import read_station_settings
from laserstation.web.store import WebStore
from laserstation.web.tracker import StationView

svgelements = pytest.importorskip("svgelements", reason="the converter needs svgelements")

PACKAGE = Path(laserstation.__file__).resolve().parent
EXAMPLE = PACKAGE.parents[1] / "config" / "station.example.toml"

DESIGN_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="90mm" height="90mm" viewBox="0 0 90 90">'
    '<rect x="35" y="35" width="20" height="10" fill="#000000"/>'
    "</svg>"
)


def make_app(tmp_path: Path) -> tuple[WebApp, Spool, WebStore]:
    spool_dir = tmp_path / "spool"
    spool = Spool(spool_dir)
    spool.ensure_layout()
    store = WebStore(tmp_path / "web.db")
    runner = ChildRunner(work_dir=tmp_path, timeout_s=120.0)
    settings = read_station_settings(EXAMPLE)
    config = WebConfig(
        listen="127.0.0.1",
        port=0,
        require_password=False,
        spool_dir=spool_dir,
        state_dir=tmp_path,
    )
    app = WebApp(
        config,
        store=store,
        runner=runner,
        spool=spool,
        settings=lambda: settings,
        sessions=Sessions(),
        throttle=LoginThrottle(),
        view=lambda: StationView(
            running=True, age_s=0.5, source="run", mode="laser_off", message="Ready."
        ),
    )
    return app, spool, store


def test_custom_multipass_job_flows_from_web_through_spool_to_verified_plan(
    tmp_path: Path,
) -> None:
    app, spool, store = make_app(tmp_path)
    passes = [
        {
            "name": "deep-fill",
            "kind": "hatch",
            "power_pct": 90.0,
            "speed_mm_s": 500.0,
            "frequency_khz": 30.0,
            "line_spacing_mm": 0.02,
            "angle_deg": 45.0,
            "bidirectional": True,
        },
        {
            "name": "outline",
            "kind": "contour",
            "power_pct": 60.0,
            "speed_mm_s": 1000.0,
            "frequency_khz": 45.0,
        },
    ]
    checked = app.check_design(
        {
            "svg": DESIGN_SVG,
            "name": "badge.svg",
            "colours": ["#000000"],
            "material": "steel",
            "passes": passes,
        }
    )
    assert checked["refusal"] is None
    assert checked["pass_count"] == 2
    assert checked["total_dose_j_mm2"] > 1.5
    assert any("High energy" in w for w in checked["warnings"])

    queued = app.queue(
        {
            "sha256": checked["sha256"],
            "material": "steel",
            "label": "STEEL-2PASS",
            "passes": passes,
        }
    )
    taken = spool.take_jobs()
    assert len(taken) == 1
    spool_job, err, _path = taken[0]
    assert err == ""
    assert spool_job is not None
    assert spool_job.passes is not None
    assert len(spool_job.passes) == 2

    # Prepare and verify on the station side with full byte verifier!
    config = load_station_config(EXAMPLE)
    jstore = JobStore(tmp_path / "station.db")
    try:
        passes_json = json.dumps(list(spool_job.passes))
        job = Job(
            id=spool_job.job_id,
            attempt=spool_job.attempt,
            source="backend",
            kind=spool_job.kind,
            label=spool_job.label,
            order_ref=spool_job.order_ref,
            material=spool_job.material,
            artwork_sha256=spool_job.artwork_sha256,
            state=JobState.QUEUED,
            created_at="",
        )
        assert jstore.add_job(job, spool_job.artwork_svg, passes_json=passes_json)
        stored_passes = jstore.get_passes_json(job.id, job.attempt)
        profile = job_profile(job, config, passes_json=stored_passes)
        prepared = prepare_job(
            job,
            spool_job.artwork_svg,
            profile,
            config.jig,
            config.field,
            config.controller,
            config.plan_limits,
        )
        check_prepared(prepared, job, config, passes_json=stored_passes)
        assert [p.name for p in prepared.plan.passes] == ["deep-fill", "outline"]
    finally:
        jstore.close()

    # Engrave again replays the exact custom passes
    store.set_stage(queued["job_id"], 1, "done")
    again = app.again(queued["job_id"])
    assert again["attempt"] == 2
    taken2 = [j for j, _, _ in spool.take_jobs() if j is not None and j.attempt == 2]
    assert len(taken2) == 1
    assert taken2[0].passes == spool_job.passes
    store.close()


def test_custom_presets_crud_and_queueing_without_station_toml_entry(tmp_path: Path) -> None:
    app, spool, store = make_app(tmp_path)
    created = app.save_preset(
        {
            "display_name": "Brushed Titanium",
            "surface": "titanium",
            "note": "Crisp dark oxide mark",
            "passes": [
                {
                    "name": "fill",
                    "kind": "hatch",
                    "power_pct": 70.0,
                    "speed_mm_s": 800.0,
                    "frequency_khz": 35.0,
                    "line_spacing_mm": 0.03,
                    "angle_deg": 45.0,
                    "bidirectional": True,
                }
            ],
        }
    )
    preset = created["preset"]
    assert preset["name"] == "brushed-titanium"
    assert preset["builtin"] is False

    # Shows up in status materials right alongside built-in materials
    status = app.status()
    names = [m["name"] for m in status["materials"]]
    assert "brushed-titanium" in names

    # Check & queue using the custom preset name directly (without needing explicit passes)
    checked = app.check_design(
        {
            "svg": DESIGN_SVG,
            "name": "ti.svg",
            "colours": ["#000000"],
            "material": "brushed-titanium",
        }
    )
    assert checked["refusal"] is None
    assert checked["estimate_s"] > 0

    app.queue({"sha256": checked["sha256"], "material": "brushed-titanium", "label": "TI"})
    assert app.status()["jobs"][0]["material_surface"] == "titanium"
    ((spool_job, _, _),) = spool.take_jobs()
    assert spool_job is not None
    assert spool_job.material == "brushed-titanium"
    assert spool_job.passes is not None
    assert spool_job.passes[0]["power_pct"] == 70.0

    # Non-metal visual swatch tones are accepted alongside metal tones and propagate to job cards
    for tone in ("brown", "tan", "slate", "white"):
        saved = app.save_preset(
            {
                "display_name": f"Sample {tone}",
                "surface": tone,
                "note": "Visual swatch check",
                "passes": [
                    {
                        "name": "fill",
                        "kind": "hatch",
                        "power_pct": 25.0,
                        "speed_mm_s": 1400.0,
                        "frequency_khz": 40.0,
                        "line_spacing_mm": 0.06,
                        "angle_deg": 45.0,
                        "bidirectional": True,
                    }
                ],
            }
        )
        assert saved["preset"]["surface"] == tone
    brown_check = app.check_design(
        {
            "svg": DESIGN_SVG,
            "name": "cover.svg",
            "colours": ["#000000"],
            "material": "sample-brown",
        }
    )
    assert brown_check["refusal"] is None
    app.queue(
        {
            "sha256": brown_check["sha256"],
            "material": "sample-brown",
            "label": "Cover",
            "replace_waiting": True,
        }
    )
    brown_jobs = [j for j in app.status()["jobs"] if j["material"] == "sample-brown"]
    assert brown_jobs
    assert brown_jobs[0]["material_surface"] == "brown"

    # Update & delete
    updated = app.update_preset(
        preset["id"],
        {
            "display_name": "Brushed Titanium v2",
            "surface": "titanium",
            "note": "Updated",
            "calibrated": True,
            "passes": [
                {
                    "name": "fill",
                    "kind": "hatch",
                    "power_pct": 75.0,
                    "speed_mm_s": 750.0,
                    "frequency_khz": 35.0,
                    "line_spacing_mm": 0.03,
                    "angle_deg": 0.0,
                    "bidirectional": True,
                }
            ],
        },
    )
    assert updated["preset"]["display_name"] == "Brushed Titanium v2"
    assert updated["preset"]["calibrated"] is True
    assert app.delete_preset(preset["id"]) == {"ok": True}
    store.close()


def test_builtin_preset_override_queueing_and_reset_to_default(tmp_path: Path) -> None:
    app, spool, store = make_app(tmp_path)
    before = {m["name"]: m for m in app.status()["materials"]}
    assert before["gold"]["builtin"] is True
    assert before["gold"]["edited"] is False
    assert before["gold"]["passes"][0]["line_spacing_mm"] == 0.03
    assert before["steel"]["calibrated"] is False

    # Edit built-in gold preset to 0.04 mm (faster) and mark steel as verified
    edited_gold = app.save_builtin_override(
        "gold",
        {
            "display_name": "Gold anodized",
            "surface": "gold",
            "note": "Faster 0.04 mm fill",
            "calibrated": True,
            "passes": [
                {
                    "name": "fill",
                    "kind": "hatch",
                    "power_pct": 80.0,
                    "speed_mm_s": 1200.0,
                    "frequency_khz": 60.0,
                    "line_spacing_mm": 0.04,
                    "angle_deg": 45.0,
                    "bidirectional": True,
                }
            ],
        },
    )["preset"]
    assert edited_gold["builtin"] is True
    assert edited_gold["edited"] is True
    assert edited_gold["passes"][0]["line_spacing_mm"] == 0.04

    edited_steel = app.save_builtin_override(
        "steel",
        {
            "calibrated": True,
            "passes": before["steel"]["passes"],
        },
    )["preset"]
    assert edited_steel["edited"] is True
    assert edited_steel["calibrated"] is True

    # Status shows the override without duplicating the material entry
    after = app.status()["materials"]
    assert [m["name"] for m in after] == ["gold", "black", "steel", "brass"]
    assert after[0]["edited"] is True
    assert after[0]["passes"][0]["line_spacing_mm"] == 0.04
    assert after[2]["calibrated"] is True

    # Queueing on gold without explicit passes uses the overridden 0.04 mm spacing
    checked = app.check_design(
        {"svg": DESIGN_SVG, "name": "fast.svg", "colours": ["#000000"], "material": "gold"}
    )
    assert checked["refusal"] is None
    app.queue({"sha256": checked["sha256"], "material": "gold", "label": "FASTGOLD"})
    ((spool_job, _, _),) = spool.take_jobs()
    assert spool_job is not None
    assert spool_job.passes is not None
    assert spool_job.passes[0]["line_spacing_mm"] == 0.04

    # Reset restores the shipped station.toml default cleanly
    reset_gold = app.reset_builtin_override("gold")["preset"]
    assert reset_gold["builtin"] is True
    assert reset_gold["edited"] is False
    assert reset_gold["passes"][0]["line_spacing_mm"] == 0.03
    store.close()


def test_web_testgrid_auto_centers_cross_hatches_and_verifies_on_station(tmp_path: Path) -> None:
    app, spool, store = make_app(tmp_path)
    checked = app.check_testgrid(
        {
            "grid_id": "STEEL-T1",
            "material": "steel",
            "row_axis": "speed_mm_s",
            "row_values": [600, 1000],
            "col_axis": "power_pct",
            "col_values": [50, 80],
            "base": {
                "power_pct": 70,
                "speed_mm_s": 800,
                "frequency_khz": 35,
                "line_spacing_mm": 0.03,
                "angle_deg": 45,
                "bidirectional": True,
            },
            "cross_hatch": True,
            "cell_mm": 5.0,
            "gap_mm": 1.0,
            "auto_center": True,
        }
    )
    assert checked["refusal"] is None
    assert checked["cell_count"] == 4
    assert checked["estimate_s"] > 0
    assert len(checked["cells"]) == 4
    assert checked["label_strokes"]
    # Auto-centered near middle of 90x90 window [1, 1, 89, 89]
    bx0, by0, bx1, by1 = checked["bounds_mm"]
    assert abs((bx0 + bx1) / 2 - 45.0) < 0.5
    assert abs((by0 + by1) / 2 - 45.0) < 0.5

    queued = app.queue_testgrid(
        {"sha256": checked["sha256"], "material": "steel", "label": "STEEL-T1"}
    )
    ((spool_job, err, _),) = spool.take_jobs()
    assert err == ""
    assert spool_job is not None
    assert spool_job.kind == "test"
    assert spool_job.test_spec == checked["test_spec"]
    assert hashlib.sha256(spool_job.artwork_svg).hexdigest() == spool_job.artwork_sha256

    # Prepare & verify on the station side with full byte verification!
    config = load_station_config(EXAMPLE)
    job = Job(
        id=spool_job.job_id,
        attempt=spool_job.attempt,
        source="backend",
        kind="test",
        label=spool_job.label,
        order_ref="web",
        material=spool_job.material,
        artwork_sha256=spool_job.artwork_sha256,
        state=JobState.QUEUED,
        created_at="",
    )
    profile = job_profile(job, config, test_spec=spool_job.test_spec)
    prepared = prepare_job(
        job,
        spool_job.artwork_svg,
        profile,
        config.jig,
        config.field,
        config.controller,
        config.plan_limits,
        test_spec=spool_job.test_spec,
    )
    check_prepared(prepared, job, config, test_spec=spool_job.test_spec)
    # 4 cells x 2 crossed passes + 1 label pass = 9 passes
    assert len(prepared.plan.passes) == 9

    # Engrave again replays the exact test grid
    store.set_stage(queued["job_id"], 1, "done")
    again = app.again(queued["job_id"])
    assert again["attempt"] == 2
    store.close()


def test_replace_waiting_cancels_older_unfired_previews_across_sessions(tmp_path: Path) -> None:
    """Queueing with replace_waiting=True cancels any stale un-engraved waiting/previewing
    jobs (such as one persisted across a laser power cycle or page reload) and clears the
    requeue guard so the new design immediately takes over the red-light preview."""
    app, spool, store = make_app(tmp_path)
    checked = app.check_design(
        {"svg": DESIGN_SVG, "name": "first.svg", "colours": ["#000000"], "material": "gold"}
    )
    assert checked["refusal"] is None

    first = app.queue({"sha256": checked["sha256"], "material": "gold", "label": "FIRST"})
    store.set_stage(first["job_id"], 1, "previewing")
    _ = spool.take_jobs()

    # Re-sending immediately with replace_waiting=True cancels FIRST and queues SECOND cleanly
    second = app.queue(
        {
            "sha256": checked["sha256"],
            "material": "gold",
            "label": "SECOND",
            "replace_waiting": True,
        }
    )
    assert second["replaced"] == 1
    assert second["job_id"] != first["job_id"]

    first_row = store.get_job(first["job_id"], 1)
    assert first_row is not None
    assert first_row.cancel_asked is True

    cancels = [(jid, att) for jid, att, _ in spool.take_cancels()]
    assert (first["job_id"], 1) in cancels

    jobs = [j for j, _, _ in spool.take_jobs() if j is not None]
    assert any(j.job_id == second["job_id"] and j.label == "SECOND" for j in jobs)
    store.close()
