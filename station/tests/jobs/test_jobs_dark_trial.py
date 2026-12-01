"""Tests for the dark-mark trial: a test grid of two crossed passes under a raised dose cap.

Added 2026-11-28 (``docs/superpowers/specs/contracts/jobs.md``, "The dark-mark trial").
Research report 06's grid D on gold: speeds 150 to 1000 mm/s, powers 70 to 100 %, 30 and
60 kHz, lines 0.02 mm apart, crossed at 45 and 135 degrees.

Hand sums, with the 20 W source:

- 70 % at 100 mm/s and 0.02 mm: 14 / (100 x 0.02) = 7.0 J/mm2 and 14 / 100 = 0.14 J/mm,
  both exactly on the trial's caps.
- 70.1 % there: 7.01 J/mm2, over.
- 100 % at 150 mm/s and 0.02 mm, grid D's hottest cell: 20 / 3 = 6.67 J/mm2, 0.133 J/mm.
- 75 % at 100 mm/s and 0.04 mm: 3.75 J/mm2, inside the dose cap, but 0.15 J/mm of line.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import math

import pytest

from laserstation.errors import PlanError
from laserstation.jobs import planner
from laserstation.jobs.planner import (
    DARK_TRIAL_MAX_DOSE_J_MM2,
    DARK_TRIAL_MAX_LINE_ENERGY_J_MM,
    DARK_TRIAL_PASSES_PER_PLACE,
    PlanLimits,
    check_plan,
    plan_digest,
    plan_from_json,
    plan_to_json,
)
from laserstation.jobs.testgrid import (
    GridAxis,
    GridSpec,
    check_grid_job,
    dark_trial_of,
    grid_artwork,
    grid_spec_from_json,
    grid_spec_to_json,
    make_test_grid,
)
from laserstation.model import (
    FieldCalibration,
    JigCalibration,
    Job,
    JobState,
    LaserParams,
    PassSpec,
    PlanPass,
)

JIG = JigCalibration()
FIELD = FieldCalibration()
LIMITS = PlanLimits()

BASE = PassSpec(
    name="cell",
    kind="hatch",
    params=LaserParams(power_pct=100.0, speed_mm_s=150.0, frequency_khz=30.0),
    line_spacing_mm=0.02,
    angle_deg=45.0,
)
LABEL = PassSpec(
    name="label",
    kind="contour",
    params=LaserParams(power_pct=50.0, speed_mm_s=1200.0, frequency_khz=45.0),
)

GRID_D = GridSpec(
    grid_id="D-P100",
    rows=GridAxis("speed_mm_s", (150.0, 300.0, 600.0, 1000.0)),
    columns=GridAxis("frequency_khz", (30.0, 60.0)),
    base=BASE,
    label=LABEL,
    cell_mm=2.5,
    gap_mm=0.5,
    dark_trial=True,
)
"""One of the three grids that carry grid D: 100 % power, every speed, both frequencies."""


def one_cell(power_pct: float, speed_mm_s: float, spacing_mm: float, **changes: object) -> GridSpec:
    """A dark-trial grid of a single cell with these settings."""
    base = dataclasses.replace(
        BASE,
        params=LaserParams(power_pct=power_pct, speed_mm_s=speed_mm_s, frequency_khz=30.0),
        line_spacing_mm=spacing_mm,
    )
    spec = GridSpec(
        grid_id="D",
        rows=GridAxis("power_pct", (power_pct,)),
        columns=GridAxis("frequency_khz", (30.0,)),
        base=base,
        label=LABEL,
        dark_trial=True,
    )
    return dataclasses.replace(spec, **changes)


def job_for(spec: GridSpec, **changes: object) -> Job:
    """The local test job ``laserctl testgrid`` makes for ``spec``, artwork record included."""
    job = Job(
        id="local-dark-1",
        attempt=1,
        source="local",
        kind="test",
        label=spec.grid_id,
        order_ref="",
        material="gold",
        artwork_sha256=hashlib.sha256(grid_artwork(spec, JIG)).hexdigest(),
        state=JobState.QUEUED,
        created_at="2026-11-28T00:00:00Z",
    )
    return dataclasses.replace(job, **changes)


def grid(spec: GridSpec, job: Job | None = None, limits: PlanLimits = LIMITS):
    return make_test_grid(job or job_for(spec), spec, JIG, FIELD, limits)


def direction_deg(plan_pass: PlanPass) -> float:
    """The angle of a hatch pass's lines in the FIELD, 0 to 180 degrees."""
    (x0, y0), (x1, y1) = plan_pass.paths[0].points
    return math.degrees(math.atan2(y1 - y0, x1 - x0)) % 180.0


