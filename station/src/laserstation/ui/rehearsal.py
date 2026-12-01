"""``laserctl rehearse``: every page of the small screen that commissioning Part C meets, in
its order, each named first, with the laser off.

Since 2026-11-18 the Mini PiTFT is the station's only indicator (the owner's decision: no
lamps, no buzzer). Before the first real firing the operator stands at the front of the
machine in his goggles and reads each page from there: a card names it ("NEXT: HOLD"), then
the page shows as the station would draw it, for a few seconds. The hold and the lift run at
their real speed (the pedal's ``hold_s`` and the gate's ``release_window_s``), and at the end
the whole gesture runs twice at real speed: lifted in time, and held too long.

**It cannot reach the laser.** It draws made-up statuses with ``render_small_frame`` and puts
them on a display it is given; it sends no command, opens no journal, spool or USB device,
and imports only the standard library, ``model`` and ``ui`` (a test checks it). Nothing in
the station imports it. ``laserctl rehearse`` builds the screen, holds the station's lock
while the pages show (so it refuses while the station service runs, and the service cannot
start meanwhile), and closes the screen however the rehearsal ends.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from PIL import Image

from laserstation.model import (
    Job,
    JobState,
    MaterialProfile,
    Outcome,
    Problem,
    StationMode,
    StationStatus,
)
from laserstation.ui import display as ui
from laserstation.ui.indicator import HELD_TOO_LONG_NOTICE
from laserstation.ui.problems import PROBLEMS

FRAME_S = 0.25
"""A new frame every quarter second: the rate at which the station's screen thread draws a
live pedal, a hold and an engraving (``stationd.SCREEN_FAST_S``)."""
CARD_S = 2.0
"""How long each name card shows."""
PAGE_S = 4.0
"""How long each page shows, unless the operator asks for another time."""
LIFTED_AFTER_S = 1.0
"""In the run at real speed that engraves, the foot lifts this long into the lift page."""
WAIT_PAGE = "wait"
"""A shot's ``status`` for the WAIT page (``ui.render_wait_frame``)."""
Shown = StationStatus | str | None
"""What a frame shows: a status, ``WAIT_PAGE``, or None for a dark screen."""


@dataclass(frozen=True)
class Shot:
    """One page for a while: ``status`` as the station would show it; ``WAIT_PAGE`` is the
    WAIT page, None a dark screen."""

    status: Shown
    seconds: float | None = None
    """How long; None: the page time the operator chose."""
    runs_down: bool = False
    """``seconds_left`` runs down with the time, as the station's does."""
    fills: bool = False
    """The engraving's progress runs from 0 to 1 over the shot."""


@dataclass(frozen=True)
class Scene:
    """A name card, then its shots one after the other."""

    name: str
    where: str
    """Where commissioning Part C meets it."""
    shots: tuple[Shot, ...]


def _job(material: str, state: JobState = JobState.READY) -> Job:
    return Job(
        id="rehearsal",
        attempt=1,
        source="local",
        kind="test",
        label="REHEARSAL",
        order_ref="",
        material=material,
        artwork_sha256="0" * 64,
        state=state,
        created_at="2026-11-18T00:00:00Z",
    )


