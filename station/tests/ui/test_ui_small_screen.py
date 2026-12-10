"""The Mini PiTFT's pictures: ``render_small_frame``'s five pages, the job's picture and the
test pattern.

Every page is drawn for every situation and problem, in landscape (240 x 135, the station's
choice) and portrait (135 x 240), and checked: nothing outside the canvas, every font at
least 18 px (capitals 12.6 px tall), and in landscape the main instruction's capitals at
least 24 px tall. The pictures a person should look at are written to ``docs/ui-preview`` as
``pitft-*.png`` when the tests run from the repository (not from a release on the Pi).
"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path

import pytest
from PIL import Image, ImageChops

from laserstation.geometry.transform import FaceToField
from laserstation.model import (
    CompiledPlan,
    JigCalibration,
    Job,
    JobState,
    LaserParams,
    MarkPath,
    MaterialProfile,
    Outcome,
    PlanPass,
    Problem,
    StationMode,
    StationStatus,
)
from laserstation.ui import display as display_module
from laserstation.ui.display import (
    BOLD,
    GESTURES,
    PAGES,
    SMALL_INSTRUCTION_MIN_CAP_PX,
    SMALL_TEXT_MIN_PX,
    AboutStation,
    button_places,
    render_engraving_picture,
    render_small_frame,
    render_test_pattern,
    small_instruction,
    small_instruction_font,
    small_status_line,
)
from laserstation.ui.indicator import Situation, situation_for
from laserstation.ui.network import NetworkInfo
from laserstation.ui.problems import PROBLEMS

PREVIEWS = Path(__file__).resolve().parents[3] / "docs" / "ui-preview"
LANDSCAPE, PORTRAIT = (240, 135), (135, 240)
WHITE, BLACK = (255, 255, 255), (0, 0, 0)


def profile(name: str, lamp: str, display_name: str) -> MaterialProfile:
    return MaterialProfile(name, display_name, lamp, (1.0, 0.6, 0.0), True, ())


MATERIALS = {
    "gold": profile("gold", "gold", "Gold anodized"),
    "black": profile("black", "black", "Black anodized"),
}
JIG = JigCalibration()


def job(
    material: str = "gold",
    label: str = "NESS",
    order_ref: str = "#1042",
    state: JobState = JobState.READY,
) -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label=label,
        order_ref=order_ref,
        material=material,
        artwork_sha256="0" * 64,
        state=state,
        created_at="2026-11-16T12:00:00Z",
    )


def st(mode: StationMode, message: str, **kwargs: object) -> StationStatus:
    base: dict[str, object] = {"queue_length": 1, "laser_connected": True}
    base.update(kwargs)
    return StationStatus(mode=mode, message=message, **base)  # type: ignore[arg-type]


# The messages are the station's own sentences (station.py, ``_message``).
SITUATIONS: dict[str, StationStatus] = {
    "starting": st(
        StationMode.STARTING, "The station is starting.", queue_length=0, laser_connected=False
    ),
    "nothing-to-do": st(
        StationMode.LASER_OFF, "Nothing to engrave.", queue_length=0, laser_connected=False
    ),
    "job-preparing": st(
        StationMode.LASER_OFF,
        "A job is being prepared.",
        job=job(state=JobState.QUEUED),
        laser_connected=False,
    ),
    "job-waiting-laser-off": st(
        StationMode.LASER_OFF,
        "Load a Gold anodized blank, then switch the laser on.",
        job=job(),
        laser_connected=False,
    ),
    "job-waiting-black": st(
        StationMode.LASER_OFF,
        "Load a Black anodized blank, then switch the laser on.",
        job=job("black"),
        laser_connected=False,
    ),
    "job-waiting-unknown-blank": st(
        StationMode.LASER_OFF,
        "Load a blue blank, then switch the laser on.",
        job=job("blue"),
        laser_connected=False,
    ),
    "job-waiting-pedal-dead": st(
        StationMode.NOT_ARMED, "Switch the laser off and on to arm the waiting job.", job=job()
    ),
    "armed": st(
        StationMode.ARMED, "Tap the pedal to show the red outline.", job=job(), seconds_left=240.0
    ),
    "armed-warming-up": st(
        StationMode.ARMED,
        "Warming up: wait 41 s, then tap.",
        job=job("black"),
        seconds_left=240.0,
        warming_up=True,
    ),
    "armed-with-a-problem": st(
        StationMode.ARMED,
        "Tap the pedal to show the red outline.",
        job=job(),
        seconds_left=200.0,
        problem=Problem.NEEDS_CALIBRATION,
    ),
    # The station's sentences since the owner's decision of 2026-11-16: the laser fires on
    # the release after a completed hold.
    "red-dot": st(
        StationMode.PREVIEW,
        "Hold 2 s, then lift to engrave; tap to stop the red dot.",
        job=job(),
        seconds_left=50.0,
    ),
    "holding": st(
        StationMode.HOLDING,
        "Keep holding: 2 s",
        job=job(),
        seconds_left=1.2,
    ),
    "lift-to-engrave": st(
        StationMode.RELEASING,
        "Lift your foot to engrave.",
        job=job(),
        seconds_left=2.4,
    ),
    "engraving": st(
        StationMode.MARKING,
        "Engraving: press the pedal only to stop it.",
        job=job(),
        progress=0.4,
        seconds_left=31.0,
    ),
    "red-dot-held-too-long": st(
        StationMode.PREVIEW,
        "Held too long: lift, then hold again.",
        job=job(),
        seconds_left=50.0,
        notice="Held too long: lift, then hold again.",
    ),
    "done": st(
        StationMode.NOT_ARMED,
        "Done. Switch the laser off and take the part out.",
        job=job(),
        last_outcome=Outcome.DONE,
    ),
    "stopped": st(
        StationMode.NOT_ARMED,
        "Stopped with the pedal. Switch the laser off; the blank is scrap.",
        job=job(),
        last_outcome=Outcome.STOPPED,
    ),
    "nothing-laser-on": st(
        StationMode.NOT_ARMED, "Nothing to engrave. Switch the laser off.", queue_length=0
    ),
    "job-preparing-laser-on": st(
        StationMode.NOT_ARMED,
        "Nothing to engrave. Switch the laser off.",
        job=job(state=JobState.QUEUED),
    ),
    "armed-pedal-held-at-arming": st(
        StationMode.ARMED,
        "The pedal was held down when the job was armed: take your foot off the pedal, then "
        "switch the laser off and on.",
        job=job(),
        seconds_left=240.0,
        pedal_ignored=True,
    ),
    "armed-pedal-held-with-a-problem": st(
        StationMode.ARMED,
        "The pedal was held down when the job was armed: take your foot off the pedal, then "
        "switch the laser off and on.",
        job=job(),
        seconds_left=240.0,
        warming_up=True,
        pedal_ignored=True,
        problem=Problem.STATION_ERROR,
    ),
    "red-dot-pedal-read-slowly": st(
        StationMode.PREVIEW,
        "The pedal cannot be read reliably right now: switch the laser off and on, and if this "
        "comes back, the station needs checking.",
        job=job(),
        seconds_left=50.0,
        pedal_read_slowly=True,
    ),
    "red-dot-not-engraved": st(
        StationMode.PREVIEW,
        "Too soon: let go, wait 1 s with the red outline on, then hold again.",
        job=job(),
        seconds_left=50.0,
        notice="Too soon: let go, wait 1 s with the red outline on, then hold again.",
    ),
    **{
        f"problem-{PROBLEMS[p].flashes}-{p.value.replace('_', '-')}": st(
            StationMode.NOT_ARMED, PROBLEMS[p].sentence, job=job(), problem=p
        )
        for p in Problem
    },
}
ABOUT = AboutStation(station_id="garage", release="20261116-155003-afb1f8497c", mode="simulated")


def thumbnail() -> Image.Image:
    return render_engraving_picture(plan_with([[(20.0, 20.0), (60.0, 20.0), (60.0, 40.0)]]), JIG)


def plan_with(face_paths: list[list[tuple[float, float]]], jig: JigCalibration = JIG) -> object:
    to_field = FaceToField(jig)
    paths = tuple(MarkPath(points=to_field.points(points)) for points in face_paths)
    return CompiledPlan(
        job_id="j1",
        attempt=1,
        material="gold",
        passes=(PlanPass("fill", LaserParams(50.0, 1000.0, 45.0), paths),),
        preview=((0.0, 0.0), (1.0, 0.0), (1.0, 1.0)),
        bounds_mm=(0.0, 0.0, 1.0, 1.0),
        mark_length_mm=1.0,
        jump_length_mm=1.0,
        est_seconds=1.0,
        digest="0" * 64,
    )


def draw(name: str, page: str, size: tuple[int, int] = LANDSCAPE, **kwargs: object) -> Image.Image:
    options: dict[str, object] = {
        "size": size,
        "materials": MATERIALS,
        "thumbnail": thumbnail(),
        "about": ABOUT,
    }
    options.update(kwargs)
    return render_small_frame(SITUATIONS[name], page, **options)  # type: ignore[arg-type]


def save(image: Image.Image, name: str) -> None:
    if PREVIEWS.is_dir():
        image.save(PREVIEWS / f"pitft-{name}.png")


def inside(frame: Image.Image) -> bool:
    """Nothing reaches the outer pixel ring: Pillow would clip what lies outside silently."""
    w, h = frame.size
    inner = Image.new("RGB", frame.size, BLACK)
    inner.paste(frame.crop((1, 1, w - 1, h - 1)), (1, 1))
    return ImageChops.difference(frame, inner).getbbox() is None


@pytest.fixture
def font_sizes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every font size the small screen asks for."""
    sizes: list[int] = []
    real = display_module._font

    def recording(path: Path, size: int) -> object:
        sizes.append(size)
        return real(path, size)

    monkeypatch.setattr(display_module, "_font", recording)
    return sizes