def forged(plan, passes: tuple[PlanPass, ...]):
    """The plan with other passes, as an untrusted child could hand it back: its digest,
    bounds, lengths and time all redone so that only the limits can refuse it."""
    bounds, mark_length, jump_length, mark_seconds = planner._measure(passes)
    return dataclasses.replace(
        plan,
        passes=passes,
        bounds_mm=bounds,
        mark_length_mm=mark_length,
        jump_length_mm=jump_length,
        est_seconds=mark_seconds + jump_length / LIMITS.jump_speed_mm_s,
        digest=plan_digest(passes, plan.preview),
    )


# -------------------------------------------------------- without the flag, nothing changed


def test_without_the_flag_grid_ds_cells_are_refused_at_the_stations_own_cap():
    plain = dataclasses.replace(GRID_D, dark_trial=False)

    with pytest.raises(PlanError, match=r"max_dose_j_mm2 of 1\.0") as refusal:
        grid(plain)

    assert "Cell row 1, column 1" in str(refusal.value)


def test_without_the_flag_a_grid_has_one_pass_per_cell_and_says_nothing_of_the_trial():
    spec = dataclasses.replace(
        GRID_D,
        dark_trial=False,
        base=dataclasses.replace(BASE, line_spacing_mm=0.04),
        rows=GridAxis("speed_mm_s", (600.0, 1000.0)),
    )
    plan = grid(spec)

    assert [p.name for p in plan.passes if "cross" in p.name] == []
    assert len(plan.passes) == 2 * 2 + 1
    assert plan.dark_trial is False
    assert b"dark_trial" not in plan_to_json(plan)
    assert "dark_trial" not in grid_spec_to_json(spec)
    assert b"Dark-mark" not in grid_artwork(spec, JIG)


def test_the_limits_have_no_field_that_could_carry_the_override():
    """``PlanLimits`` is built from a file's keys in the worker child and in the web page's
    child. A field for the trial there would be a second way to ask for it."""
    names = {field.name for field in dataclasses.fields(PlanLimits)}

    assert names == {
        "max_seconds",
        "max_mark_length_mm",
        "max_paths",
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
    }
    assert PlanLimits().max_dose_j_mm2 == 1.0
    assert PlanLimits().max_line_energy_j_mm == 0.04


def test_the_trials_caps_are_the_constants_the_contract_names():
    assert DARK_TRIAL_MAX_DOSE_J_MM2 == 7.0
    assert DARK_TRIAL_MAX_LINE_ENERGY_J_MM == 0.14
    assert DARK_TRIAL_PASSES_PER_PLACE == 2


# ------------------------------------------------------------------- two crossed passes


def test_each_cell_is_two_crossed_passes_one_after_the_other():
    plan = grid(GRID_D)

    names = [plan_pass.name for plan_pass in plan.passes]
    assert len(names) == 2 * (4 * 2) + 1
    assert names[-1] == "label"
    cells = plan.passes[:-1]
    for first, second in zip(cells[0::2], cells[1::2], strict=True):
        assert second.name == first.name + " cross"
        assert second.params == first.params
        assert direction_deg(second) == pytest.approx((direction_deg(first) + 90.0) % 180.0)
        assert len(second.paths) == len(first.paths)
    assert {name for name in names if name.endswith(" cross")} == {
        f"cell r{row} c{column} cross" for row in range(1, 5) for column in range(1, 3)
    }
    assert plan.dark_trial is True


def test_the_crossed_passes_run_at_the_grids_angle_and_at_that_plus_ninety():
    plan = grid(one_cell(70.0, 600.0, 0.02))
    first, second, _label = plan.passes

    assert direction_deg(first) == pytest.approx(45.0)
    assert direction_deg(second) == pytest.approx(135.0)