def scenes(
    materials: Mapping[str, MaterialProfile], *, hold_s: float, release_s: float
) -> list[Scene]:
    """Every page Part C meets, in the order it meets them, with the station's own sentences
    (``station.py``), then the gesture twice at real speed. The job is for the configured
    black blank (Part C's scrap), else the first blank there is."""
    blanks = sorted(name for name, p in materials.items() if p.lamp in ("gold", "black"))
    black = [name for name in blanks if materials[name].lamp == "black"]
    usual = (black or blanks or ["scrap"])[0]
    job = _job(usual)

    def status(mode: StationMode, message: str, **fields: Any) -> StationStatus:
        values: dict[str, Any] = {"job": job, "queue_length": 1, "laser_connected": True}
        values.update(fields)
        return StationStatus(mode=mode, message=message, **values)

    nothing = status(
        StationMode.LASER_OFF,
        "Nothing to engrave.",
        job=None,
        queue_length=0,
        laser_connected=False,
    )
    armed = status(StationMode.ARMED, "Tap the pedal to show the red outline.", seconds_left=240.0)
    red_box = status(
        StationMode.PREVIEW,
        f"Hold {hold_s:g} s, then lift to engrave; tap to stop the red dot.",
        seconds_left=60.0,
    )
    hold = status(StationMode.HOLDING, f"Keep holding: {math.ceil(hold_s)} s", seconds_left=hold_s)
    lift = status(StationMode.RELEASING, "Lift your foot to engrave.", seconds_left=release_s)
    engraving = status(
        StationMode.MARKING,
        "Engraving: press the pedal only to stop it.",
        progress=0.0,
        seconds_left=5.0,
    )
    done = status(
        StationMode.NOT_ARMED,
        "Done. Switch the laser off and take the part out.",
        last_outcome=Outcome.DONE,
    )
    held_too_long = status(
        StationMode.PREVIEW,
        HELD_TOO_LONG_NOTICE,
        seconds_left=55.0,
        notice=HELD_TOO_LONG_NOTICE,
    )

    def page(name: str, where: str, shown: StationStatus | None, **how: Any) -> Scene:
        return Scene(name, where, (Shot(shown, **how),))

    out = [
        page(
            "Starting",
            "C1, and after any restart",
            status(StationMode.STARTING, "The station is starting.", job=None),
        ),
        page("No job, laser off", "C1: laser off, nothing waiting", nothing),
        page(
            "Preparing",
            "C2: the job is being prepared",
            status(
                StationMode.LASER_OFF,
                "A job is being prepared.",
                job=_job(usual, JobState.QUEUED),
                laser_connected=False,
            ),
        ),
    ]
    for name in blanks:
        profile = materials[name]
        out.append(
            page(
                f"Load {profile.lamp}",
                "C2, and before every firing",
                status(
                    StationMode.LASER_OFF,
                    f"Load a {profile.display_name} blank, then switch the laser on.",
                    job=_job(name),
                    laser_connected=False,
                ),
            )
        )
    out += [
        page(
            "Pedal live, warming up",
            "C3, C11: the first minute",
            status(
                StationMode.ARMED,
                "Warming up: wait 41 s, then tap.",
                seconds_left=240.0,
                warming_up=True,
            ),
            runs_down=True,
        ),
        page("Pedal live", "C3, C4, every firing", armed, runs_down=True),
        page("Red box on", "C3, C4, C11: after a tap", red_box, runs_down=True),
        page(
            "Pedal dead",
            "C3, C7, C10: laser off and on",
            status(StationMode.NOT_ARMED, "Switch the laser off and on to arm the waiting job."),
        ),
        page(
            "Pedal ignored",
            "Foot on the pedal at switch-on",
            status(
                StationMode.ARMED,
                "The pedal was held down when the job was armed: take your foot off the pedal, "
                "then switch the laser off and on.",
                seconds_left=240.0,
                pedal_ignored=True,
            ),
        ),
        page(
            "Not engraved",
            "C4 answer B: a hold too soon",
            status(
                StationMode.PREVIEW,
                "Not yet: the laser is warming up, so let go and hold again after the wait.",
                seconds_left=55.0,
                notice="Not yet: the laser is warming up, so let go and hold again after the wait.",
            ),
        ),
        page("Hold", "C4, every firing: keep holding", hold, seconds=hold_s, runs_down=True),
        page(
            "Lift to engrave",
            "C4, every firing: lift now",
            lift,
            seconds=release_s,  # the window, never a lift page with its bar run out
            runs_down=True,
        ),
        page("Engraving", "C4, every firing", engraving, fills=True),
        page("Done", "C4, C5, C10, C13", done),
        page("Held too long", "C4 answer B: nothing fired", held_too_long),
        page("Wait", "The station is late: foot still", WAIT_PAGE),
        page(
            "Stopped",
            "C7: stopped with the pedal",
            status(
                StationMode.NOT_ARMED,
                "Stopped with the pedal. Switch the laser off; the blank is scrap.",
                last_outcome=Outcome.STOPPED,
            ),
        ),
        page(
            "Problem 2",
            "Contact with the laser lost",
            status(
                StationMode.FAULT,
                PROBLEMS[Problem.LASER_LINK].sentence,
                problem=Problem.LASER_LINK,
            ),
        ),
        page("Screen dark", "C9: the program dies", None),
        page(
            "Problem 3",
            "C9, C9b: a job did not finish",
            status(
                StationMode.NOT_ARMED,
                "The engraving did not finish. Switch the laser off and look at the blank.",
                problem=Problem.JOB_INTERRUPTED,
                last_outcome=Outcome.INTERRUPTED,
            ),
        ),
        page(
            "Problem 1",
            "A foot held down 10 s",
            status(StationMode.FAULT, PROBLEMS[Problem.PEDAL].sentence, problem=Problem.PEDAL),
        ),
        page(
            "No job, laser on",
            "Laser on, nothing waiting",
            status(
                StationMode.NOT_ARMED,
                "Nothing to engrave. Switch the laser off.",
                job=None,
                queue_length=0,
            ),
        ),
        Scene(
            "Real speed: lift in time",
            "Tap, hold, lift: it engraves",
            (
                Shot(red_box, seconds=3.0, runs_down=True),
                Shot(hold, seconds=hold_s, runs_down=True),
                Shot(lift, seconds=min(LIFTED_AFTER_S, release_s), runs_down=True),
                Shot(engraving, seconds=5.0, fills=True),
                Shot(done, seconds=3.0),
            ),
        ),
        Scene(
            "Real speed: held too long",
            "Foot kept down: nothing fires",
            (
                Shot(red_box, seconds=3.0, runs_down=True),
                Shot(hold, seconds=hold_s, runs_down=True),
                Shot(lift, seconds=release_s, runs_down=True),
                Shot(held_too_long, seconds=4.0),
            ),
        ),
    ]
    return out


