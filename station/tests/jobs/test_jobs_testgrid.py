"""Tests for laserstation.jobs.testgrid: a grid of filled squares, one setting per square.

The hand case: grid "G1-TEST", rows speed 500 and 5000 mm/s, columns power 20 and 100 %,
0.04 mm at 45 degrees and 30 kHz, with the default layout: 5 mm cells, 1 mm gaps, the
first cell's top-left corner at FACE (6, 12).

- Cells: row 1 is y 12..17, row 2 y 18..23; column 1 is x 6..11, column 2 x 12..17.
- Doses (20 W x power / 100 / (speed x 0.04)): row 1 column 1 is 4 / 20 = 0.2, row 1
  column 2 is 20 / 20 = 1.0, row 2 column 1 is 4 / 200 = 0.02, row 2 column 2 is
  20 / 200 = 0.1. Gentlest first: r2c1, r2c2, r1c1, r1c2, then the labels.
- Labels are 1.5 mm capitals, 0.5 mm clear of the grid. Column values are centred over
  their columns with the baseline at y = 11.5. Row values start at x = 17 + 0.5 = 17.5,
  centred on their rows: baselines at 12 + (5 + 1.5) / 2 = 15.25 and 21.25. The grid id
  starts at x = 6 with its baseline at 23 + 0.5 + 1.5 = 25.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import math

import pytest

from laserstation.errors import PlanError
from laserstation.geometry import FaceToField, Region, hatch, text_polylines, text_width
from laserstation.jobs.planner import (
    PlanLimits,
    check_plan,
    hatch_dose,
    plan_from_json,
    plan_to_json,
)
from laserstation.jobs.testgrid import (
    LABEL_GAP_MM,
    LABEL_HEIGHT_MM,
    GridAxis,
    GridSpec,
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
)

# ------------------------------------------------------------------------- fixtures

BASE = PassSpec(
    name="cell",
    kind="hatch",
    params=LaserParams(power_pct=50.0, speed_mm_s=1200.0, frequency_khz=30.0),
    line_spacing_mm=0.04,
    angle_deg=45.0,
)
LABEL = PassSpec(
    name="labels",
    kind="contour",
    params=LaserParams(power_pct=50.0, speed_mm_s=1200.0, frequency_khz=45.0),
)

SPEC = GridSpec(
    grid_id="G1-TEST",
    rows=GridAxis("speed_mm_s", (500.0, 5000.0)),
    columns=GridAxis("power_pct", (20.0, 100.0)),
    base=BASE,
    label=LABEL,
)

TEST_JOB = Job(
    id="local-grid-1",
    attempt=1,
    source="local",
    kind="test",
    label="G1-TEST",
    order_ref="",
    material="gold",
    artwork_sha256="0" * 64,
    state=JobState.QUEUED,
    created_at="2026-11-15T00:00:00Z",
)

TO_FIELD = FaceToField(JigCalibration())


def grid(spec=SPEC, *, job=TEST_JOB, jig=None, field=None, limits=None):
    return make_test_grid(
        job, spec, jig or JigCalibration(), field or FieldCalibration(), limits or PlanLimits()
    )


def cell_passes(plan):
    return [plan_pass for plan_pass in plan.passes if plan_pass.name.startswith("cell ")]


def field_bounds(paths):
    xs = [x for path in paths for x, _ in path.points]
    ys = [y for path in paths for _, y in path.points]
    return (min(xs), min(ys), max(xs), max(ys))


def face_box_in_field(min_x, min_y, max_x, max_y):
    return TO_FIELD.bounds((min_x, min_y, max_x, max_y))


def inside(inner, outer):
    return (
        outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and inner[2] <= outer[2]
        and inner[3] <= outer[3]
    )


# --------------------------------------------------------------------- cells, order


def test_one_pass_per_cell_and_one_for_the_labels():
    plan = grid()

    assert len(plan.passes) == 2 * 2 + 1
    assert len(cell_passes(plan)) == 4
    assert plan.passes[-1].name == "labels"


def test_cell_count_is_rows_times_columns():
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("speed_mm_s", (500.0, 800.0, 1200.0, 2000.0, 3000.0, 5000.0)),
        columns=GridAxis("power_pct", (20.0, 40.0, 60.0, 80.0, 100.0)),
    )

    assert len(cell_passes(grid(spec))) == 30


def test_gentlest_cell_comes_first_by_dose():
    plan = grid()

    assert [plan_pass.name for plan_pass in plan.passes] == [
        "cell r2 c1",
        "cell r2 c2",
        "cell r1 c1",
        "cell r1 c2",
        "labels",
    ]
    doses = [
        hatch_dose(dataclasses.replace(BASE, params=plan_pass.params), PlanLimits())
        for plan_pass in cell_passes(plan)
    ]
    assert doses == pytest.approx([0.02, 0.1, 0.2, 1.0], abs=1e-12)


def test_each_cell_carries_its_own_settings():
    plan = grid()

    params = {plan_pass.name: plan_pass.params for plan_pass in cell_passes(plan)}
    assert params == {
        "cell r1 c1": LaserParams(20.0, 500.0, 30.0),
        "cell r1 c2": LaserParams(100.0, 500.0, 30.0),
        "cell r2 c1": LaserParams(20.0, 5000.0, 30.0),
        "cell r2 c2": LaserParams(100.0, 5000.0, 30.0),
    }
    assert plan.passes[-1].params == LABEL.params


def test_each_cell_is_hatched_as_a_filled_square_in_its_place():
    plan = grid()

    by_name = {plan_pass.name: plan_pass for plan_pass in plan.passes}
    squares = {
        "cell r1 c1": (6.0, 12.0, 11.0, 17.0),
        "cell r1 c2": (12.0, 12.0, 17.0, 17.0),
        "cell r2 c1": (6.0, 18.0, 11.0, 23.0),
        "cell r2 c2": (12.0, 18.0, 17.0, 23.0),
    }
    for name, (x0, y0, x1, y1) in squares.items():
        square = Region.from_polygons([[[(x0, y0), (x1, y0), (x1, y1), (x0, y1)]]])
        expected = [TO_FIELD.points(segment) for segment in hatch(square, 0.04, 45.0, True)]
        assert [path.points for path in by_name[name].paths] == expected


def test_line_spacing_on_an_axis_changes_the_hatch():
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("line_spacing_mm", (0.05, 0.1)),
        columns=GridAxis("power_pct", (40.0,)),
    )

    plan = grid(spec)

    by_name = {plan_pass.name: plan_pass for plan_pass in plan.passes}
    square = Region.from_polygons([[[(6.0, 18.0), (11.0, 18.0), (11.0, 23.0), (6.0, 23.0)]]])
    expected = [TO_FIELD.points(segment) for segment in hatch(square, 0.1, 45.0, True)]
    assert [path.points for path in by_name["cell r2 c1"].paths] == expected
    # 0.1 mm halves the dose of 0.05 mm: row 2 is gentler and comes first.
    assert [plan_pass.name for plan_pass in plan.passes] == ["cell r2 c1", "cell r1 c1", "labels"]


def test_cells_sharing_a_frequency_are_grouped():
    # Frequency does not change the dose, so by dose alone the order would alternate
    # 60, 30, 60, 30 kHz. Grouped, the frequency changes once. Equal doses go to the
    # higher frequency first: its pulses are weaker.
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("frequency_khz", (30.0, 60.0)),
        columns=GridAxis("speed_mm_s", (500.0, 5000.0)),
    )

    plan = grid(spec)

    cells = cell_passes(plan)
    assert [plan_pass.name for plan_pass in cells] == [
        "cell r2 c2",
        "cell r2 c1",
        "cell r1 c2",
        "cell r1 c1",
    ]
    assert [plan_pass.params.frequency_khz for plan_pass in cells] == [60.0, 60.0, 30.0, 30.0]


def test_three_frequencies_change_twice():
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("power_pct", (40.0, 20.0)),
        columns=GridAxis("frequency_khz", (30.0, 45.0, 60.0)),
    )

    plan = grid(spec)

    frequencies = [plan_pass.params.frequency_khz for plan_pass in cell_passes(plan)]
    assert frequencies == [60.0, 60.0, 45.0, 45.0, 30.0, 30.0]
    assert [plan_pass.params.power_pct for plan_pass in cell_passes(plan)] == [20.0, 40.0] * 3


def test_first_cell_is_the_gentlest_of_all_when_frequency_is_an_axis():
    # Every frequency group holds the same doses, so the group with the weakest pulses
    # (the highest frequency) goes first, and in it the lowest dose: row 2, column 2.
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("frequency_khz", (30.0, 60.0)),
        columns=GridAxis("power_pct", (40.0, 20.0)),
    )

    plan = grid(spec)

    assert plan.passes[0].name == "cell r2 c2"
    assert plan.passes[0].params == LaserParams(20.0, 1200.0, 60.0)


def test_labels_come_after_every_cell():
    # The first thing the laser marks is the gentlest cell, never a label.
    plan = grid()

    assert [plan_pass.name for plan_pass in plan.passes].index("labels") == len(plan.passes) - 1


# --------------------------------------------------------------------------- labels


def expected_label_strokes():
    h = LABEL_HEIGHT_MM
    strokes = []
    for column_left, text in ((6.0, "20"), (12.0, "100")):
        x = column_left + (5.0 - text_width(text, h)) / 2.0
        strokes += text_polylines(text, h, (x, 11.5))
    strokes += text_polylines("500", h, (17.5, 15.25))
    strokes += text_polylines("5000", h, (17.5, 21.25))
    strokes += text_polylines("G1-TEST", h, (6.0, 25.0))
    return [TO_FIELD.points(stroke) for stroke in strokes]


def test_label_height_is_the_fonts_legibility_floor():
    assert LABEL_HEIGHT_MM == 1.5


def test_labels_are_the_values_and_the_grid_id_beside_the_grid():
    plan = grid()

    assert [path.points for path in plan.passes[-1].paths] == expected_label_strokes()


@pytest.mark.parametrize(
    ("text", "origin"),
    [
        ("20", (6.0 + (5.0 - text_width("20", 1.5)) / 2.0, 11.5)),
        ("100", (12.0 + (5.0 - text_width("100", 1.5)) / 2.0, 11.5)),
        ("500", (17.5, 15.25)),
        ("5000", (17.5, 21.25)),
        ("G1-TEST", (6.0, 25.0)),
    ],
)
def test_each_labels_bounding_box_is_inside_the_engrave_window(text, origin):
    x, baseline = origin
    box = (x, baseline - 1.5, x + text_width(text, 1.5), baseline)

    assert inside(box, (2.0, 9.0, 78.0, 52.0))


def test_labels_and_cells_do_not_overlap():
    plan = grid()

    label_box = field_bounds(plan.passes[-1].paths[:2])  # the column label "20"
    cell_box = face_box_in_field(6.0, 12.0, 11.0, 17.0)
    # In the field y runs up: the label sits above the cell, 0.5 mm clear.
    assert label_box[1] >= cell_box[3] + 0.5 - 1e-9


def test_whole_grid_is_inside_the_engrave_window_and_the_preview_covers_it():
    plan = grid()

    window = face_box_in_field(2.0, 9.0, 78.0, 52.0)
    assert inside(plan.bounds_mm, window)
    # The preview is the box of cells and labels: from the grid's left edge (x 6) to the
    # end of the widest row label, and from the top of the column labels (y 10) to the
    # baseline of the grid id (y 25).
    right = 17.5 + text_width("5000", 1.5)
    assert plan.preview == TO_FIELD.points(((6.0, 10.0), (right, 10.0), (right, 25.0), (6.0, 25.0)))


def test_label_values_are_written_without_a_trailing_zero():
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("line_spacing_mm", (0.04,)),
        columns=GridAxis("power_pct", (40.0,)),
    )

    plan = grid(spec)

    h = LABEL_HEIGHT_MM
    expected = [
        *text_polylines("40", h, (6.0 + (5.0 - text_width("40", h)) / 2.0, 11.5)),
        *text_polylines("0.04", h, (11.5, 15.25)),
        *text_polylines("G1-TEST", h, (6.0, 19.0)),
    ]
    assert [path.points for path in plan.passes[-1].paths] == [
        TO_FIELD.points(stroke) for stroke in expected
    ]


@pytest.mark.parametrize(
    "origin",
    [
        # Cells end at x = 68 + 11 = 79, past 78.
        (68.0, 12.0),
        # Cells end at 74; the row label "5000" at 74.5 + 5.125 = 79.625.
        (63.0, 12.0),
        # Column labels start at 10.5 - 0.5 - 1.5 = 8.5, above 9.
        (6.0, 10.5),
        # Cells end at y = 51; the grid id's baseline is at 51 + 0.5 + 1.5 = 53, below 52.
        (6.0, 40.0),
        # Cells start at x = 1, left of 2.
        (1.0, 12.0),
    ],
)
def test_grid_that_does_not_fit_the_engrave_window_is_refused(origin):
    spec = dataclasses.replace(SPEC, origin_face_mm=origin)

    with pytest.raises(PlanError, match="engrave window"):
        grid(spec)


def test_grid_whose_labels_touch_the_window_edges_is_allowed():
    # Left: the cells at x = 6. Top: the column labels at y = 10. Right: the row label
    # "5000" at 17.5 + its width. Bottom: the grid id's baseline at y = 25.
    window = (6.0, 10.0, 17.5 + text_width("5000", 1.5), 25.0)

    plan = grid(jig=JigCalibration(engrave_window_mm=window))

    assert plan.bounds_mm == pytest.approx(TO_FIELD.bounds(window), abs=1e-12)


@pytest.mark.parametrize("edge", [0, 1, 2, 3])
def test_grid_a_hair_past_a_window_edge_is_refused(edge):
    window = [6.0, 10.0, 17.5 + text_width("5000", 1.5), 25.0]
    window[edge] += 0.001 if edge < 2 else -0.001

    with pytest.raises(PlanError, match="engrave window"):
        grid(jig=JigCalibration(engrave_window_mm=tuple(window)))


def test_column_label_wider_than_a_column_is_refused():
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("power_pct", (40.0,)),
        columns=GridAxis("line_spacing_mm", (0.035, 0.045)),
    )

    # "0.035" is 5.6875 mm wide at 1.5 mm; columns 6 mm apart leave 5.5 mm.
    with pytest.raises(PlanError, match=r"column label '0\.035'"):
        grid(spec)


def test_labels_taller_than_a_row_is_refused():
    # 1 mm cells with 0.5 mm gaps are 1.5 mm apart: 1 mm of room for 1.5 mm labels.
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("speed_mm_s", (1200.0,)),
        columns=GridAxis("power_pct", (50.0,)),
        cell_mm=1.0,
        gap_mm=0.5,
    )

    with pytest.raises(PlanError, match=r"1\.5 mm tall"):
        grid(spec)


def test_label_text_the_font_cannot_draw_is_refused():
    with pytest.raises(PlanError, match="grid id"):
        grid(dataclasses.replace(SPEC, grid_id="G1_GOLD"))


SMALL = GridSpec(
    grid_id="G1-SMALL",
    rows=GridAxis("speed_mm_s", (500.0, 800.0)),
    columns=GridAxis("line_spacing_mm", (1.0,)),
    base=dataclasses.replace(BASE, angle_deg=0.0),
    label=LABEL,
    cell_mm=1.0,
    gap_mm=1.0,
)


def test_labels_of_cells_smaller_than_the_labels_move_out_to_keep_their_gap():
    # A 1.5 mm row label centred on a 1 mm row reaches 0.25 mm past it. So the column
    # labels sit 0.25 mm higher and the grid id 0.25 mm lower than with large cells:
    # column "1" on y 11.25, rows "500" and "800" on 13.25 and 15.25 from x = 7.5, and the
    # grid id on 15 + 0.5 + 0.25 + 1.5 = 17.25.
    plan = grid(SMALL)

    h = LABEL_HEIGHT_MM
    expected = [
        *text_polylines("1", h, (6.0 + (1.0 - text_width("1", h)) / 2.0, 11.25)),
        *text_polylines("500", h, (7.5, 13.25)),
        *text_polylines("800", h, (7.5, 15.25)),
        *text_polylines("G1-SMALL", h, (6.0, 17.25)),
    ]
    assert [path.points for path in plan.passes[-1].paths] == [
        TO_FIELD.points(stroke) for stroke in expected
    ]


@pytest.mark.parametrize("cell_mm", [1.0, 1.25, 1.5, 5.0])
def test_label_boxes_of_any_cell_size_stay_a_label_gap_apart(cell_mm):
    # Each label's box on the FACE, from the strokes the plan draws: the default jig maps
    # FACE (x, y) to FIELD (x - 40, 30.5 - y). The labels are drawn in order: the column
    # value, the two row values, the grid id.
    spec = dataclasses.replace(SMALL, cell_mm=cell_mm)
    plan = grid(spec)

    strokes = [[(x + 40.0, 30.5 - y) for x, y in path.points] for path in plan.passes[-1].paths]
    counts = [len(text_polylines(text, LABEL_HEIGHT_MM)) for text in ("1", "500", "800")]
    starts = [0, counts[0], counts[0] + counts[1], sum(counts), len(strokes)]
    boxes = []
    for first, last in itertools.pairwise(starts):
        points = [point for stroke in strokes[first:last] for point in stroke]
        xs, ys = [x for x, _ in points], [y for _, y in points]
        boxes.append((min(xs), min(ys), max(xs), max(ys)))
    for a, b in itertools.combinations(boxes, 2):
        gap = max(b[0] - a[2], a[0] - b[2], b[1] - a[3], a[1] - b[3])
        assert gap >= LABEL_GAP_MM - 1e-9, (a, b)


# --------------------------------------------------------------------------- limits


def test_one_cell_over_the_dose_limit_refuses_the_whole_grid_naming_it():
    # 100 % at 480 mm/s and 0.04 mm is 20 / 19.2 = 1.04 J/mm2.
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("speed_mm_s", (480.0, 1000.0)),
        columns=GridAxis("power_pct", (50.0, 100.0)),
    )

    with pytest.raises(PlanError, match="max_dose_j_mm2") as refused:
        grid(spec)

    assert "row 1, column 2" in str(refused.value)


def test_dose_limit_is_the_local_one():
    with pytest.raises(PlanError, match="max_dose_j_mm2") as refused:
        grid(limits=PlanLimits(max_dose_j_mm2=0.5))

    assert "row 1, column 2" in str(refused.value)


@pytest.mark.parametrize(
    ("axis", "values", "limit", "cell"),
    [
        ("power_pct", (50.0, 5.0), "min_power_pct", "row 1, column 2"),
        ("power_pct", (50.0, 101.0), "max_power_pct", "row 1, column 2"),
        ("frequency_khz", (20.0, 30.0), "min_frequency_khz", "row 1, column 1"),
        ("frequency_khz", (30.0, 80.0), "max_frequency_khz", "row 1, column 2"),
        ("speed_mm_s", (1000.0, 0.0), "speed", "row 1, column 2"),
        ("speed_mm_s", (1000.0, -500.0), "speed", "row 1, column 2"),
        ("line_spacing_mm", (0.04, 0.0), "spacing", "row 1, column 2"),
        ("line_spacing_mm", (0.04, -0.04), "spacing", "row 1, column 2"),
    ],
)
def test_limits_apply_to_every_cell(axis, values, limit, cell):
    spec = dataclasses.replace(
        SPEC, rows=GridAxis("power_pct", (50.0,)), columns=GridAxis(axis, values)
    )
    if axis == "power_pct":
        spec = dataclasses.replace(spec, rows=GridAxis("speed_mm_s", (1200.0,)))

    with pytest.raises(PlanError, match=limit) as refused:
        grid(spec)

    assert cell in str(refused.value)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, True, "40"])
def test_axis_value_that_is_not_a_finite_number_is_refused(bad):
    spec = dataclasses.replace(SPEC, columns=GridAxis("power_pct", (20.0, bad)))

    with pytest.raises(PlanError):
        grid(spec)


def test_label_pass_must_keep_the_limits_too():
    label = dataclasses.replace(LABEL, params=LaserParams(120.0, 1200.0, 45.0))

    with pytest.raises(PlanError, match="max_power_pct") as refused:
        grid(dataclasses.replace(SPEC, label=label))

    assert "label" in str(refused.value)


def test_hatch_label_pass_is_held_to_its_dose():
    # A hatch pass may be given as the label pass; its dose is still checked.
    label = dataclasses.replace(BASE, name="labels", params=LaserParams(100.0, 400.0, 45.0))

    with pytest.raises(PlanError, match="max_dose_j_mm2"):
        grid(dataclasses.replace(SPEC, label=label))


def test_label_strokes_are_held_to_the_line_energy_limit():
    # 20 W x 100 % / 400 mm/s = 0.05 J on each millimetre of every stroke.
    label = dataclasses.replace(LABEL, params=LaserParams(100.0, 400.0, 45.0))

    with pytest.raises(PlanError, match="max_line_energy_j_mm") as refused:
        grid(dataclasses.replace(SPEC, label=label))

    assert "label" in str(refused.value)


def test_label_strokes_on_the_line_energy_limit_are_allowed():
    label = dataclasses.replace(LABEL, params=LaserParams(100.0, 500.0, 45.0))

    plan = grid(dataclasses.replace(SPEC, label=label))

    assert plan.passes[-1].params == label.params


def test_cells_are_held_to_the_line_energy_limit():
    # Lines 1 mm apart at 100 % and 400 mm/s are 0.05 J/mm2 by the hatch formula, but each
    # line gets 0.05 J on every millimetre.
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("line_spacing_mm", (1.0,)),
        columns=GridAxis("speed_mm_s", (500.0, 400.0)),
        base=dataclasses.replace(BASE, params=LaserParams(100.0, 1200.0, 30.0)),
    )

    with pytest.raises(PlanError, match="max_line_energy_j_mm") as refused:
        grid(spec)

    assert "row 1, column 2" in str(refused.value)


G1 = dataclasses.replace(
    SPEC,
    rows=GridAxis("speed_mm_s", (500.0, 800.0, 1200.0, 2000.0, 3000.0, 5000.0)),
    columns=GridAxis("power_pct", (20.0, 40.0, 60.0, 80.0, 100.0)),
)


@pytest.mark.parametrize("rotation", [0.0, 30.0, 90.0])
def test_the_stations_own_check_accepts_a_grid_with_its_hottest_cell_on_the_limit(rotation):
    # Cells are 1 mm apart and the labels 0.5 mm clear of them, so their doses do not add
    # up, even where a turned jig makes the cells' boxes in the field overlap.
    jig = JigCalibration(rotation_deg=rotation)

    plan = grid(G1, jig=jig)

    check_plan(plan, PlanLimits(), FieldCalibration())
    check_plan(plan_from_json(plan_to_json(plan)), PlanLimits(), FieldCalibration())


@pytest.mark.parametrize("huge", [10**400, 10**5000], ids=["401 digits", "5001 digits"])
def test_an_axis_value_too_large_for_a_float_is_refused(huge):
    spec = dataclasses.replace(SPEC, columns=GridAxis("power_pct", (20.0, huge)))

    with pytest.raises(PlanError, match="finite"):
        grid(spec)


@pytest.mark.parametrize("huge", [10**400, 10**5000], ids=["401 digits", "5001 digits"])
def test_a_layout_number_too_large_for_a_float_is_refused(huge):
    with pytest.raises(PlanError, match="cell_mm"):
        grid(dataclasses.replace(SPEC, cell_mm=huge))
    with pytest.raises(PlanError, match="origin"):
        grid(dataclasses.replace(SPEC, origin_face_mm=(6.0, huge)))


def test_a_label_pass_value_too_long_to_write_out_is_refused():
    with pytest.raises(PlanError):
        grid(dataclasses.replace(SPEC, label=dataclasses.replace(LABEL, kind=10**5000)))


def test_time_limit_applies_to_the_grid():
    with pytest.raises(PlanError, match="max_seconds"):
        grid(limits=PlanLimits(max_seconds=0.5))


def test_field_window_applies_to_the_grid():
    with pytest.raises(PlanError, match="field window"):
        # The cells start at FACE x = 6, which is FIELD x = 6 - 40 - 30 = -64.
        grid(jig=JigCalibration(centre_mm=(-30.0, 0.0)), field=FieldCalibration())


def test_cell_with_no_hatch_line_is_refused():
    # 3 mm lines in 1 mm cells can miss a cell entirely.
    spec = dataclasses.replace(
        SPEC,
        rows=GridAxis("line_spacing_mm", (3.0,)),
        columns=GridAxis("power_pct", (50.0,)),
        cell_mm=1.0,
        gap_mm=2.0,
        base=dataclasses.replace(BASE, angle_deg=0.0),
    )

    with pytest.raises(PlanError, match="no hatch line"):
        grid(spec)


# ----------------------------------------------------------------------- the spec


@pytest.mark.parametrize(
    "job",
    [
        dataclasses.replace(TEST_JOB, source="backend", kind="order"),
        dataclasses.replace(TEST_JOB, kind="order"),
    ],
)
def test_only_test_jobs_may_carry_a_grid(job):
    with pytest.raises(PlanError, match="test job"):
        grid(job=job)


def test_a_web_test_job_may_carry_a_normal_or_cross_hatched_grid():
    web_job = dataclasses.replace(TEST_JOB, source="backend", kind="test")
    # Default 1.0 J/mm2 limit refuses cross-hatched 2.0 J/mm2 cell
    with pytest.raises(PlanError, match="cross-hatch"):
        grid(dataclasses.replace(SPEC, cross_hatch=True), job=web_job)
    # With raised dose + line-energy limits, the cross-hatched grid succeeds (4 cells x 2 + 1 = 9)
    plan = grid(
        dataclasses.replace(SPEC, cross_hatch=True),
        job=web_job,
        limits=PlanLimits(max_dose_j_mm2=5.0, max_line_energy_j_mm=0.4),
    )
    assert plan.dark_trial is False
    assert len(plan.passes) == 9


def test_rows_and_columns_must_vary_different_settings():
    spec = dataclasses.replace(SPEC, columns=GridAxis("speed_mm_s", (800.0, 1200.0)))

    with pytest.raises(PlanError, match="speed_mm_s"):
        grid(spec)


def test_unknown_axis_is_refused():
    spec = dataclasses.replace(SPEC, columns=GridAxis("angle_deg", (0.0, 45.0)))

    with pytest.raises(PlanError, match="angle_deg"):
        grid(spec)


@pytest.mark.parametrize("values", [(), [20.0, 40.0], tuple(float(v) for v in range(20, 72))])
def test_axis_needs_a_tuple_of_one_to_fifty_values(values):
    spec = dataclasses.replace(SPEC, columns=GridAxis("power_pct", values))

    with pytest.raises(PlanError, match="power_pct"):
        grid(spec)


def test_base_pass_must_be_a_hatch():
    spec = dataclasses.replace(SPEC, base=dataclasses.replace(BASE, kind="contour"))

    with pytest.raises(PlanError, match="hatch"):
        grid(spec)


@pytest.mark.parametrize("grid_id", ["", "g1-gold", "G1 GOLD", "G1/GOLD", "X" * 33, 7])
def test_grid_id_must_be_capitals_digits_and_dashes(grid_id):
    with pytest.raises(PlanError, match="grid id"):
        grid(dataclasses.replace(SPEC, grid_id=grid_id))


@pytest.mark.parametrize(
    "change",
    [
        {"cell_mm": 0.0},
        {"cell_mm": 0.5},
        {"cell_mm": math.nan},
        {"gap_mm": 0.0},
        {"gap_mm": 0.25},
        {"gap_mm": math.inf},
        {"origin_face_mm": (math.nan, 12.0)},
        {"origin_face_mm": (6.0,)},
    ],
)
def test_layout_numbers_must_be_usable(change):
    with pytest.raises(PlanError):
        grid(dataclasses.replace(SPEC, **change))


def test_plan_names_the_job_and_its_material():
    plan = grid()

    assert (plan.job_id, plan.attempt, plan.material) == ("local-grid-1", 1, "gold")


def test_two_runs_give_byte_identical_plans():
    assert plan_to_json(grid()) == plan_to_json(grid())


# ------------------------------------------------------------------------------ JSON


def test_grid_spec_json_round_trip_is_exact():
    assert grid_spec_from_json(grid_spec_to_json(SPEC)) == SPEC


def test_grid_spec_json_round_trip_keeps_every_field():
    spec = GridSpec(
        grid_id="G2-GOLD-A",
        rows=GridAxis("line_spacing_mm", (0.02, 0.03, 0.1)),
        columns=GridAxis("frequency_khz", (30.0, 45.5)),
        base=dataclasses.replace(BASE, angle_deg=135.0, bidirectional=False),
        label=dataclasses.replace(LABEL, line_spacing_mm=0.07),
        cell_mm=4.0,
        gap_mm=1.5,
        origin_face_mm=(8.25, 13.0),
    )

    again = grid_spec_from_json(grid_spec_to_json(spec))

    assert again == spec
    assert grid_spec_to_json(again) == grid_spec_to_json(spec)


def test_grid_spec_json_is_one_line_of_ascii():
    text = grid_spec_to_json(SPEC)

    assert isinstance(text, str)
    text.encode("ascii")
    assert "\n" not in text


def test_a_grid_from_stored_json_is_the_same_plan():
    again = grid_spec_from_json(grid_spec_to_json(SPEC))

    assert plan_to_json(grid(again)) == plan_to_json(grid())


def spec_document():
    return json.loads(grid_spec_to_json(SPEC))


def test_whole_numbers_in_hand_written_json_are_read_as_decimals():
    document = spec_document()
    document["columns"]["values"] = [20, 100]

    spec = grid_spec_from_json(json.dumps(document))

    assert spec.columns.values == (20.0, 100.0)
    assert all(type(value) is float for value in spec.columns.values)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("rows", "values"), "500"),
        (("rows", "values"), [500.0, True]),
        (("rows", "values"), [500.0, "5000"]),
        (("rows", "name"), "angle_deg"),
        (("rows",), [500.0]),
        (("base", "params", "power_pct"), "50"),
        (("base", "params", "pulse_width_ns"), 100),
        (("base", "bidirectional"), "yes"),
        (("base", "kind"), "raster"),
        (("label", "name"), 3),
        (("cell_mm",), None),
        (("origin_face_mm",), [6.0]),
        (("grid_id",), 1),
        (("format",), "laserstation-grid-0"),
    ],
)
def test_grid_spec_json_with_a_wrong_type_or_value_is_refused(path, value):
    document = spec_document()
    target = document
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    with pytest.raises(PlanError):
        grid_spec_from_json(json.dumps(document))


def test_grid_spec_json_with_an_unknown_key_is_refused():
    document = spec_document()
    document["base"]["dwell_ms"] = 3.0

    with pytest.raises(PlanError, match="dwell_ms"):
        grid_spec_from_json(json.dumps(document))


@pytest.mark.parametrize("key", ["grid_id", "rows", "base", "label", "cell_mm", "origin_face_mm"])
def test_grid_spec_json_with_a_missing_key_is_refused(key):
    document = spec_document()
    del document[key]

    with pytest.raises(PlanError, match=key):
        grid_spec_from_json(json.dumps(document))


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_grid_spec_json_with_a_number_that_is_not_finite_is_refused(literal):
    text = grid_spec_to_json(SPEC).replace("5000.0", literal)

    with pytest.raises(PlanError):
        grid_spec_from_json(text)


def test_grid_spec_json_with_a_whole_number_too_large_for_a_float_is_refused():
    text = grid_spec_to_json(SPEC).replace('"cell_mm":5.0', '"cell_mm":1' + "0" * 400)

    with pytest.raises(PlanError, match="cell_mm"):
        grid_spec_from_json(text)


def test_grid_spec_json_with_a_whole_number_too_long_to_read_is_refused():
    text = grid_spec_to_json(SPEC).replace('"cell_mm":5.0', '"cell_mm":1' + "0" * 5000)

    with pytest.raises(PlanError):
        grid_spec_from_json(text)


def test_grid_spec_json_with_a_repeated_key_is_refused():
    text = grid_spec_to_json(SPEC).replace('{"format"', '{"cell_mm":9.0,"format"', 1)

    with pytest.raises(PlanError, match="cell_mm"):
        grid_spec_from_json(text)


@pytest.mark.parametrize("text", ["", "[]", "null", "{}", "not json", b"{}"])
def test_grid_spec_garbage_is_refused(text):
    with pytest.raises(PlanError):
        grid_spec_from_json(text)