# ---------------------------------------------------------------------------- every page


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT], ids=["landscape", "portrait"])
@pytest.mark.parametrize("page", PAGES)
@pytest.mark.parametrize("name", list(SITUATIONS))
def test_every_page_in_every_situation_stays_on_the_canvas_with_readable_text(
    name: str, page: str, size: tuple[int, int], font_sizes: list[int]
) -> None:
    frame = draw(name, page, size)
    assert frame.mode == "RGB"
    assert frame.size == size
    assert inside(frame), (name, page, size)
    assert font_sizes, "no text at all"
    assert min(font_sizes) >= SMALL_TEXT_MIN_PX, (name, page, min(font_sizes))


def test_the_smallest_text_has_capitals_at_least_12_px_tall() -> None:
    _left, top, _right, bottom = display_module._font(BOLD, SMALL_TEXT_MIN_PX).getbbox("H")
    assert bottom - top >= 12


@pytest.mark.parametrize("name", list(SITUATIONS))
def test_the_main_instruction_has_capitals_at_least_24_px_tall_in_landscape(name: str) -> None:
    status = SITUATIONS[name]
    font, lines = small_instruction_font(status, MATERIALS, LANDSCAPE)
    _l, top, _r, bottom = font.getbbox("H")
    assert bottom - top >= SMALL_INSTRUCTION_MIN_CAP_PX >= 24, (name, font.size, lines)
    assert 1 <= len(lines) <= 2, lines