def timeline(
    scene: Scene, *, page_s: float = PAGE_S, frame_s: float = FRAME_S
) -> tuple[list[tuple[float, Shown]], float]:
    """Every frame of a scene's shots: (seconds from the first shot's start, what it shows),
    one each ``frame_s``; and the scene's length. Static pages are sent again each frame too,
    so the panel never takes the rehearsal for a stopped feeder."""
    frames: list[tuple[float, Shown]] = []
    start = 0.0
    for shot in scene.shots:
        length = page_s if shot.seconds is None else shot.seconds
        steps = max(1, math.ceil(round(length / frame_s, 6)))
        for step in range(steps):
            t = step * frame_s
            frames.append((start + t, _at(shot, t, length)))
        start += length
    return frames, start


def _at(shot: Shot, t: float, length: float) -> Shown:
    """The shot's status ``t`` seconds into it."""
    status = shot.status
    if status is None or isinstance(status, str):
        return status
    if shot.runs_down and status.seconds_left is not None:
        status = replace(status, seconds_left=max(0.0, status.seconds_left - t))
    if shot.fills:
        progress = min(1.0, t / length) if length > 0 else 1.0
        status = replace(status, progress=progress, seconds_left=max(0.0, length - t))
    return status


def rehearse(
    display: Any,
    materials: Mapping[str, MaterialProfile],
    *,
    hold_s: float,
    release_s: float,
    page_s: float = PAGE_S,
    out: Callable[[str], None],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    between: Callable[[], None] = lambda: None,
) -> int:
    """Show every scene on ``display``, each after its name card, and say each one's name in
    ``out``. Returns how many scenes were shown. ``between`` runs before each scene and may
    raise to stop the rehearsal (``laserctl`` checks there that the station service has not
    been started). The caller closes the display; nothing here leaves it lit on purpose, and
    a Ctrl-C goes straight through."""
    size = getattr(display, "size", ui.LANDSCAPE_SIZE)
    stay_lit = getattr(display, "stay_lit", None)
    if stay_lit is not None:
        stay_lit(True)  # he is reading it, from the front of the machine

    def wait_until(deadline: float) -> None:
        left = deadline - clock()
        if left > 0:
            sleep(left)

    def picture(status: Shown) -> Any:
        if status is None:
            return Image.new("RGB", size, ui.BLACK)
        if isinstance(status, str):
            return ui.render_wait_frame(size)
        return ui.render_small_frame(
            status, "now", size=size, materials=materials, hold_s=hold_s, release_s=release_s
        )

    every = scenes(materials, hold_s=hold_s, release_s=release_s)
    for number, scene in enumerate(every, 1):
        between()
        out(f"{number}/{len(every)} {scene.name} ({scene.where})")
        begin = clock()
        display.show(ui.render_rehearsal_card(scene.name, scene.where, number, len(every), size))
        wait_until(begin + CARD_S)
        frames, length = timeline(scene, page_s=page_s)
        begin = clock()
        for at, status in frames:
            wait_until(begin + at)
            display.show(picture(status))
        wait_until(begin + length)
    return len(every)
