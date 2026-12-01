"""frame_for: one test per row of the lamp table and per problem, plus the rules around it.

The expected frames are written out by hand from contracts/ui.md, "The lamps", so that a
mistake in the code's table shows up here instead of being copied.
"""

from __future__ import annotations

import pytest

from laserstation.model import (
    Job,
    JobState,
    MaterialProfile,
    Outcome,
    Problem,
    StationMode,
    StationStatus,
)
from laserstation.ui.indicator import Blink, LampFrame, frame_for

OFF, ON, SLOW, FAST = Blink.OFF, Blink.ON, Blink.SLOW, Blink.FAST
HEARTBEAT, HEARTBEAT2 = Blink.HEARTBEAT, Blink.HEARTBEAT2
BLINKING = {SLOW, FAST, HEARTBEAT, HEARTBEAT2}


def profile(name: str, lamp: str) -> MaterialProfile:
    return MaterialProfile(
        name=name,
        display_name=f"{name.title()} anodized",
        lamp=lamp,
        led_rgb=(1.0, 0.35, 0.0),
        calibrated=True,
        passes=(),
    )


MATERIALS = {
    "gold": profile("gold", "gold"),
    "black": profile("black", "black"),
    "blue": profile("blue", "blue"),  # a lamp value the strip does not have
}


def job(material: str = "gold") -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label="NESS",
        order_ref="#1001",
        material=material,
        artwork_sha256="0" * 64,
        state=JobState.READY,
        created_at="2026-11-15T12:00:00Z",
    )


def status(mode: StationMode, **kwargs: object) -> StationStatus:
    return StationStatus(mode=mode, message="", **kwargs)  # type: ignore[arg-type]


def lamps(st: StationStatus | None, backend_silent: bool = False) -> LampFrame:
    return frame_for(st, MATERIALS, backend_silent=backend_silent)


# ------------------------------------------------------------------ one test per table row


def test_row_starting() -> None:
    # | Starting | off | off | fast blink | |
    assert lamps(status(StationMode.STARTING)) == LampFrame(ok=FAST)


def test_row_nothing_to_do_laser_off() -> None:
    # | Nothing to do (LASER_OFF or NOT_ARMED, no job) | off | off | one short flash every 4 s |
    assert lamps(status(StationMode.LASER_OFF)) == LampFrame(ok=HEARTBEAT)


def test_row_nothing_to_do_not_armed() -> None:
    assert lamps(status(StationMode.NOT_ARMED)) == LampFrame(ok=HEARTBEAT)


def test_row_job_waiting_laser_off_gold() -> None:
    # | A job is waiting, laser off (LASER_OFF with a job) | **on** | off | flash every 4 s |
    st = status(StationMode.LASER_OFF, job=job("gold"))
    assert lamps(st) == LampFrame(gold=ON, ok=HEARTBEAT)


def test_row_job_waiting_laser_off_black() -> None:
    st = status(StationMode.LASER_OFF, job=job("black"))
    assert lamps(st) == LampFrame(black=ON, ok=HEARTBEAT)


def test_row_laser_on_pedal_dead_job_waiting() -> None:
    # | Laser on, pedal dead, a job is waiting (NOT_ARMED with a job, no outcome) | on | off |
    # slow blink |
    st = status(StationMode.NOT_ARMED, job=job("gold"))
    assert lamps(st) == LampFrame(gold=ON, ok=SLOW)


def test_row_armed() -> None:
    # | Armed: the pedal is live (ARMED) | slow blink | off | off | one short beep on entering |
    st = status(StationMode.ARMED, job=job("black"))
    assert lamps(st) == LampFrame(black=SLOW, beep="short")


def test_row_preview() -> None:
    # | Red dot tracing (PREVIEW) | fast blink | off | off | |
    st = status(StationMode.PREVIEW, job=job("gold"))
    assert lamps(st) == LampFrame(gold=FAST)


def test_row_holding() -> None:
    # | Hold in progress, about to fire (HOLDING) | on | **fast blink** | off | ticking |
    st = status(StationMode.HOLDING, job=job("gold"))
    assert lamps(st) == LampFrame(gold=ON, laser=FAST, beep="tick")