def test_the_measured_instruction_is_as_tall_as_its_font_says() -> None:
    # Corrected 2026-11-18: this measured "ENGRAVING", black on a yellow band. Since then the
    # engraving is white on black between hazard stripes, and the black capitals on yellow
    # are the lift's: "LIFT", between its arrows (left out by keeping to the middle).
    frame = draw("lift-to-engrave", "now")
    w, h = frame.size
    rows = [
        y
        for y in range(h // 2 + 20)
        if any(frame.getpixel((x, y)) == BLACK for x in range(w // 4, 3 * w // 4))
    ]
    runs: list[int] = []
    start = previous = rows[0]
    for y in rows[1:]:
        if y != previous + 1:
            runs.append(previous - start + 1)
            start = y
        previous = y
    runs.append(previous - start + 1)
    assert max(runs) >= 24


@pytest.mark.parametrize("name", list(SITUATIONS))
def test_the_main_instruction_is_short_and_from_the_station(name: str) -> None:
    status = SITUATIONS[name]
    text = small_instruction(status, MATERIALS)
    assert text == text.upper()
    assert 1 <= len(text) <= 20
    if situation_for(status) is Situation.PROBLEM:
        assert text.startswith("PROBLEM ")


def test_the_instruction_names_the_blank_to_load() -> None:
    # Since 2026-11-18 the blank's name is the headline, on a tile in its colour, and "BLANK,
    # THEN LASER ON" is the line under it (it was "LOAD GOLD BLANK" in one).
    assert small_instruction(SITUATIONS["job-waiting-laser-off"], MATERIALS) == "LOAD GOLD"
    assert small_instruction(SITUATIONS["job-waiting-black"], MATERIALS) == "LOAD BLACK"
    assert small_instruction(SITUATIONS["job-waiting-unknown-blank"], MATERIALS) == "LOAD BLANK"
    assert small_instruction(SITUATIONS["job-preparing"], MATERIALS) == "PREPARING"
    assert small_status_line(SITUATIONS["job-waiting-black"])[0] == "BLANK, THEN LASER ON"


def test_a_gold_and_a_black_blank_look_unlike_at_a_glance() -> None:
    """Which blank to load is the tile's own brightness as well as its word."""
    gold, black = draw("job-waiting-laser-off", "now"), draw("job-waiting-black", "now")
    assert apart(gold, black) >= 40


def test_a_pedal_ignored_since_arming_says_so_and_what_to_do() -> None:
    """Taps do nothing until the laser is switched off and on: the screen must not say "TAP:
    RED BOX" and "PEDAL LIVE" then."""
    status = SITUATIONS["armed-pedal-held-at-arming"]
    assert small_instruction(status, MATERIALS) == "LASER OFF AND ON"
    parts = small_status_line(status)
    assert "PEDAL IGNORED" in parts
    assert "FOOT OFF" in parts
    assert "PEDAL LIVE" not in parts
    assert not any("TAP" in part for part in parts)


def test_a_pedal_read_too_slowly_says_so_and_what_to_do() -> None:
    status = SITUATIONS["red-dot-pedal-read-slowly"]
    assert small_instruction(status, MATERIALS) == "LASER OFF AND ON"
    assert "PEDAL READ SLOWLY" in small_status_line(status)


def test_a_hold_that_did_not_engrave_says_so_for_its_seconds() -> None:
    # Words changed 2026-11-18: the headline names the state ("RED BOX ON", "HOLD"), and the
    # station's "red box" replaces "red dot", whose pointer is always on (B9).
    status = SITUATIONS["red-dot-not-engraved"]
    assert small_instruction(status, MATERIALS) == "NOT ENGRAVED"
    assert "RED BOX ON" in small_status_line(status)
    after = st(StationMode.PREVIEW, "Hold the pedal for 2 s to engrave.", job=job())
    assert small_instruction(after, MATERIALS) == "RED BOX ON"
    assert small_status_line(after)[0] == "HOLD, THEN LIFT"
    # Holding again: the notice is over, whatever the status still carries.
    holding = st(StationMode.HOLDING, "Keep holding.", job=job(), notice="Too soon.")
    assert small_instruction(holding, MATERIALS) == "HOLD"


def test_a_hold_kept_past_the_release_window_says_held_too_long() -> None:
    """The owner's decision of 2026-11-16: a foot kept down past the release window engraves
    nothing; the screen says so while the station keeps the notice."""
    status = SITUATIONS["red-dot-held-too-long"]
    assert small_instruction(status, MATERIALS) == "HELD TOO LONG"
    assert "RED BOX ON" in small_status_line(status)


def test_the_hold_done_asks_to_lift_the_foot() -> None:
    # Since 2026-11-18 "LIFT" alone is the headline, as large as the page allows, and "TO
    # ENGRAVE" the line under it; they read "LIFT TO ENGRAVE".
    status = SITUATIONS["lift-to-engrave"]
    assert situation_for(status) is Situation.RELEASING
    assert small_instruction(status, MATERIALS) == "LIFT"
    assert small_status_line(status)[0] == "TO ENGRAVE"
    font, lines = small_instruction_font(status, MATERIALS, LANDSCAPE)
    _l, top, _r, bottom = font.getbbox("H")
    assert lines == ["LIFT"]
    assert bottom - top >= 40  # 4 mm; the hold's "HOLD" is smaller


# ------------------------------------------------- the looks, as goggles leave them


def glance(frame: Image.Image) -> Image.Image:
    """What is left of a page at a glance through tinted goggles: grey (no colour), in
    blocks of 10 x 10 pixels (1 mm on the panel)."""
    w, h = frame.size
    return frame.convert("L").resize((w // 10, h // 10), Image.Resampling.BOX)


def apart(a: Image.Image, b: Image.Image) -> float:
    """How far apart two pages are at a glance: the mean difference of their glances, 0 to
    255. The pages of 2026-11-17 were 24 apart between holding and lifting, and 17 between
    the live pedal and the red box."""
    diff = ImageChops.difference(glance(a), glance(b))
    return sum(diff.getdata()) / (diff.width * diff.height)


def hold_at(left: float, **kwargs: object) -> StationStatus:
    return st(StationMode.HOLDING, "Keep holding: 2 s", job=job(), seconds_left=left, **kwargs)


HOLD_PHASES = (2.0, 1.76, 1.5, 1.24, 1.0, 0.76, 0.5, 0.24, 0.01, 0.0)


def draw_status(status: StationStatus, size: tuple[int, int] = LANDSCAPE) -> Image.Image:
    return render_small_frame(status, "now", size=size, materials=MATERIALS, about=ABOUT)


@pytest.mark.parametrize(
    ("first", "second", "least"),
    [
        ("armed", "red-dot", 20),
        ("armed", "job-waiting-pedal-dead", 20),
        ("red-dot", "holding", 20),
        ("holding", "lift-to-engrave", 60),
        ("lift-to-engrave", "engraving", 60),
        ("red-dot-held-too-long", "lift-to-engrave", 60),
        ("holding", "engraving", 20),
        ("engraving", "done", 20),
        ("engraving", "stopped", 20),
        ("done", "stopped", 20),
        ("red-dot", "red-dot-held-too-long", 20),
        ("nothing-to-do", "job-waiting-laser-off", 20),
    ],
)
def test_pages_that_follow_each_other_are_told_apart_in_grey_at_a_glance(
    first: str, second: str, least: float
) -> None:
    """Goggles tint every colour, so a page is told from the one before and after it by where
    its light is, not by its colour; and the moment to lift, from holding and from
    engraving, by far the most."""
    assert apart(draw(first, "now"), draw(second, "now")) >= least


def test_the_lift_is_a_change_of_kind_from_every_moment_of_the_hold() -> None:
    lift = draw("lift-to-engrave", "now")
    for left in HOLD_PHASES:
        assert apart(draw_status(hold_at(left)), lift) >= 60, left


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT], ids=["landscape", "portrait"])
def test_the_wait_page_stays_on_the_canvas_and_never_says_lift(
    size: tuple[int, int], font_sizes: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Added 2026-11-18, after review: the page while the screen cannot say what lifting the
    foot would do. Its words fit the back-out rule whether the foot is up or down."""
    drawn: list[str] = []
    real = display_module._draw_lines

    def recording(draw: object, lines: list[str], *args: object, **kwargs: object) -> int:
        drawn.extend(lines)
        return real(draw, lines, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(display_module, "_draw_lines", recording)
    frame = display_module.render_wait_frame(size)
    assert frame.size == size
    assert inside(frame)
    assert min(font_sizes) >= SMALL_TEXT_MIN_PX
    text = " ".join(drawn)
    assert "WAIT" in text
    assert "DON'T MOVE" in text
    assert "LASER OFF" in text
    assert "LIFT" not in text


def test_the_wait_page_is_told_from_the_hold_and_the_lift_at_a_glance() -> None:
    wait = display_module.render_wait_frame(LANDSCAPE)
    assert apart(wait, draw("lift-to-engrave", "now")) >= 60
    assert apart(wait, draw("engraving", "now")) >= 20
    for left in HOLD_PHASES:
        assert apart(wait, draw_status(hold_at(left))) >= 20, left


def test_the_lift_lights_the_whole_screen_and_the_hold_never_does() -> None:
    def lit(frame: Image.Image) -> float:
        grey = frame.convert("L")
        return sum(1 for value in grey.getdata() if value > 128) / (frame.width * frame.height)

    assert lit(draw("lift-to-engrave", "now")) > 0.75
    for left in HOLD_PHASES:
        assert lit(draw_status(hold_at(left))) < 0.5, left


@pytest.mark.parametrize("hold_s", [2.0, 1.0, 3.5])
def test_the_hold_counts_down_and_fills_its_cells_but_never_all_of_them(hold_s: float) -> None:
    """Its rhythm: one cell more every eighth of the hold (a quarter second at 2 s, the
    screen's rate while the pedal is live) and the whole seconds left as a large figure. All
    the cells filled would look like the hold is done before it is: the lift page says that.
    """
    counts, cells = [], []
    for step in range(81):
        status = hold_at(hold_s * (1 - step / 80))
        counts.append(display_module.hold_count(status, hold_s))
        cells.append(display_module.hold_cells(status, hold_s))
    assert cells == sorted(cells)
    assert cells[0] == 0
    assert max(cells) == display_module.HOLD_CELLS - 1
    assert len(set(cells)) == display_module.HOLD_CELLS
    assert counts == sorted(counts, reverse=True)
    assert counts[0] == math.ceil(hold_s)
    assert counts[-1] == 1


def test_the_holds_cells_and_figure_change_on_the_page() -> None:
    frames = [draw_status(hold_at(left)) for left in (2.0, 1.5, 1.0, 0.5, 0.1)]
    for index, frame in enumerate(frames):
        for other in frames[index + 1 :]:
            assert ImageChops.difference(frame, other).getbbox() is not None


@pytest.mark.parametrize("name", ["holding", "lift-to-engrave", "armed", "red-dot"])
def test_nothing_on_the_small_screen_flashes(name: str) -> None:
    """Corrected 2026-11-18. The hold's band used to flash; in its lit half it was the lift
    page without the arrows, so the moment to lift could be missed by half a second. The
    hold's rhythm is now its count and its cells, and no page depends on the blink phase."""
    on = draw(name, "now", blink_on=True)
    off = draw(name, "now", blink_on=False)
    assert ImageChops.difference(on, off).getbbox() is None


@pytest.mark.parametrize(
    ("name", "look"),
    [
        ("armed", display_module.Look.LIVE),
        ("armed-pedal-held-at-arming", display_module.Look.LIVE),
        ("armed-pedal-held-with-a-problem", display_module.Look.LIVE),
        ("armed-with-a-problem", display_module.Look.LIVE),
        ("red-dot", display_module.Look.RED_BOX),
        ("red-dot-held-too-long", display_module.Look.RED_BOX),
        ("red-dot-pedal-read-slowly", display_module.Look.RED_BOX),
        ("holding", display_module.Look.HOLD),
        ("lift-to-engrave", display_module.Look.LIFT),
        ("engraving", display_module.Look.FIRING),
        ("job-waiting-pedal-dead", display_module.Look.DEAD),
        ("nothing-laser-on", display_module.Look.DEAD),
        ("job-preparing-laser-on", display_module.Look.DEAD),
        ("job-waiting-laser-off", display_module.Look.BLANK),
        ("job-preparing", display_module.Look.CALM),
        ("nothing-to-do", display_module.Look.CALM),
        ("done", display_module.Look.DONE),
        ("stopped", display_module.Look.STOPPED),
        ("problem-1-pedal", display_module.Look.PROBLEM),
    ],
)
def test_the_look_follows_the_mode_never_the_words(name: str, look: object) -> None:
    """A live pedal always looks live, also while its words say "LASER OFF AND ON" or "HELD
    TOO LONG", or a problem shows beside it."""
    assert display_module.small_look(SITUATIONS[name]) is look


def test_every_situation_has_a_look_of_its_own() -> None:
    """Only "starting" and "nothing to do" share one: the calm page, words alone."""
    looks = display_module.SMALL_LOOK
    assert set(looks) == set(Situation)
    calm = {Situation.STARTING, Situation.NOTHING_TO_DO}
    others = [look for situation, look in looks.items() if situation not in calm]
    assert len(set(others)) == len(others)
    assert display_module.Look.CALM not in others
    assert {looks[situation] for situation in calm} == {display_module.Look.CALM}


def test_the_live_pedal_s_bars_stand_on_every_live_page() -> None:
    """The bars down each side are what "pedal live" looks like: on the live pedal, the red
    box and the hold, and on no page where the pedal is dead."""
    bar = display_module.ORANGE
    for name, status in SITUATIONS.items():
        frame = draw(name, "now")
        w, h = frame.size
        side = [frame.getpixel((x, h // 2)) for x in (3, w - 4)]
        live = display_module.small_look(status) in (
            display_module.Look.LIVE,
            display_module.Look.RED_BOX,
            display_module.Look.HOLD,
        )
        assert (side == [bar, bar]) == live, name


def _band_sides(frame: Image.Image) -> Image.Image:
    """The instruction band's two ends, in grey: where the lift arrows stand."""
    w, h = frame.size
    grey = frame.convert("L")
    left = grey.crop((0, 0, w // 6, h // 2))
    right = grey.crop((w - w // 6, 0, w, h // 2))
    both = Image.new("L", (2 * left.width, left.height))
    both.paste(left, (0, 0))
    both.paste(right, (left.width, 0))
    return both


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT], ids=["landscape", "portrait"])
def test_lift_is_told_from_holding_and_engraving_by_shape_not_colour(
    size: tuple[int, int],
) -> None:
    """An up arrow at each end of the instruction, where no other situation draws anything,
    compared in grey so that no colour can carry the difference. The hold's band flashes and
    the lift's does not; the engraving has neither arrows nor a countdown."""
    lift = _band_sides(draw("lift-to-engrave", "now", size))
    for other, blink_on in (("holding", True), ("holding", False), ("engraving", True)):
        frame = _band_sides(draw(other, "now", size, blink_on=blink_on))
        assert ImageChops.difference(lift, frame).getbbox() is not None, (other, blink_on)
    steady = draw("lift-to-engrave", "now", size, blink_on=False)
    assert ImageChops.difference(draw("lift-to-engrave", "now", size), steady).getbbox() is None


def test_a_job_still_being_prepared_with_the_laser_on_says_preparing() -> None:
    """Switching the laser off and on then would not arm it: the job is not ready."""
    status = SITUATIONS["job-preparing-laser-on"]
    assert small_instruction(status, MATERIALS) == "PREPARING"
    assert "PEDAL DEAD" in small_status_line(status)


def _every_live_or_calm_status() -> list[StationStatus]:
    """Every combination of what the status line must show, outside the problem page."""
    out = []
    modes = (
        StationMode.LASER_OFF,
        StationMode.NOT_ARMED,
        StationMode.ARMED,
        StationMode.PREVIEW,
        StationMode.HOLDING,
        StationMode.RELEASING,  # the owner's decision of 2026-11-16
        StationMode.MARKING,
    )
    flags = (
        {},
        {"warming_up": True},
        {"pedal_ignored": True},
        {"pedal_read_slowly": True},
        {"notice": "Too soon."},
        {"warming_up": True, "pedal_ignored": True, "pedal_read_slowly": True},
    )
    for mode in modes:
        for flag in flags:
            for problem in (None, *Problem):
                for outcome in (None, Outcome.DONE, Outcome.STOPPED):
                    status = st(
                        mode,
                        "A sentence.",
                        job=job(),
                        problem=problem,
                        last_outcome=outcome,
                        progress=0.5 if mode is StationMode.MARKING else None,
                        seconds_left=99.0,
                        **flag,  # type: ignore[arg-type]
                    )
                    if situation_for(status) is not Situation.PROBLEM:
                        out.append(status)
    return out


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT], ids=["landscape", "portrait"])
def test_everything_that_must_show_is_on_the_status_lines_at_every_size(
    size: tuple[int, int],
) -> None:
    """In portrait a problem number used to be cut while holding or engraving, where it
    shows nowhere else."""
    statuses = _every_live_or_calm_status()
    assert len(statuses) > 100
    for status in statuses:
        must, _extra = display_module._status_parts(status)
        lines = display_module._small_layout(status, size).status
        words = " ".join(lines).replace(" · ", " ")
        for part in must:
            assert part in words, (status, size, lines)
        assert not any("…" in line for line in lines), lines
        if size == LANDSCAPE:
            font, _lines = small_instruction_font(status, MATERIALS, size)
            _l, top, _r, bottom = font.getbbox("H")
            assert bottom - top >= SMALL_INSTRUCTION_MIN_CAP_PX, (status, font.size)
        frame = render_small_frame(status, "now", size=size, materials=MATERIALS)
        assert inside(frame), (status, size)


def test_the_about_page_names_the_backend_only_when_the_station_knows_of_it() -> None:
    """The station is not told when the fetcher last reached the backend: no line that can
    only ever say "not known"."""
    lines = display_module.about_lines(SITUATIONS["nothing-to-do"], ABOUT)
    assert lines[0] == "STATION GARAGE"
    assert not any("BACKEND" in line for line in lines)
    reached = st(
        StationMode.LASER_OFF,
        "Nothing to engrave.",
        backend_ok=True,
        last_sync_at="2026-11-16T14:02:09Z",
    )
    assert "BACKEND 11-16 14:02" in display_module.about_lines(reached, ABOUT)
    silent = st(StationMode.LASER_OFF, "Nothing to engrave.", backend_ok=False)
    assert "BACKEND NOT REACHED" in display_module.about_lines(silent, ABOUT)


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT, (480, 320)])
def test_the_fault_frame_says_so_on_the_canvas(
    size: tuple[int, int], font_sizes: list[int]
) -> None:
    frame = display_module.render_screen_fault(size)
    assert frame.size == size
    assert frame.mode == "RGB"
    assert inside(frame)
    assert min(font_sizes) >= SMALL_TEXT_MIN_PX
    assert display_module.YELLOW in set(frame.getdata())


def test_the_fault_frame_tells_the_safe_act_and_names_no_lamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrected 2026-11-18: it said "SEE THE LAMPS", and there are no lamps any more. The
    act that is safe whatever the station was doing: the laser's switch off, before the foot
    comes off a hold that may be done."""
    drawn: list[str] = []
    real = display_module._draw_lines

    def recording(draw: object, lines: list[str], *args: object, **kwargs: object) -> int:
        drawn.extend(lines)
        return real(draw, lines, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(display_module, "_draw_lines", recording)
    for size in (LANDSCAPE, PORTRAIT):
        drawn.clear()
        display_module.render_screen_fault(size)
        text = " ".join(drawn)
        assert "SCREEN FAULT" in text
        assert "LASER OFF FIRST" in text
        assert "LAMP" not in text


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT], ids=["landscape", "portrait"])
def test_the_rehearsal_card_names_the_page_and_stays_on_the_canvas(
    size: tuple[int, int], font_sizes: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    drawn: list[str] = []
    real = display_module._draw_lines

    def recording(draw: object, lines: list[str], *args: object, **kwargs: object) -> int:
        drawn.extend(lines)
        return real(draw, lines, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(display_module, "_draw_lines", recording)
    card = display_module.render_rehearsal_card("Hold, then lift", "C4, C7 to C13", 8, 21, size)
    assert card.size == size
    assert inside(card)
    assert min(font_sizes) >= SMALL_TEXT_MIN_PX
    text = " ".join(drawn)
    assert "HOLD, THEN LIFT" in text
    assert "C4, C7 TO C13" in text
    assert "REHEARSAL" in text


def test_the_pages_differ() -> None:
    frames = [draw("job-waiting-laser-off", page) for page in PAGES]
    for index, frame in enumerate(frames):
        for other in frames[index + 1 :]:
            assert ImageChops.difference(frame, other).getbbox() is not None


def test_every_problem_shows_its_own_number() -> None:
    frames = [draw(name, "now") for name in SITUATIONS if name.startswith("problem-")]
    assert len(frames) == len(Problem)
    for index, frame in enumerate(frames):
        for other in frames[index + 1 :]:
            assert ImageChops.difference(frame, other).getbbox() is not None


def test_long_labels_and_odd_characters_are_shortened_not_overflowed() -> None:
    odd = st(
        StationMode.LASER_OFF,
        "Load a Gold anodized blank, then switch the laser on.",
        job=job(label="Zoë ✓ 日本 A VERY LONG BUYER TAG " * 4, order_ref="#99999999999999999999"),
    )
    for size in (LANDSCAPE, PORTRAIT):
        for page in PAGES:
            frame = render_small_frame(
                odd, page, size=size, materials=MATERIALS, thumbnail=thumbnail(), about=ABOUT
            )
            assert inside(frame), (page, size)


def test_the_how_page_uses_the_cards_gestures() -> None:
    assert 1 <= len(GESTURES) <= 4
    assert all(line == line.upper() and len(line) <= 20 for line in GESTURES)
    # Since the owner's decision of 2026-11-16: tap, hold two seconds, lift; any press stops.
    # "RED BOX" since 2026-11-18, as commissioning calls it: the pointer is always on (B9).
    assert GESTURES == ("TAP: RED BOX", "HOLD 2 SEC", "LIFT: ENGRAVE", "ANY PRESS: STOP")
    card = display_module.operator_card_text(MATERIALS)
    words = " ".join(" ".join(" ".join(row) for row in s.rows) + " " + s.title for s in card)
    assert "Tap the pedal" in words
    assert "Hold the pedal two seconds" in words
    assert "Lift your foot: it engraves." in words
    assert "ANY PRESS WHILE ENGRAVING STOPS IT." in words


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT], ids=["landscape", "portrait"])
def test_the_how_page_draws_every_gesture_down_to_the_stop_rule(
    size: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lines were zipped with four colours, so a fifth line, the stop rule, would have been
    dropped without a word. Every line is drawn, the stop rule last."""
    drawn: list[str] = []
    real = display_module._draw_lines

    def recording(draw: object, lines: list[str], *args: object, **kwargs: object) -> int:
        drawn.extend(lines)
        return real(draw, lines, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(display_module, "_draw_lines", recording)
    draw("job-waiting-laser-off", "how", size)

    text = " ".join(drawn)
    for gesture in GESTURES:
        assert gesture in text, (gesture, drawn)
    assert drawn[-1].endswith("STOP")


def test_render_small_frame_is_pure() -> None:
    a, b = draw("armed", "now"), draw("armed", "now")
    assert ImageChops.difference(a, b).getbbox() is None


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT], ids=["landscape", "portrait"])
@pytest.mark.parametrize(
    ("network", "expected_substrings", "expect_qr"),
    [
        (
            NetworkInfo(
                mode="hotspot",
                ssid="B4-Laser-Setup",
                portal_ip="10.42.0.1",
                wifi_qr="WIFI:S:B4-Laser-Setup;T:nopass;;",
            ),
            ("SCAN WIFI", "B4-LASER", "10.42.0.1"),
            True,
        ),
        (
            NetworkInfo(
                mode="hotspot",
                ssid="ShopAP",
                hotspot_password="laser999",
                portal_ip="10.42.0.1",
                wifi_qr="",
            ),
            ("SCAN WIFI", "SHOPAP", "LASER999"),
            True,
        ),
        (
            NetworkInfo(
                mode="connected",
                ssid="MyHomeWiFi",
                hostname="laser-pi",
                lan_url="http://laser-pi.local",
                ip4="192.168.1.42",
                connection="wifi",
            ),
            ("LASER-PI", "192.168", "MYHOMEWIFI"),
            True,
        ),
        (
            NetworkInfo(
                mode="connected",
                ssid="",
                hostname="laser-pi",
                lan_url="http://laser-pi.local",
                ip4="192.168.100.142",
                connection="ethernet",
            ),
            ("LASER-PI", "192.168", "ETHERNET"),
            True,
        ),
        (
            NetworkInfo(
                mode="connected",
                ssid="",
                hostname="laser-pi",
                lan_url="http://laser-pi.local",
                ip4="",
                connection="",
            ),
            ("LASER-PI", "NO IP", "ONLINE"),
            True,
        ),
        (
            None,
            ("LASER-PI", "NO WIFI", "STATUS"),
            False,
        ),
        (
            NetworkInfo(mode="unknown", hostname="laser-pi"),
            ("LASER-PI", "NO WIFI", "STATUS"),
            False,
        ),
    ],
    ids=[
        "hotspot-open",
        "hotspot-wpa",
        "connected-wifi",
        "connected-ethernet",
        "connected-no-ip",
        "none",
        "unknown",
    ],
)
def test_the_wifi_page_stays_on_canvas_and_draws_qr_and_readable_text(
    size: tuple[int, int],
    network: NetworkInfo | None,
    expected_substrings: tuple[str, ...],
    expect_qr: bool,
    font_sizes: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drawn: list[str] = []
    real = display_module._draw_lines

    def recording(draw_obj: object, lines: list[str], *args: object, **kwargs: object) -> int:
        drawn.extend(lines)
        return real(draw_obj, lines, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(display_module, "_draw_lines", recording)
    frame = render_small_frame(
        SITUATIONS["nothing-to-do"],
        "wifi",
        size=size,
        materials=MATERIALS,
        network=network,
    )
    assert frame.mode == "RGB"
    assert frame.size == size
    assert inside(frame), (network, size)
    assert font_sizes
    assert min(font_sizes) >= SMALL_TEXT_MIN_PX
    text = " ".join(drawn)
    for expected in expected_substrings:
        assert expected in text, (expected, drawn)

    # In hotspot / connected modes a crisp black-on-white QR block sits strictly inside margins.
    w, h = size
    margin = display_module._SMALL_MARGIN
    body = frame.crop((margin, 30, w - margin, h - margin))
    white_px = sum(1 for px in body.getdata() if px == WHITE)
    if expect_qr:
        assert white_px >= 1000, (network, size, white_px)
    else:
        assert white_px < 1000, (network, size, white_px)


def test_the_wifi_page_handles_long_ssid_and_oversized_qr_gracefully() -> None:
    huge = NetworkInfo(
        mode="hotspot",
        ssid="Very-Long-SSID-Name-" * 4,
        hotspot_password="password-" * 10,
        wifi_qr="X" * 300,  # exceeds QR V6 capacity; must fall back to text without crashing
    )
    for size in (LANDSCAPE, PORTRAIT):
        frame = render_small_frame(
            SITUATIONS["nothing-to-do"],
            "wifi",
            size=size,
            materials=MATERIALS,
            network=huge,
        )
        assert inside(frame), size


@pytest.mark.parametrize("size", [LANDSCAPE, PORTRAIT], ids=["landscape", "portrait"])
@pytest.mark.parametrize(
    ("network", "expected_qr"),
    [
        (
            NetworkInfo(
                mode="hotspot",
                ssid="B4-Laser-Setup",
                portal_ip="10.42.0.1",
                wifi_qr="WIFI:S:B4-Laser-Setup;T:nopass;;",
            ),
            "WIFI:S:B4-Laser-Setup;T:nopass;;",
        ),
        (
            NetworkInfo(
                mode="connected",
                ssid="MyHomeWiFi",
                hostname="laser-pi",
                lan_url="http://laser-pi.local",
                ip4="192.168.1.42",
                connection="wifi",
            ),
            "http://192.168.1.42",
        ),
    ],
    ids=["hotspot", "connected"],
)
def test_the_wifi_page_qr_is_pasted_inside_margins_and_pixel_identical_to_qr_image(
    size: tuple[int, int], network: NetworkInfo, expected_qr: str
) -> None:
    from laserstation.ui.qr import render_qr_image  # noqa: PLC0415

    frame = render_small_frame(
        SITUATIONS["nothing-to-do"],
        "wifi",
        size=size,
        materials=MATERIALS,
        network=network,
    )
    assert inside(frame)
    w, h = size
    m = display_module._SMALL_MARGIN
    top = 30
    step = math.ceil(SMALL_TEXT_MIN_PX * display_module._SMALL_LEADING)
    avail_w, avail_h = w - 2 * m, h - m - top
    qr_max = min(avail_w, avail_h - 4 * step - 6) if h > w else min(avail_h, avail_w // 2)
    expected = render_qr_image(expected_qr, max_px=qr_max, quiet_modules=2)
    if h > w:
        qx, qy = m + (avail_w - expected.width) // 2, top
    else:
        qx, qy = m, top + (avail_h - expected.height) // 2
    assert qx >= m
    assert qy >= top
    assert qx + expected.width <= w - m
    assert qy + expected.height <= h - m
    cropped = frame.crop((qx, qy, qx + expected.width, qy + expected.height))
    assert ImageChops.difference(cropped, expected).getbbox() is None


# ----------------------------------------------------------------------- the previews


def test_write_the_previews() -> None:
    """The pictures to look at, at their true size."""
    for name in SITUATIONS:
        save(draw(name, "now"), f"now-{name}")
    # The hold at each quarter second of its 2 s, as the station draws it, then the lift.
    for step, left in enumerate((2.0, 1.75, 1.5, 1.25, 1.0, 0.75, 0.5, 0.25)):
        save(draw_status(hold_at(left)), f"now-holding-{step}")
    save(display_module.render_rehearsal_card("Hold", "C4, every firing", 13, 24), "rehearsal-card")
    save(display_module.render_wait_frame(LANDSCAPE), "wait")
    save(display_module.render_wait_frame(PORTRAIT), "portrait-wait")
    save(draw("job-waiting-laser-off", "job"), "job")
    save(draw("job-preparing", "job", thumbnail=None), "job-preparing")
    save(draw("job-waiting-black", "job", thumbnail=black_thumbnail()), "job-black")
    save(draw("job-waiting-unknown-blank", "job", thumbnail=None), "job-unknown-blank")
    save(draw("nothing-to-do", "job"), "job-none")
    save(draw("job-waiting-laser-off", "how"), "how")
    save(draw("job-waiting-laser-off", "about"), "about")
    hardware = AboutStation(station_id="garage", release="0.1.0", mode="hardware")
    reached = st(
        StationMode.LASER_OFF,
        "Nothing to engrave.",
        backend_ok=True,
        last_sync_at="2026-11-16T14:02:09Z",
    )
    save(render_small_frame(reached, "about", materials=MATERIALS, about=hardware), "about-hw")
    for name in (
        "job-waiting-laser-off",
        "holding",
        "lift-to-engrave",
        "engraving",
        "problem-3-job-interrupted",
    ):
        save(draw(name, "now", PORTRAIT), f"portrait-now-{name}")
    save(draw("job-waiting-laser-off", "job", PORTRAIT), "portrait-job")
    for rotation in (0, 90, 180, 270):
        size = PORTRAIT if rotation in (0, 180) else LANDSCAPE
        save(render_test_pattern(size, rotation=rotation), f"test-pattern-rotation-{rotation}")
    save(render_test_pattern(LANDSCAPE, rotation=90, pressed={"a"}), "test-pattern-a-pressed")
    save(display_module.render_screen_fault(LANDSCAPE), "screen-fault")
    for name in ("armed-pedal-held-with-a-problem", "engraving"):
        status = SITUATIONS[name]
        if name == "engraving":
            status = st(StationMode.MARKING, "Engraving.", job=job(), problem=Problem.LASER_LINK)
        save(draw_status(status, PORTRAIT), f"portrait-now-{name}-problem")


def black_thumbnail() -> Image.Image:
    return render_engraving_picture(
        plan_with([[(20.0, 20.0), (60.0, 20.0), (60.0, 40.0)]]), JIG, lamp="black"
    )


# ------------------------------------------------------------------- the job's picture


def test_the_picture_shows_the_marks_where_they_are_on_the_face() -> None:
    plan = plan_with([[(10.0, 30.5), (70.0, 30.5)]])
    picture = render_engraving_picture(plan, JIG, lamp="gold", size=(160, 122))
    w, h = picture.size
    assert (w, h) == (160, 122)  # the face is 80 x 61 mm: 2 px a mm
    face = picture.getpixel((5, 5))
    marked = [x for x in range(w) if picture.getpixel((x, 61)) != face]
    assert marked
    assert abs(min(marked) - 20) <= 2
    assert abs(max(marked) - 140) <= 2
    assert picture.getpixel((80, 20)) == face


def test_the_picture_undoes_the_jigs_rotation() -> None:
    turned = JigCalibration(rotation_deg=90.0, centre_mm=(5.0, -3.0))
    plan = plan_with([[(10.0, 30.5), (70.0, 30.5)]], turned)
    picture = render_engraving_picture(plan, turned, lamp="gold", size=(160, 122))
    face = picture.getpixel((5, 5))
    marked = [x for x in range(160) if picture.getpixel((x, 61)) != face]
    assert marked
    assert abs(min(marked) - 20) <= 2
    assert abs(max(marked) - 140) <= 2


def test_a_huge_plan_is_drawn_from_a_sample_of_its_paths() -> None:
    lines = [[(2.0, 9.0 + i * 0.002), (78.0, 9.0 + i * 0.002)] for i in range(30_000)]
    picture = render_engraving_picture(plan_with(lines), JIG, lamp="black", size=(120, 92))
    assert picture.size[0] <= 120


@pytest.mark.parametrize(
    ("paths", "points"),
    [(100, 10_000), (20_000, 50), (200_000, 2), (1, 1_000_000), (7, 3)],
    ids=["long-paths", "many-paths", "hatching", "one-path", "small"],
)
def test_the_picture_draws_at_most_max_picture_points_in_all(paths: int, points: int) -> None:
    """Plans may hold a million points; drawing each in Python took 3.4 s on the Pi, which
    froze the screen and slowed the laser loop. Paths and the points along them are sampled
    evenly, each kept path with its first and last point."""
    path = tuple((float(i % 80), float(i // 80) * 0.01) for i in range(points))
    plan = [MarkPath(points=path)] * paths
    cap = display_module.MAX_PICTURE_POINTS
    assert cap <= 20_000
    kept = display_module._picture_paths(plan, max_paths=display_module.MAX_PICTURE_PATHS)
    assert sum(len(p) for p in kept) <= cap
    assert kept
    for each in kept:
        assert each[0] == path[0]
        assert each[-1] == path[-1]
    if paths * points <= cap:
        assert sum(len(p) for p in kept) == paths * points


# --------------------------------------------------------------------- the test pattern


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_the_test_pattern_has_a_white_frame_on_the_outermost_pixels(rotation: int) -> None:
    size = PORTRAIT if rotation in (0, 180) else LANDSCAPE
    pattern = render_test_pattern(size, rotation=rotation)
    w, h = size
    edge = [(x, 0) for x in range(w)] + [(x, h - 1) for x in range(w)]
    edge += [(0, y) for y in range(h)] + [(w - 1, y) for y in range(h)]
    assert all(pattern.getpixel(p) == WHITE for p in edge)
    # One pixel wide: the ring inside it is dark except where text comes close.
    ring = [(x, 1) for x in range(w)] + [(1, y) for y in range(h)]
    assert sum(pattern.getpixel(p) == WHITE for p in ring) < len(ring) // 4


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_the_test_pattern_has_pure_red_green_and_blue_blocks(rotation: int) -> None:
    size = PORTRAIT if rotation in (0, 180) else LANDSCAPE
    counts = Counter(render_test_pattern(size, rotation=rotation).getdata())
    for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255)):
        assert counts[color] >= 300, color


def test_top_left_is_written_in_the_top_left_corner() -> None:
    pattern = render_test_pattern(LANDSCAPE, rotation=90)
    corner = pattern.crop((2, 2, 120, 34))
    assert sum(1 for p in corner.getdata() if p == WHITE) > 100
    far = pattern.crop((140, 100, 238, 133))
    assert sum(1 for p in far.getdata() if p == WHITE) < 50


def test_the_button_letters_follow_the_rotation() -> None:
    # Adafruit's landscape (rotation 90): A is the top button, B the bottom one, at one end.
    places = button_places(LANDSCAPE, 90)
    assert places["a"][1] < places["b"][1]
    assert math.isclose(places["a"][0], places["b"][0])
    # Turned half round, they are at the other end, B above A.
    turned = button_places(LANDSCAPE, 270)
    assert turned["a"][1] > turned["b"][1]
    assert (turned["a"][0] < 120) != (places["a"][0] < 120)
    # In portrait they sit along a short edge.
    portrait = button_places(PORTRAIT, 0)
    assert math.isclose(portrait["a"][1], portrait["b"][1])


def test_a_pressed_button_lights_its_letter() -> None:
    plain = render_test_pattern(LANDSCAPE, rotation=90)
    lit = render_test_pattern(LANDSCAPE, rotation=90, pressed={"a"})
    box = ImageChops.difference(plain, lit).getbbox()
    assert box is not None
    x, y = button_places(LANDSCAPE, 90)["a"]  # on the left edge: the letter sits just inside
    assert box[0] - 10 <= x <= box[2]
    assert box[1] <= y <= box[3]
