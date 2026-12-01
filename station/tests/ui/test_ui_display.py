"""render_frame: a frame for every situation and problem, compared with saved snapshots.

The snapshots are under ``tests/ui/snapshots/``. They are compared after shrinking both images
to a quarter of their size, by mean absolute difference, so that a different FreeType build (on
the Pi) does not fail them while a moved or missing element still does. To write them again,
run the tests with ``LASERSTATION_UPDATE_SNAPSHOTS=1`` and look at every changed PNG.
"""

from __future__ import annotations

import itertools
import os
from collections import Counter
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont, features

from laserstation.errors import ConfigError
from laserstation.model import (
    Job,
    JobState,
    MaterialProfile,
    Outcome,
    Problem,
    StationMode,
    StationStatus,
)
from laserstation.ui import display as display_module
from laserstation.ui.display import (
    NullDisplay,
    PngFileDisplay,
    render_frame,
    render_operator_card,
    render_small_frame,
)
from laserstation.ui.problems import PROBLEMS

SNAPSHOTS = Path(__file__).parent / "snapshots"
UPDATE = os.environ.get("LASERSTATION_UPDATE_SNAPSHOTS") == "1"
SIZES = [(480, 320), (320, 240), (800, 480)]
TOLERANCE = 4.0  # mean absolute difference, 0..255, after shrinking to a quarter

# The snapshots were drawn on the dev PC, whose Pillow lays text out with its basic engine.
# Debian's Pillow on the Pi has raqm, which places the glyphs differently: there the frames
# differed from the snapshots by a mean of 4.1 to 6.5, and all of them matched when the basic
# engine was forced. These tests used to be skipped wherever raqm was present. display.py now
# asks every font for the basic engine (test_every_font_is_laid_out_by_the_basic_engine), so
# they run everywhere again.


def profile(name: str, lamp: str, display_name: str) -> MaterialProfile:
    return MaterialProfile(name, display_name, lamp, (1.0, 0.35, 0.0), True, ())


MATERIALS = {
    "gold": profile("gold", "gold", "Gold anodized"),
    "black": profile("black", "black", "Black anodized"),
}


def job(material: str = "gold", label: str = "NESS", order_ref: str = "#1042") -> Job:
    return Job(
        id="j1",
        attempt=1,
        source="backend",
        kind="order",
        label=label,
        order_ref=order_ref,
        material=material,
        artwork_sha256="0" * 64,
        state=JobState.READY,
        created_at="2026-11-15T12:00:00Z",
    )


def st(mode: StationMode, message: str, **kwargs: object) -> StationStatus:
    base: dict[str, object] = {"queue_length": 1, "laser_connected": True, "backend_ok": True}
    base.update(kwargs)
    return StationStatus(mode=mode, message=message, **base)  # type: ignore[arg-type]


def thumbnail() -> Image.Image:
    """A stand-in for the engraving on the blank: an outline on a gold face."""
    image = Image.new("RGB", (160, 122), (196, 160, 70))
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 30, 120, 92), outline=(40, 30, 10), width=6)
    draw.line((40, 30, 120, 92), fill=(40, 30, 10), width=6)
    return image


SITUATIONS: dict[str, StationStatus] = {
    "starting": st(StationMode.STARTING, "STARTING", laser_connected=False, backend_ok=None),
    "nothing_to_do": st(
        StationMode.LASER_OFF, "NOTHING TO DO", queue_length=0, laser_connected=False
    ),
    "job_waiting_laser_off": st(
        StationMode.LASER_OFF, "LOAD GOLD BLANK", job=job(), laser_connected=False
    ),
    "job_waiting_laser_on": st(StationMode.NOT_ARMED, "SWITCH LASER OFF AND ON", job=job()),
    "armed": st(StationMode.ARMED, "TAP: RED DOT", job=job(), seconds_left=240.0),
    "armed_warming_up": st(
        StationMode.ARMED, "TAP: RED DOT", job=job("black"), seconds_left=240.0, warming_up=True
    ),
    "preview": st(StationMode.PREVIEW, "HOLD 2 s: ENGRAVE", job=job(), seconds_left=50.0),
    "holding": st(StationMode.HOLDING, "HOLD 2 s: ENGRAVE", job=job(), seconds_left=1.2),
    # Added for the owner's decision of 2026-11-16: the laser fires on the release.
    "releasing": st(
        StationMode.RELEASING, "Lift your foot to engrave.", job=job(), seconds_left=2.4
    ),
    "marking": st(StationMode.MARKING, "ENGRAVING", job=job(), progress=0.4, seconds_left=31.0),
    "done": st(
        StationMode.NOT_ARMED, "DONE. SWITCH LASER OFF", job=job(), last_outcome=Outcome.DONE
    ),
    "stopped": st(
        StationMode.NOT_ARMED, "STOPPED. SWITCH LASER OFF", job=job(), last_outcome=Outcome.STOPPED
    ),
    "backend_silent": st(
        StationMode.LASER_OFF,
        "LOAD BLACK BLANK",
        job=job("black"),
        laser_connected=False,
        backend_ok=False,
    ),
    "unknown_blank": st(
        StationMode.LASER_OFF, "LOAD BLANK", job=job("blue"), laser_connected=False
    ),
    **{
        f"problem_{p.value}": st(
            StationMode.NOT_ARMED, f"PROBLEM {PROBLEMS[p].flashes}", job=job(), problem=p
        )
        for p in Problem
    },
}