def test_row_hold_done_lift_your_foot() -> None:
    # Not in the contract's table yet. The owner's decision of 2026-11-16: the laser fires on
    # the release after a completed hold. | Hold done: lift your foot (RELEASING) | on | fast
    # blink | fast blink | fast beeping |
    st = status(StationMode.RELEASING, job=job("gold"))
    assert lamps(st) == LampFrame(gold=ON, laser=FAST, ok=FAST, beep="lift")


def test_lift_is_told_from_holding_and_engraving_by_position_and_rhythm_not_colour() -> None:
    """Every lamp of the strip is one colour behind a printed label, so what tells "lift your
    foot" apart must be which lamps are lit and how they blink."""
    holding = lamps(status(StationMode.HOLDING, job=job("gold")))
    lift = lamps(status(StationMode.RELEASING, job=job("gold")))
    engraving = lamps(status(StationMode.MARKING, job=job("gold")))
    # Position: OK is lit only for "lift".
    assert holding.ok is OFF
    assert engraving.ok is OFF
    assert lift.ok is not OFF
    # Rhythm: LASER blinks where engraving holds it on; the buzzer is not holding's.
    assert lift.laser is FAST
    assert engraving.laser is ON
    assert lift.beep not in (holding.beep, engraving.beep)


def test_row_marking() -> None:
    # | Engraving (MARKING) | on | **on** | off | |
    st = status(StationMode.MARKING, job=job("gold"), progress=0.4)
    assert lamps(st) == LampFrame(gold=ON, laser=ON)


def test_row_finished_well() -> None:
    # | Finished well (NOT_ARMED, outcome DONE) | off | off | **on** | two beeps |
    # The table says steady ON, but "DONE. SWITCH LASER OFF" asks him to act, and the
    # contract's own principle is "a state that asks him to act blinks" (so a lamp frozen by
    # a crash never looks like an instruction). The contract contradicts itself; OK blinks
    # slowly, as it does for the other "go to the laser switch" state (see contract_notes).
    st = status(StationMode.NOT_ARMED, last_outcome=Outcome.DONE)
    assert lamps(st) == LampFrame(ok=SLOW, beep="double")


def test_row_stopped_with_the_pedal() -> None:
    # | Stopped with the pedal (NOT_ARMED, outcome STOPPED) | off | slow blink | on | one long
    # beep |
    st = status(StationMode.NOT_ARMED, last_outcome=Outcome.STOPPED)
    assert lamps(st) == LampFrame(laser=SLOW, ok=ON, beep="long")


@pytest.mark.parametrize(
    ("problem", "flashes"),
    [
        (Problem.PEDAL, 1),
        (Problem.LASER_LINK, 2),
        (Problem.JOB_INTERRUPTED, 3),
        (Problem.NEEDS_CALIBRATION, 4),
        (Problem.NOT_COMMISSIONED, 5),
        (Problem.STATION_ERROR, 6),
    ],
)
def test_row_problem(problem: Problem, flashes: int) -> None:
    # | A problem (`status.problem` set) | off | N flashes, a pause, repeat | off | one long beep
    # on entering |
    st = status(StationMode.NOT_ARMED, job=job("gold"), problem=problem)
    assert lamps(st) == LampFrame(laser_count=flashes, beep="long")


def test_row_backend_silent_nothing_to_do() -> None:
    # | Backend not reached for 10 minutes (any calm state) | as above | as above | two flashes
    # every 4 s instead of one |
    assert lamps(status(StationMode.LASER_OFF), backend_silent=True) == LampFrame(ok=HEARTBEAT2)


def test_row_backend_silent_job_waiting() -> None:
    st = status(StationMode.LASER_OFF, job=job("black"))
    assert lamps(st, backend_silent=True) == LampFrame(black=ON, ok=HEARTBEAT2)


# ---------------------------------------------------------------------- the rules around it


