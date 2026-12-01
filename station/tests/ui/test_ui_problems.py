"""The problem list: the contract's table, word for word, and which problem a status shows."""

from __future__ import annotations

import pytest

from laserstation.model import Job, JobState, Outcome, Problem, StationMode, StationStatus
from laserstation.ui.problems import PROBLEMS, ProblemText, shown_problem

# Copied by hand from contracts/ui.md, "Problems". The code must say exactly this.
CONTRACT = {
    Problem.PEDAL: (
        1,
        "The pedal reads held down or unsteady.",
        "Take everything off the pedal and check its plug.",
        "The pedal being up for 5 s",
    ),
    Problem.LASER_LINK: (
        2,
        "The station lost contact with the laser.",
        "Switch the laser off. Check the USB cable and the emergency stop. Switch it on again.",
        "The laser coming back",
    ),
    Problem.JOB_INTERRUPTED: (
        3,
        "An engraving did not finish.",
        "Switch the laser off and look at the blank. "
        "On the admin page choose Queue again or Cancel.",
        "Switching the laser off",
    ),
    Problem.NEEDS_CALIBRATION: (
        4,
        "A job is waiting for a color whose settings have not been tried yet.",
        "Run a test grid for that color (at the PC).",
        "The profile being marked calibrated",
    ),
    Problem.NOT_COMMISSIONED: (
        5,
        "The station has not been set up for this laser yet.",
        "Do the commissioning steps (at the PC).",
        "Commissioning",
    ),
    Problem.STATION_ERROR: (
        6,
        "Something is wrong inside the station.",
        'Ask at the PC: "check the laser station".',
        "A restart that works",
    ),
}


def _job() -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label="NESS",
        order_ref="#1001",
        material="gold",
        artwork_sha256="0" * 64,
        state=JobState.READY,
        created_at="2026-11-15T12:00:00Z",
    )


def test_every_problem_has_text() -> None:
    assert set(PROBLEMS) == set(Problem)
    assert all(isinstance(text, ProblemText) for text in PROBLEMS.values())


@pytest.mark.parametrize("problem", list(Problem))
def test_problem_text_matches_the_contract(problem: Problem) -> None:
    flashes, sentence, action, clears = CONTRACT[problem]
    text = PROBLEMS[problem]
    assert text.flashes == flashes
    assert text.sentence == sentence
    assert text.action == action
    assert text.clears == clears


def test_flash_counts_are_one_to_six_and_distinct() -> None:
    counts = sorted(text.flashes for text in PROBLEMS.values())
    assert counts == [1, 2, 3, 4, 5, 6]


def test_each_sentence_is_one_plain_sentence() -> None:
    for text in PROBLEMS.values():
        assert text.sentence.endswith(".")
        assert text.sentence.count(". ") == 0


def test_no_problem_when_all_is_well() -> None:
    status = StationStatus(mode=StationMode.LASER_OFF, message="LOAD GOLD BLANK", job=_job())
    assert shown_problem(status) is None


def test_the_status_problem_is_shown() -> None:
    status = StationStatus(mode=StationMode.NOT_ARMED, message="PROBLEM 2", problem=Problem.PEDAL)
    assert shown_problem(status) is Problem.PEDAL


def test_a_fault_without_a_named_problem_is_a_station_error() -> None:
    status = StationStatus(mode=StationMode.FAULT, message="")
    assert shown_problem(status) is Problem.STATION_ERROR


def test_a_named_problem_wins_over_the_fault_default() -> None:
    status = StationStatus(mode=StationMode.FAULT, message="", problem=Problem.LASER_LINK)
    assert shown_problem(status) is Problem.LASER_LINK


def test_not_commissioned_mode_shows_that_problem() -> None:
    status = StationStatus(mode=StationMode.NOT_COMMISSIONED, message="")
    assert shown_problem(status) is Problem.NOT_COMMISSIONED


def test_an_interrupted_outcome_shows_job_interrupted() -> None:
    status = StationStatus(mode=StationMode.NOT_ARMED, message="", last_outcome=Outcome.INTERRUPTED)
    assert shown_problem(status) is Problem.JOB_INTERRUPTED


def test_done_and_stopped_outcomes_are_not_problems() -> None:
    for outcome in (Outcome.DONE, Outcome.STOPPED):
        status = StationStatus(mode=StationMode.NOT_ARMED, message="", last_outcome=outcome)
        assert shown_problem(status) is None