def test_the_gentlest_cell_still_comes_first_and_frequencies_stay_together():
    plan = grid(GRID_D)

    cells = plan.passes[:-1]
    # 1000 mm/s is the lowest dose; at 60 kHz its pulses are the weaker, so it goes first.
    assert cells[0].name == "cell r4 c2"
    frequencies = [plan_pass.params.frequency_khz for plan_pass in cells]
    assert frequencies == sorted(frequencies, key=frequencies.index)
    changes = sum(1 for a, b in itertools.pairwise(frequencies) if a != b)
    assert changes == 1


def test_all_of_grid_d_fits_three_grids_under_the_trials_caps():
    for power in (70.0, 85.0, 100.0):
        spec = dataclasses.replace(
            GRID_D,
            grid_id=f"D-P{power:g}",
            base=dataclasses.replace(
                BASE, params=dataclasses.replace(BASE.params, power_pct=power)
            ),
        )
        plan = grid(spec)

        check_plan(plan, LIMITS, FIELD, dark_trial=True)
        assert plan.est_seconds < 30.0


# ------------------------------------------------------------------------ the raised cap


def test_seven_joules_per_pass_is_accepted_and_seven_point_oh_one_refused():
    plan = grid(one_cell(70.0, 100.0, 0.02))

    check_plan(plan, LIMITS, FIELD, dark_trial=True)
    with pytest.raises(PlanError, match=r"7\.01\d* J per square millimetre.*of 7\.0"):
        grid(one_cell(70.1, 100.0, 0.02))


def test_the_stations_check_measures_the_dose_itself_and_refuses_over_seven():
    """A child that lays a cell's lines closer than the spec says is caught from the lines."""
    honest = grid(one_cell(70.0, 100.0, 0.02))
    tighter = grid(one_cell(35.0, 100.0, 0.01))  # 7.0 as well, lines 0.01 mm apart
    passes = (
        *(
            PlanPass(theirs.name, ours.params, theirs.paths)
            for ours, theirs in zip(honest.passes[:2], tighter.passes[:2], strict=True)
        ),
        honest.passes[2],
    )

    with pytest.raises(PlanError, match=r"dark-mark trial's limit of 7\.0"):
        check_plan(forged(honest, passes), LIMITS, FIELD, dark_trial=True)


def test_a_hatch_line_hotter_than_the_trials_line_energy_is_refused():
    with pytest.raises(PlanError, match=r"max_line_energy_j_mm of 0\.14"):
        grid(one_cell(75.0, 100.0, 0.04))


def test_the_label_pass_keeps_the_stations_own_line_energy():
    slow_label = dataclasses.replace(
        LABEL, params=LaserParams(power_pct=100.0, speed_mm_s=150.0, frequency_khz=30.0)
    )

    with pytest.raises(PlanError, match=r"label.*max_line_energy_j_mm of 0\.04"):
        grid(one_cell(70.0, 600.0, 0.02, label=slow_label))


@pytest.mark.parametrize(
    ("changes", "limit"),
    [
        ({"rows": GridAxis("power_pct", (100.5,))}, "max_power_pct"),
        ({"rows": GridAxis("power_pct", (9.0,))}, "min_power_pct"),
        ({"columns": GridAxis("frequency_khz", (61.0,))}, "max_frequency_khz"),
        ({"columns": GridAxis("frequency_khz", (29.0,))}, "min_frequency_khz"),
        ({"origin_face_mm": (90.0, 12.0)}, "engrave window"),
    ],
)
def test_every_other_limit_still_holds_in_a_trial(changes: dict, limit: str):
    with pytest.raises(PlanError, match=limit):
        grid(one_cell(70.0, 600.0, 0.02, **changes))


def test_the_time_limit_still_holds_in_a_trial():
    with pytest.raises(PlanError, match="max_seconds"):
        grid(one_cell(70.0, 600.0, 0.02), limits=dataclasses.replace(LIMITS, max_seconds=0.5))


def test_a_stricter_local_dose_limit_does_not_lower_the_trials_cap_or_leak_into_it():
    strict = dataclasses.replace(LIMITS, max_dose_j_mm2=0.5, max_line_energy_j_mm=0.02)
    slow_label = dataclasses.replace(
        LABEL, params=LaserParams(power_pct=50.0, speed_mm_s=400.0, frequency_khz=45.0)
    )

    grid(one_cell(70.0, 100.0, 0.02), limits=strict)
    with pytest.raises(PlanError, match=r"label.*max_line_energy_j_mm of 0\.02"):
        grid(one_cell(70.0, 100.0, 0.02, label=slow_label), limits=strict)


