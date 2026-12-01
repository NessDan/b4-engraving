"""render_operator_card: the card kept at the machine, generated from the code's own data."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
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
from laserstation.ui import indicator
from laserstation.ui.display import lamp_legend, operator_card_text, render_operator_card
from laserstation.ui.indicator import LAMP_TABLE, Blink, Situation, frame_for
from laserstation.ui.problems import PROBLEMS

SNAPSHOTS = Path(__file__).parent / "snapshots"
UPDATE = os.environ.get("LASERSTATION_UPDATE_SNAPSHOTS") == "1"

MATERIALS = {
    "gold": MaterialProfile("gold", "Gold anodized", "gold", (1.0, 0.35, 0.0), True, ()),
    "black": MaterialProfile("black", "Black anodized", "black", (1.0, 1.0, 1.0), False, ()),
}


def _job() -> Job:
    return Job(
        id="j",
        attempt=1,
        source="local",
        kind="test",
        label="T",
        order_ref="",
        material="gold",
        artwork_sha256="0" * 64,
        state=JobState.READY,
        created_at="2026-11-15T12:00:00Z",
    )


def _st(mode: StationMode, **kwargs: object) -> StationStatus:
    return StationStatus(mode=mode, message="", **kwargs)  # type: ignore[arg-type]


# One status for each row of the lamp table, written out by hand.
EXAMPLES: dict[Situation, StationStatus] = {
    Situation.STARTING: _st(StationMode.STARTING),
    Situation.NOTHING_TO_DO: _st(StationMode.LASER_OFF),
    Situation.JOB_WAITING_LASER_OFF: _st(StationMode.LASER_OFF, job=_job()),
    Situation.JOB_WAITING_LASER_ON: _st(StationMode.NOT_ARMED, job=_job()),
    Situation.ARMED: _st(StationMode.ARMED, job=_job()),
    Situation.PREVIEW: _st(StationMode.PREVIEW, job=_job()),
    Situation.HOLDING: _st(StationMode.HOLDING, job=_job()),
    Situation.RELEASING: _st(StationMode.RELEASING, job=_job()),
    Situation.MARKING: _st(StationMode.MARKING, job=_job()),
    Situation.DONE: _st(StationMode.NOT_ARMED, last_outcome=Outcome.DONE),
    Situation.STOPPED: _st(StationMode.NOT_ARMED, last_outcome=Outcome.STOPPED),
    Situation.PROBLEM: _st(StationMode.FAULT),
}

WORDS = {
    Blink.OFF: "-",
    Blink.ON: "ON",
    Blink.SLOW: "slow blink",
    Blink.FAST: "fast blink",
    Blink.HEARTBEAT: "1 flash / 4 s",
    Blink.HEARTBEAT2: "2 flashes / 4 s",
}


def all_text(materials: dict[str, MaterialProfile]) -> str:
    return "\n".join(
        " | ".join(cell for row in section.rows for cell in row) + section.title
        for section in operator_card_text(materials)
    )


def test_the_card_renders_as_a5_portrait_black_on_white() -> None:
    card = render_operator_card(MATERIALS)
    assert card.size == (1240, 1754)
    assert card.mode == "RGB"
    colors = {color for _n, color in card.getcolors(1 << 20)}
    assert (255, 255, 255) in colors
    assert (0, 0, 0) in colors
    assert all(r == g == b for r, g, b in colors)  # greys only: it is printed in black
    w, h = card.size
    for edge in ((0, 0, w, 40), (0, h - 40, w, h), (0, 0, 40, h), (w - 40, 0, w, h)):
        assert card.crop(edge).getextrema() == ((255, 255), (255, 255), (255, 255)), edge


def test_the_card_matches_its_snapshot() -> None:
    # Drawn on the dev PC, whose Pillow has no raqm. Debian's Pillow on the Pi has raqm, which
    # placed the glyphs differently, so this test used to be skipped wherever raqm was
    # present. Since display.py asks every font for Pillow's basic layout engine, the card is
    # drawn the same on both, and the test runs everywhere again.
    card = render_operator_card(MATERIALS)
    path = SNAPSHOTS / "operator_card.png"
    if UPDATE:
        SNAPSHOTS.mkdir(exist_ok=True)
        card.save(path, dpi=(210, 210))
    assert path.exists(), "no snapshot; run with LASERSTATION_UPDATE_SNAPSHOTS=1"
    with Image.open(path) as saved:
        small = (card.width // 4, card.height // 4)
        a = card.convert("L").resize(small, Image.Resampling.BOX)
        b = saved.convert("L").resize(small, Image.Resampling.BOX)
        diff = sum(abs(x - y) for x, y in zip(a.getdata(), b.getdata(), strict=True))
    assert diff / (small[0] * small[1]) <= 4.0


def test_the_card_contains_every_problem_sentence_and_action() -> None:
    text = all_text(MATERIALS)
    for problem in PROBLEMS.values():
        assert problem.sentence in text
        assert problem.action in text
        assert f"{problem.flashes}" in text


def test_the_card_has_the_ordinary_job_and_the_checks() -> None:
    sections = {section.title: section for section in operator_card_text(MATERIALS)}
    steps = [row[-1] for row in sections["AN ORDINARY JOB"].rows]
    # Seven steps since the owner's decision of 2026-11-16 (it was six): the job is tap, hold
    # two seconds, lift, and the lift that engraves is a step of its own.
    assert len(steps) == 7
    assert "laser off" in steps[0].lower()
    assert "goggles" in steps[1].lower()
    assert "tap" in steps[3].lower()
    assert "two seconds" in steps[4].lower()
    assert "it engraves" not in steps[4].lower()  # holding alone engraves nothing
    assert "lift your foot" in steps[5].lower()
    assert "engraves" in steps[5].lower()
    text = all_text(MATERIALS).lower()
    assert "any press while engraving stops it" in text
    for check in (
        "110",
        "red dots overlap",
        "emergency stop",
        "pedal plugged in",
        "fan on",
        "door shut",
    ):
        assert check in text, check


def test_the_card_names_each_blank_and_its_lamp() -> None:
    text = all_text(MATERIALS)
    assert "Gold anodized" in text
    assert "Black anodized" in text
    assert "not tried yet" in text  # the black profile is not calibrated


@pytest.mark.parametrize("situation", list(Situation))
def test_the_lamp_legend_says_what_frame_for_does(situation: Situation) -> None:
    legend = {row[0]: row for row in lamp_legend()}
    name, job_lamp, laser, ok, _beep = legend[LAMP_TABLE[situation].situation]
    frame = frame_for(EXAMPLES[situation], {})  # unknown blank: both job lamps alike
    assert frame.gold == frame.black
    assert job_lamp == WORDS[frame.gold]
    assert laser == ("N flashes" if frame.laser_count else WORDS[frame.laser])
    assert ok == WORDS[frame.ok]
    assert name == LAMP_TABLE[situation].situation


def test_the_lamp_legend_follows_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    changed = dict(LAMP_TABLE)
    changed[Situation.STARTING] = indicator.LampRow("Starting up", Blink.OFF, Blink.OFF, Blink.SLOW)
    monkeypatch.setattr(indicator, "LAMP_TABLE", changed)
    assert ("Starting up", "-", "-", "slow blink", "") in lamp_legend()


def test_the_legend_says_how_a_problem_shows_while_the_pedal_is_live() -> None:
    rows = [row for row in lamp_legend() if row[0] == indicator.LIVE_PROBLEM_SITUATION]
    assert len(rows) == 1
    _name, job_lamp, laser, ok, beep = rows[0]
    armed = frame_for(_st(StationMode.ARMED, job=_job(), problem=Problem.PEDAL), {})
    # Not "as above": the row above is "A problem", whose job lamp is off.
    assert job_lamp == "slow blink or fast blink"
    assert (laser, ok, beep) == ("N flashes", WORDS[armed.ok], "long beep")
    assert armed.laser_count == 1


def test_the_legend_tells_lift_your_foot_from_holding_and_engraving() -> None:
    """The owner's decision of 2026-11-16. The card says, lamp by lamp, how "the hold is done:
    lift your foot" differs from the hold and from the engraving."""
    legend = {row[0]: row for row in lamp_legend()}
    holding = legend[LAMP_TABLE[Situation.HOLDING].situation]
    lift = legend[LAMP_TABLE[Situation.RELEASING].situation]
    engraving = legend[LAMP_TABLE[Situation.MARKING].situation]
    assert "lift" in lift[0].lower()
    assert lift[3] == "fast blink"  # OK: where
    assert holding[3] == engraving[3] == "-"
    assert lift[2] == "fast blink" != engraving[2]  # LASER: how
    assert lift[4] == "fast beeping" != holding[4]  # the buzzer


def test_the_legend_has_the_backend_silent_row_and_says_dark_is_not_fine() -> None:
    silent = [row for row in lamp_legend() if row[0].startswith(indicator.BACKEND_SILENT_SITUATION)]
    assert len(silent) == 1
    assert "1 flash / 4 s" in silent[0][0]
    assert silent[0][3] == "2 flashes / 4 s"
    assert "dark" in all_text(MATERIALS).lower()