WITH_THUMBNAIL = {"job_waiting_laser_off", "armed", "preview", "holding", "releasing", "marking"}


def render(name: str, size: tuple[int, int] = (480, 320), blink_on: bool = True) -> Image.Image:
    thumb = thumbnail() if name in WITH_THUMBNAIL else None
    return render_frame(
        SITUATIONS[name], size=size, thumbnail=thumb, materials=MATERIALS, blink_on=blink_on
    )


def shrink(image: Image.Image) -> Image.Image:
    w, h = image.size
    return image.convert("RGB").resize((w // 4, h // 4), Image.Resampling.BOX)


def mean_difference(a: Image.Image, b: Image.Image) -> float:
    diff = ImageChops.difference(shrink(a), shrink(b))
    histogram = diff.histogram()
    total = sum(i * n for band in range(3) for i, n in enumerate(histogram[band * 256 :][:256]))
    w, h = diff.size
    return total / (w * h * 3)


# ------------------------------------------------------------------------------ snapshots


@pytest.mark.parametrize("name", list(SITUATIONS))
def test_frame_matches_its_snapshot(name: str) -> None:
    frame = render(name)
    path = SNAPSHOTS / f"frame_{name}.png"
    if UPDATE:
        SNAPSHOTS.mkdir(exist_ok=True)
        frame.save(path)
    assert path.exists(), f"no snapshot {path.name}; run with LASERSTATION_UPDATE_SNAPSHOTS=1"
    with Image.open(path) as saved:
        assert saved.size == frame.size
        difference = mean_difference(frame, saved)
    assert difference <= TOLERANCE, f"{name}: mean difference {difference:.2f}"


def test_every_font_is_laid_out_by_the_basic_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Debian's Pillow on the Pi has raqm and the dev PC's has not; with the engine left to
    Pillow the two drew the same text differently. Every font the screens and the card use
    must ask for the basic engine, which both have."""
    asked: list[object] = []
    real = ImageFont.truetype

    def truetype(*args: object, **kwargs: object) -> ImageFont.FreeTypeFont:
        asked.append(kwargs.get("layout_engine"))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ImageFont, "truetype", truetype)
    render("marking")
    render_small_frame(SITUATIONS["holding"], materials=MATERIALS)
    render_operator_card(MATERIALS, size=(620, 877))
    assert asked
    assert set(asked) == {ImageFont.Layout.BASIC}
    if features.check("raqm"):  # where raqm is there, the font really does not use it
        font = display_module._font(display_module.BOLD, 20)
        assert font.layout_engine == ImageFont.Layout.BASIC


def test_the_snapshot_comparison_notices_a_missing_instruction() -> None:
    frame = render("armed")
    blanked = frame.copy()
    ImageDraw.Draw(blanked).rectangle((0, 0, 480, 130), fill=(0, 0, 0))
    assert mean_difference(frame, blanked) > TOLERANCE


def test_frames_are_rgb_of_the_asked_size() -> None:
    for size in SIZES:
        frame = render("marking", size)
        assert frame.mode == "RGB"
        assert frame.size == size


def test_render_is_pure() -> None:
    assert ImageChops.difference(render("holding"), render("holding")).getbbox() is None


# ---------------------------------------------------------------------- readable at a glance


def contrast_ratio(a: tuple[int, ...], b: tuple[int, ...]) -> float:
    def luminance(rgb: tuple[int, ...]) -> float:
        def channel(c: int) -> float:
            s = c / 255
            return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

        r, g, b_ = (channel(c) for c in rgb[:3])
        return 0.2126 * r + 0.7152 * g + 0.0722 * b_

    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def instruction_colors(frame: Image.Image) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """(background, text) in the instruction area: the two commonest solid colors there."""
    w, h = frame.size
    area = frame.crop((w // 10, h * 6 // 100, w * 9 // 10, h * 38 // 100))
    counts = Counter(area.getdata())
    (background, _n), *rest = counts.most_common()
    far = [
        color
        for color, _n in rest
        if max(abs(a - b) for a, b in zip(color, background, strict=True)) > 160
    ]
    assert far, "no text in the instruction area"
    return background, far[0]


@pytest.mark.parametrize("name", list(SITUATIONS))
@pytest.mark.parametrize("blink_on", [True, False])
def test_instruction_contrast_is_at_least_7(name: str, blink_on: bool) -> None:
    for size in SIZES:
        background, text = instruction_colors(render(name, size, blink_on))
        assert contrast_ratio(background, text) >= 7, (name, size, background, text)


@pytest.mark.parametrize("name", list(SITUATIONS))
def test_nothing_is_drawn_outside_the_canvas(name: str) -> None:
    """Pillow clips silently, so the test is that nothing even reaches the outer border."""
    for size in SIZES:
        frame = render(name, size)
        w, h = size
        inner = Image.new("RGB", size, (0, 0, 0))
        inner.paste(frame.crop((3, 3, w - 3, h - 3)), (3, 3))
        assert ImageChops.difference(frame, inner).getbbox() is None, (name, size)


def test_the_instruction_is_large() -> None:
    frame = render("job_waiting_laser_off")
    w, h = frame.size
    band = frame.crop((0, 0, w, h * 45 // 100)).convert("L").point(lambda v: 255 if v > 128 else 0)
    box = band.getbbox()
    assert box is not None
    assert box[2] - box[0] > w * 0.5  # "LOAD GOLD" / "BLANK": two lines across the screen
    assert box[3] - box[1] > h * 0.22


def test_long_labels_are_shortened_not_overflowed() -> None:
    long_job = job(
        label="A VERY LONG BUYER TAG THAT GOES ON AND ON " * 3, order_ref="#99999999999999999999"
    )
    long = st(
        StationMode.LASER_OFF,
        "LOAD THE GOLD BLANK INTO THE JIG AND CHECK IT SITS FLAT "
        "AGAINST BOTH STOPS BEFORE YOU SWITCH THE LASER ON",
        job=long_job,
    )
    for size in SIZES:
        frame = render_frame(long, size=size, materials=MATERIALS)
        w, h = size
        inner = Image.new("RGB", size, (0, 0, 0))
        inner.paste(frame.crop((3, 3, w - 3, h - 3)), (3, 3))
        assert ImageChops.difference(frame, inner).getbbox() is None, size


def test_text_outside_the_font_does_not_break_the_frame() -> None:
    odd = st(StationMode.LASER_OFF, "LOAD GOLD BLANK", job=job(label="Zoë ✓ 日本 \x07"))
    frame = render_frame(odd, materials=MATERIALS)
    assert frame.size == (480, 320)


def test_holding_flashes_with_blink_on() -> None:
    on, off = render("holding", blink_on=True), render("holding", blink_on=False)
    assert ImageChops.difference(on, off).getbbox() is not None


@pytest.mark.parametrize("size", SIZES)
def test_lift_your_foot_has_up_arrows_where_holding_and_engraving_have_none(
    size: tuple[int, int],
) -> None:
    """The owner's decision of 2026-11-16. Compared in grey, so that no colour carries the
    difference: an up arrow at each end of the instruction band. The band is steady, where
    the hold's flashes."""

    def ends(name: str, blink_on: bool = True) -> list[Image.Image]:
        frame = render(name, size, blink_on).convert("L")
        w, h = size
        return [
            frame.crop((0, 0, w // 8, h * 45 // 100)),
            frame.crop((w - w // 8, 0, w, h * 45 // 100)),
        ]

    lift = ends("releasing")
    for side in lift:  # something dark on the yellow band at each end: the arrows
        assert side.getextrema()[0] < 60
    for other, blink_on in (("holding", True), ("holding", False), ("marking", True)):
        for mine, theirs in zip(lift, ends(other, blink_on), strict=True):
            assert ImageChops.difference(mine, theirs).getbbox() is not None, (other, blink_on)
    steady = render("releasing", size, blink_on=False)
    assert ImageChops.difference(render("releasing", size), steady).getbbox() is None


def test_a_problem_frame_differs_from_problem_to_problem() -> None:
    frames = [render(f"problem_{p.value}") for p in Problem]
    for a, b in itertools.pairwise(frames):
        assert ImageChops.difference(a, b).getbbox() is not None


# ---------------------------------------------------------------------------- the displays


def test_null_display_accepts_everything() -> None:
    display = NullDisplay()
    display.show(render("done"))
    display.close()
    display.close()


def test_png_display_writes_the_latest_frame_atomically(tmp_path: Path) -> None:
    path = tmp_path / "screen.png"
    display = PngFileDisplay(str(path))
    display.show(render("armed"))
    display.show(render("marking"))
    with Image.open(path) as written:
        assert ImageChops.difference(written.convert("RGB"), render("marking")).getbbox() is None
    assert [p.name for p in tmp_path.iterdir()] == ["screen.png"]
    display.close()
    assert not path.exists()  # a stale frame must not outlive the station
    display.close()


def test_png_display_in_a_missing_folder_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        PngFileDisplay(str(tmp_path / "nowhere" / "screen.png"))


def test_png_display_write_error_is_logged_once_and_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "screen.png"
    display = PngFileDisplay(str(path))
    path.mkdir()  # the file cannot be replaced now
    with caplog.at_level("WARNING", logger="laserstation.ui.display"):
        for _ in range(3):
            display.show(render("done"))
    assert len([r for r in caplog.records if r.name == "laserstation.ui.display"]) == 1
    display.close()