# ---------------------------------------------------- the station's check of the plan


def test_a_plan_that_claims_the_trial_is_refused_unless_the_caller_says_so():
    plan = grid(one_cell(70.0, 100.0, 0.02))

    with pytest.raises(PlanError, match="says it is a dark-mark trial"):
        check_plan(plan, LIMITS, FIELD)
    with pytest.raises(PlanError, match="says it is a dark-mark trial"):
        check_plan(plan, LIMITS, FIELD, dark_trial=False)


def test_a_trial_plan_with_its_flag_taken_off_is_refused_either_way():
    plan = grid(one_cell(70.0, 100.0, 0.02))
    stripped = dataclasses.replace(plan, dark_trial=False)

    with pytest.raises(PlanError, match="does not say so"):
        check_plan(stripped, LIMITS, FIELD, dark_trial=True)
    with pytest.raises(PlanError, match=r"max_line_energy_j_mm of 0\.04"):
        check_plan(stripped, LIMITS, FIELD)


def test_an_ordinary_plan_with_the_flag_put_on_is_refused():
    spec = dataclasses.replace(one_cell(50.0, 1200.0, 0.04), dark_trial=False)
    plan = grid(spec)
    flagged = dataclasses.replace(plan, dark_trial=True)

    check_plan(plan, LIMITS, FIELD)
    with pytest.raises(PlanError, match="says it is a dark-mark trial"):
        check_plan(flagged, LIMITS, FIELD)


def test_a_flag_that_is_not_true_or_false_is_refused():
    plan = grid(one_cell(70.0, 100.0, 0.02))

    with pytest.raises(PlanError, match="true or false"):
        check_plan(dataclasses.replace(plan, dark_trial=1), LIMITS, FIELD, dark_trial=True)
    with pytest.raises(PlanError, match="true or false"):
        check_plan(plan, LIMITS, FIELD, dark_trial=1)  # type: ignore[arg-type]


def test_a_third_pass_on_the_same_cell_is_refused():
    plan = grid(one_cell(70.0, 100.0, 0.02))
    first, second, label = plan.passes
    third = PlanPass("cell r1 c1 again", first.params, first.paths)

    with pytest.raises(PlanError, match=r"limit of 2 passes of 7\.0"):
        check_plan(forged(plan, (first, second, third, label)), LIMITS, FIELD, dark_trial=True)


def test_a_pass_that_is_not_a_hatch_keeps_the_stations_line_energy_in_a_trial():
    """Strokes at a cell's settings (0.14 J/mm) are not a hatch, so 0.04 J/mm bounds them."""
    plan = grid(one_cell(70.0, 100.0, 0.02))
    first, second, label = plan.passes
    hot_strokes = PlanPass(label.name, first.params, label.paths)

    with pytest.raises(PlanError, match=r"max_line_energy_j_mm of 0\.04"):
        check_plan(forged(plan, (first, second, hot_strokes)), LIMITS, FIELD, dark_trial=True)


# ------------------------------------- the edges of the caps, as the station measures them
#
# ``make_test_grid`` refuses a spec over the caps before it makes a plan, so the tests above
# that go through it never reach the numbers in ``check_plan``. These hand ``check_plan``
# forged plans just over and just under each cap, the way an untrusted child could.
#
# Hand sums: lines 0.01986 mm apart at 70 % and 100 mm/s are 14 / 1.986 = 7.049 J/mm2.
# 10 % at 100 mm/s and 0.02 mm is 1.0 J/mm2, and at 200 mm/s 0.5. 70 % at 105 mm/s and
# 0.02 mm is 6.667 J/mm2, so twice that and 0.5 is 13.83.


