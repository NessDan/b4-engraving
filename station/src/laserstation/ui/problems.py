"""The fixed list of problems that can need the owner, as data.

Everything that shows a problem (the lamps, the screen, the printed card, ``laserctl status``
and the message sent to the backend) reads it from ``PROBLEMS``. Each row is the contract's
table (contracts/ui.md, "Problems") word for word.
"""

from __future__ import annotations

from dataclasses import dataclass

from laserstation.model import Outcome, Problem, StationMode, StationStatus


@dataclass(frozen=True)
class ProblemText:
    flashes: int
    """How many times the LASER lamp flashes before its pause."""
    sentence: str
    """What is wrong, in one plain sentence."""
    action: str
    """What the owner does about it."""
    clears: str
    """What makes it go away."""


PROBLEMS: dict[Problem, ProblemText] = {
    # | `PEDAL` | 1 | The pedal reads held down or unsteady. | Take everything off the pedal
    # and check its plug. | The pedal being up for 5 s |
    Problem.PEDAL: ProblemText(
        flashes=1,
        sentence="The pedal reads held down or unsteady.",
        action="Take everything off the pedal and check its plug.",
        clears="The pedal being up for 5 s",
    ),
    # | `LASER_LINK` | 2 | The station lost contact with the laser. | Switch the laser off.
    # Check the USB cable and the emergency stop. Switch it on again. | The laser coming back |
    Problem.LASER_LINK: ProblemText(
        flashes=2,
        sentence="The station lost contact with the laser.",
        action=(
            "Switch the laser off. Check the USB cable and the emergency stop. Switch it on again."
        ),
        clears="The laser coming back",
    ),
    # | `JOB_INTERRUPTED` | 3 | An engraving did not finish. | Switch the laser off and look at
    # the blank. On the admin page choose Queue again or Cancel. | Switching the laser off |
    Problem.JOB_INTERRUPTED: ProblemText(
        flashes=3,
        sentence="An engraving did not finish.",
        action=(
            "Switch the laser off and look at the blank. "
            "On the admin page choose Queue again or Cancel."
        ),
        clears="Switching the laser off",
    ),
    # | `NEEDS_CALIBRATION` | 4 | A job is waiting for a color whose settings have not been
    # tried yet. | Run a test grid for that color (at the PC). | The profile being marked
    # calibrated |
    Problem.NEEDS_CALIBRATION: ProblemText(
        flashes=4,
        sentence="A job is waiting for a color whose settings have not been tried yet.",
        action="Run a test grid for that color (at the PC).",
        clears="The profile being marked calibrated",
    ),
    # | `NOT_COMMISSIONED` | 5 | The station has not been set up for this laser yet. | Do the
    # commissioning steps (at the PC). | Commissioning |
    Problem.NOT_COMMISSIONED: ProblemText(
        flashes=5,
        sentence="The station has not been set up for this laser yet.",
        action="Do the commissioning steps (at the PC).",
        clears="Commissioning",
    ),
    # | `STATION_ERROR` | 6 | Something is wrong inside the station. | Ask at the PC: "check the
    # laser station". | A restart that works |
    Problem.STATION_ERROR: ProblemText(
        flashes=6,
        sentence="Something is wrong inside the station.",
        action='Ask at the PC: "check the laser station".',
        clears="A restart that works",
    ),
}


def shown_problem(status: StationStatus) -> Problem | None:
    """The problem this status shows, or None.

    ``status.problem`` when it is set. Otherwise a state that is a problem without naming one
    still shows one, so that it can never look like "all is well":

    - FAULT mode shows STATION_ERROR,
    - NOT_COMMISSIONED mode shows NOT_COMMISSIONED,
    - an INTERRUPTED last outcome shows JOB_INTERRUPTED.
    """
    if status.problem is not None:
        return status.problem
    if status.mode is StationMode.FAULT:
        return Problem.STATION_ERROR
    if status.mode is StationMode.NOT_COMMISSIONED:
        return Problem.NOT_COMMISSIONED
    if status.last_outcome is Outcome.INTERRUPTED:
        return Problem.JOB_INTERRUPTED
    return None