def test_no_status_at_all_is_all_dark() -> None:
    assert lamps(None) == LampFrame()
    assert LampFrame() == LampFrame(OFF, OFF, OFF, OFF, 0, "")


def test_backend_silence_changes_nothing_outside_the_heartbeat() -> None:
    for st in (
        status(StationMode.ARMED, job=job()),
        status(StationMode.NOT_ARMED, job=job()),
        status(StationMode.NOT_ARMED, last_outcome=Outcome.DONE),
        status(StationMode.STARTING),
        status(StationMode.FAULT, problem=Problem.LASER_LINK),
    ):
        assert lamps(st, backend_silent=True) == lamps(st)


def test_warming_up_changes_nothing() -> None:
    for mode in (StationMode.ARMED, StationMode.PREVIEW):
        cold = status(mode, job=job(), warming_up=True)
        warm = status(mode, job=job(), warming_up=False)
        assert lamps(cold) == lamps(warm)


# ------------------------------------------------------- states the table does not name


def test_fault_without_a_named_problem_shows_station_error() -> None:
    assert lamps(status(StationMode.FAULT)) == LampFrame(laser_count=6, beep="long")


def test_not_commissioned_mode_shows_problem_5() -> None:
    st = status(StationMode.NOT_COMMISSIONED)
    assert lamps(st) == LampFrame(laser_count=5, beep="long")


def test_interrupted_outcome_shows_problem_3() -> None:
    st = status(StationMode.NOT_ARMED, last_outcome=Outcome.INTERRUPTED)
    assert lamps(st) == LampFrame(laser_count=3, beep="long")


def test_an_outcome_beats_a_waiting_job() -> None:
    st = status(StationMode.NOT_ARMED, job=job(), last_outcome=Outcome.DONE)
    assert lamps(st) == LampFrame(ok=SLOW, beep="double")


# ------------------------------------------------------------------------------ precedence


def test_a_problem_beats_every_calm_state() -> None:
    for st in (
        status(StationMode.STARTING, problem=Problem.STATION_ERROR),
        status(StationMode.LASER_OFF, job=job(), problem=Problem.NEEDS_CALIBRATION),
        status(StationMode.NOT_ARMED, last_outcome=Outcome.DONE, problem=Problem.PEDAL),
    ):
        assert lamps(st).laser_count > 0
        assert lamps(st).ok is OFF


@pytest.mark.parametrize("mode", [StationMode.HOLDING, StationMode.RELEASING, StationMode.MARKING])
def test_a_problem_never_changes_the_lamps_while_the_laser_is_about_to_fire_or_firing(
    mode: StationMode,
) -> None:
    with_problem = status(mode, job=job(), problem=Problem.NEEDS_CALIBRATION)
    without = status(mode, job=job())
    assert lamps(with_problem) == lamps(without)


@pytest.mark.parametrize(
    ("mode", "rhythm"), [(StationMode.ARMED, SLOW), (StationMode.PREVIEW, FAST)]
)
@pytest.mark.parametrize("problem", list(Problem))
def test_a_problem_while_the_pedal_is_live_keeps_the_job_lamp_and_counts_on_laser(
    mode: StationMode, rhythm: Blink, problem: Problem
) -> None:
    # Corrected (LAMP-4). This test used to say a problem changes nothing in ARMED or PREVIEW.
    # The contract's problem row asks for N flashes on LASER whenever status.problem is set,
    # and LASER is dark in both live rows, so it can carry the count while the job's lamp
    # keeps saying "pedal live". Only status.problem counts here, not a stale outcome.
    flashes = {
        Problem.PEDAL: 1,
        Problem.LASER_LINK: 2,
        Problem.JOB_INTERRUPTED: 3,
        Problem.NEEDS_CALIBRATION: 4,
        Problem.NOT_COMMISSIONED: 5,
        Problem.STATION_ERROR: 6,
    }[problem]
    st = status(mode, job=job("black"), problem=problem)
    assert lamps(st) == LampFrame(black=rhythm, laser_count=flashes, beep="long")