def test_the_stations_check_refuses_one_hatch_pass_at_seven_point_oh_five():
    """One pass and no cross pass, so only the cap on a single pass can refuse it."""
    honest = grid(one_cell(70.0, 100.0, 0.02))
    first, _second, label = honest.passes
    tighter = grid(one_cell(69.0, 100.0, 0.01986))  # legal as asked for: 6.95 J/mm2
    hot = PlanPass(first.name, first.params, tighter.passes[0].paths)

    with pytest.raises(
        PlanError, match=r"put 7\.049\d* J per square.*above the dark-mark trial's limit of 7\.0\."
    ):
        check_plan(forged(honest, (hot, label)), LIMITS, FIELD, dark_trial=True)


def test_the_stations_check_accepts_one_hatch_pass_at_exactly_seven():
    honest = grid(one_cell(70.0, 100.0, 0.02))
    first, _second, label = honest.passes

    check_plan(forged(honest, (first, label)), LIMITS, FIELD, dark_trial=True)


def test_the_stations_check_refuses_a_hatch_line_at_point_one_five_joules_per_millimetre():
    """Lines 0.04 mm apart at 75 % and 100 mm/s: 3.75 J/mm2, well inside the dose cap, so
    only the trial's line energy can refuse it."""
    wide = grid(one_cell(70.0, 100.0, 0.04))  # 0.14 J/mm, on the cap
    first, second, label = wide.passes
    hot = LaserParams(power_pct=75.0, speed_mm_s=100.0, frequency_khz=30.0)
    passes = (
        PlanPass(first.name, hot, first.paths),
        PlanPass(second.name, hot, second.paths),
        label,
    )

    check_plan(wide, LIMITS, FIELD, dark_trial=True)
    with pytest.raises(
        PlanError, match=r"put 0\.15 J on each millimetre.*dark-mark trial's limit of 0\.14 J/mm"
    ):
        check_plan(forged(wide, passes), LIMITS, FIELD, dark_trial=True)


def test_seven_and_seven_and_one_on_the_same_place_is_refused():
    """15 J/mm2 where 14.0 is the most: each pass is inside its own cap, only the sum is over."""
    plan = grid(one_cell(70.0, 100.0, 0.02))
    first, second, label = plan.passes
    gentle = grid(one_cell(10.0, 100.0, 0.02)).passes[0]  # 1.0 J/mm2 on the same square
    third = PlanPass("cell r1 c1 again", gentle.params, gentle.paths)

    with pytest.raises(
        PlanError, match=r"together would put up to 15\.0\d* J per.*limit of 2 passes of 7\.0"
    ):
        check_plan(forged(plan, (first, second, third, label)), LIMITS, FIELD, dark_trial=True)


def test_three_passes_that_add_up_to_under_fourteen_are_accepted():
    """6.667 + 6.667 + 0.5 = 13.83 J/mm2: what is capped is the sum, not the count of passes."""
    plan = grid(one_cell(70.0, 105.0, 0.02))
    first, second, label = plan.passes
    gentle = grid(one_cell(10.0, 200.0, 0.02)).passes[0]  # 0.5 J/mm2 on the same square
    third = PlanPass("cell r1 c1 again", gentle.params, gentle.paths)

    check_plan(forged(plan, (first, second, third, label)), LIMITS, FIELD, dark_trial=True)


# ------------------------------------------------------------------- the stored records


def test_the_spec_says_dark_trial_only_when_it_is_one_and_reads_back():
    text = grid_spec_to_json(GRID_D)

    assert json.loads(text)["dark_trial"] is True
    assert grid_spec_from_json(text) == GRID_D
    assert grid_spec_to_json(grid_spec_from_json(text)) == text


@pytest.mark.parametrize("value", [False, 1, "true", None, 7.0, [True]])
def test_a_spec_whose_dark_trial_is_anything_but_true_is_refused(value: object):
    document = json.loads(grid_spec_to_json(GRID_D))
    document["dark_trial"] = value

    with pytest.raises(PlanError, match="dark_trial"):
        grid_spec_from_json(json.dumps(document))


@pytest.mark.parametrize("key", ["max_dose_j_mm2", "dose_cap", "dark_trial_max_dose_j_mm2"])
def test_a_spec_cannot_name_a_cap_of_its_own(key: str):
    document = json.loads(grid_spec_to_json(GRID_D))
    document[key] = 50.0

    with pytest.raises(PlanError, match="unknown key"):
        grid_spec_from_json(json.dumps(document))


def test_the_plan_file_says_dark_trial_only_when_it_is_one_and_reads_back():
    plan = grid(one_cell(70.0, 100.0, 0.02))
    data = plan_to_json(plan)

    assert json.loads(data)["dark_trial"] is True
    assert plan_from_json(data) == plan
    assert plan_from_json(data).dark_trial is True


@pytest.mark.parametrize("value", [False, 1, "true", None])
def test_a_plan_file_whose_dark_trial_is_anything_but_true_is_refused(value: object):
    document = json.loads(plan_to_json(grid(one_cell(70.0, 100.0, 0.02))))
    document["dark_trial"] = value

    with pytest.raises(PlanError, match="dark_trial"):
        plan_from_json(json.dumps(document, separators=(",", ":")).encode("ascii"))


def test_the_trials_artwork_names_its_spec_and_an_ordinary_grids_does_not_change():
    plain = dataclasses.replace(GRID_D, dark_trial=False)
    digest = hashlib.sha256(grid_spec_to_json(GRID_D).encode("ascii")).hexdigest()

    assert digest.encode("ascii") in grid_artwork(GRID_D, JIG)
    assert grid_artwork(plain, JIG) == (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="61mm" '
        b'viewBox="0 0 80 61" data-engraving-profile="1">'
        b"<desc>Test grid D-P100: the station draws it from the job's grid spec.</desc>"
        b"</svg>\n"
    )


# ------------------------------------------------------- only a job made as a trial


def test_a_spec_edited_to_claim_the_trial_on_an_ordinary_grid_job_is_refused():
    plain = dataclasses.replace(GRID_D, dark_trial=False)
    ordinary_job = job_for(plain)

    with pytest.raises(PlanError, match="was not made as one"):
        make_test_grid(ordinary_job, GRID_D, JIG, FIELD, LIMITS)
    with pytest.raises(PlanError, match="was not made as one"):
        check_grid_job(ordinary_job, GRID_D, JIG, LIMITS)
    with pytest.raises(PlanError, match="was not made as one"):
        dark_trial_of(ordinary_job, grid_spec_to_json(GRID_D), JIG, LIMITS)


def test_a_trial_spec_edited_after_the_job_was_made_is_refused():
    job = job_for(GRID_D)
    hotter = dataclasses.replace(GRID_D, rows=GridAxis("speed_mm_s", (145.0, 300.0)))

    check_grid_job(job, GRID_D, JIG, LIMITS)
    with pytest.raises(PlanError, match="was not made as one"):
        check_grid_job(job, hotter, JIG, LIMITS)
    with pytest.raises(PlanError, match="was not made as one"):
        make_test_grid(job, hotter, JIG, FIELD, LIMITS)


@pytest.mark.parametrize(
    "changes", [{"source": "backend"}, {"kind": "order"}, {"source": "backend", "kind": "order"}]
)
def test_only_a_local_test_job_may_be_a_trial(changes: dict):
    job = job_for(GRID_D, **changes)

    with pytest.raises(PlanError, match="Only a local test job"):
        make_test_grid(job, GRID_D, JIG, FIELD, LIMITS)
    with pytest.raises(PlanError, match="Only a local test job"):
        dark_trial_of(job, grid_spec_to_json(GRID_D), JIG, LIMITS)


def test_the_stations_own_check_of_the_spec_holds_the_cells_to_the_trials_caps():
    over = one_cell(70.1, 100.0, 0.02)

    with pytest.raises(PlanError, match=r"of 7\.0"):
        check_grid_job(job_for(over), over, JIG, LIMITS)


def test_who_is_a_trial_is_decided_from_the_job_and_its_stored_spec():
    plain = dataclasses.replace(GRID_D, dark_trial=False)

    assert dark_trial_of(job_for(GRID_D), grid_spec_to_json(GRID_D), JIG, LIMITS) is True
    assert dark_trial_of(job_for(plain), grid_spec_to_json(plain), JIG, LIMITS) is False
    assert dark_trial_of(job_for(plain), None, JIG, LIMITS) is False
    assert dark_trial_of(job_for(plain), "not a spec", JIG, LIMITS) is False
    assert dark_trial_of(job_for(plain), '{"dark_trial":true}', JIG, LIMITS) is False