def test_a_stale_interrupted_outcome_does_not_flash_while_the_pedal_is_live() -> None:
    st = status(StationMode.ARMED, job=job(), last_outcome=Outcome.INTERRUPTED)
    assert lamps(st) == LampFrame(gold=SLOW, beep="short")


# ------------------------------------------------------------------------- the job's lamp


@pytest.mark.parametrize("material", ["unobtainium", "blue"])
def test_unknown_job_lamp_lights_both_job_lamps(material: str) -> None:
    st = status(StationMode.LASER_OFF, job=job(material))
    assert lamps(st) == LampFrame(gold=ON, black=ON, ok=HEARTBEAT)


def test_unknown_job_lamp_blinks_both_when_armed() -> None:
    st = status(StationMode.ARMED, job=job("unobtainium"))
    assert lamps(st) == LampFrame(gold=SLOW, black=SLOW, beep="short")


def test_live_mode_without_a_job_lights_both_job_lamps() -> None:
    assert lamps(status(StationMode.PREVIEW)) == LampFrame(gold=FAST, black=FAST)


# ------------------------------------------------------------- properties over every state

ACTING = {
    "job waiting, laser off": status(StationMode.LASER_OFF, job=job()),
    "job waiting, laser on": status(StationMode.NOT_ARMED, job=job()),
    "armed": status(StationMode.ARMED, job=job()),
    "preview": status(StationMode.PREVIEW, job=job()),
    "holding": status(StationMode.HOLDING, job=job()),
    "lift your foot": status(StationMode.RELEASING, job=job()),  # the owner's 2026-11-16 rule
    "stopped": status(StationMode.NOT_ARMED, last_outcome=Outcome.STOPPED),
    "finished": status(StationMode.NOT_ARMED, last_outcome=Outcome.DONE),  # laser off, part out
    **{
        f"problem {p.value}": status(StationMode.NOT_ARMED, problem=p)
        for p in Problem  # every problem asks him to do something
    },
}

CALM = {
    "nothing to do, laser off": status(StationMode.LASER_OFF),
    "nothing to do, laser on": status(StationMode.NOT_ARMED),
    "job waiting, laser off": status(StationMode.LASER_OFF, job=job()),
}

NO_EMISSION = {
    **CALM,
    "starting": status(StationMode.STARTING),
    "job waiting, laser on": status(StationMode.NOT_ARMED, job=job()),
    "finished": status(StationMode.NOT_ARMED, last_outcome=Outcome.DONE),
    "armed": status(StationMode.ARMED, job=job()),
    "preview": status(StationMode.PREVIEW, job=job()),
}


def blinking_lamps(frame: LampFrame) -> list[str]:
    found = [name for name in ("gold", "black", "laser", "ok") if getattr(frame, name) in BLINKING]
    if frame.laser_count > 0:
        found.append("laser")
    return found


@pytest.mark.parametrize("name", list(ACTING))
def test_every_state_that_asks_him_to_act_blinks(name: str) -> None:
    assert blinking_lamps(lamps(ACTING[name])), name


@pytest.mark.parametrize("mode", [StationMode.HOLDING, StationMode.RELEASING, StationMode.MARKING])
def test_laser_lamp_is_lit_or_blinking_when_about_to_fire_or_firing(mode: StationMode) -> None:
    frame = lamps(status(mode, job=job()))
    assert frame.laser in {ON, FAST}
    assert frame.laser_count == 0


@pytest.mark.parametrize("name", list(NO_EMISSION))
def test_laser_lamp_is_off_in_every_state_without_emission(name: str) -> None:
    frame = lamps(NO_EMISSION[name])
    assert frame.laser is OFF
    assert frame.laser_count == 0


@pytest.mark.parametrize("name", list(CALM))
def test_heartbeat_shows_in_every_calm_state(name: str) -> None:
    assert lamps(CALM[name]).ok is HEARTBEAT
    assert lamps(CALM[name], backend_silent=True).ok is HEARTBEAT2


def test_frame_is_immutable() -> None:
    frame = LampFrame()
    with pytest.raises(AttributeError):
        frame.ok = ON  # type: ignore[misc]
