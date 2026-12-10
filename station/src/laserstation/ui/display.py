"""The screen and the printed card.

``render_frame`` draws what a small screen at the machine shows; it is pure and returns an RGB
image. ``render_small_frame`` draws the pages of the Adafruit Mini PiTFT (1.14 inch, 240 x
135), ``render_engraving_picture`` the job's picture for it and ``render_test_pattern`` what
``laserctl screen-test`` shows; ``render_rehearsal_card`` the card ``laserctl rehearse``
shows before each page. ``render_operator_card`` draws the card kept at the machine, from the
same data as the lamps (``indicator.LAMP_TABLE``) and the problems (``problems.PROBLEMS``),
so it cannot drift from the code. The displays put a frame somewhere: nowhere, a PNG file, a
Linux framebuffer, or the Mini PiTFT's ST7789 panel over spidev (``St7789Display``).

Text is IBM Plex Mono from ``fonts/`` (SIL Open Font License, ``fonts/OFL.txt``), never a
system font. No meaning is carried by colour alone. On the large screen text is white or
yellow on black, or black on yellow while the laser is about to fire or firing. Since
2026-11-18 the Mini PiTFT is the station's only indicator, and each situation on it has a
layout of its own (``Look``), told apart in grey: the lift lights the whole screen, the
engraving has hazard stripes, a live pedal a bar down each side.
"""

from __future__ import annotations

import contextlib
import io
import logging
import math
import os
import struct
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from PIL import Image, ImageChops, ImageDraw, ImageFont

from laserstation.errors import ConfigError
from laserstation.model import (
    CompiledPlan,
    JigCalibration,
    JobState,
    MarkPath,
    MaterialProfile,
    StationMode,
    StationStatus,
)
from laserstation.ui import indicator
from laserstation.ui.indicator import Blink, Situation, situation_for
from laserstation.ui.network import NetworkInfo
from laserstation.ui.problems import PROBLEMS, shown_problem
from laserstation.ui.qr import render_qr_image, wifi_qr_payload

log = logging.getLogger(__name__)

FONTS = Path(__file__).parent / "fonts"
BOLD = FONTS / "IBMPlexMono-Bold.ttf"
REGULAR = FONTS / "IBMPlexMono-Regular.ttf"

RGB = tuple[int, int, int]
BLACK: RGB = (0, 0, 0)
WHITE: RGB = (255, 255, 255)
YELLOW: RGB = (255, 214, 0)  # contrast 14.9 against black
GREY: RGB = (200, 200, 200)  # contrast 12.6 against black; only the small status strip

# Characters outside Latin-1 that the bundled fonts have. Anything else is drawn as "?".
# Ellipsis, en and em dash, curly quotes, bullet, minus sign.
_EXTRA_CHARACTERS = "…–—‘’“”•−"  # noqa: RUF001  these exact characters are meant

# ------------------------------------------------------------------- the screen, as data

# The instruction's (text, background) for each row of the lamp table. Yellow asks for an
# action; black on yellow means the laser is about to fire or is firing.
INSTRUCTION_STYLE: dict[Situation, tuple[RGB, RGB]] = {
    Situation.STARTING: (WHITE, BLACK),
    Situation.NOTHING_TO_DO: (WHITE, BLACK),
    Situation.JOB_WAITING_LASER_OFF: (WHITE, BLACK),
    Situation.JOB_WAITING_LASER_ON: (YELLOW, BLACK),
    Situation.ARMED: (YELLOW, BLACK),
    Situation.PREVIEW: (YELLOW, BLACK),
    Situation.HOLDING: (BLACK, YELLOW),  # flashes: yellow on black while blink_on is False
    Situation.RELEASING: (BLACK, YELLOW),  # steady, with an up arrow at each end (LIFT_ARROWS)
    Situation.MARKING: (BLACK, YELLOW),
    Situation.DONE: (WHITE, BLACK),
    Situation.STOPPED: (YELLOW, BLACK),
    Situation.PROBLEM: (YELLOW, BLACK),  # with a yellow frame round the screen
}

# What the screen says when ``status.message`` is empty, so the instruction is never blank.
FALLBACK_MESSAGE: dict[Situation, str] = {
    Situation.STARTING: "STARTING",
    Situation.NOTHING_TO_DO: "NOTHING TO DO",
    Situation.JOB_WAITING_LASER_OFF: "LOAD BLANK",
    Situation.JOB_WAITING_LASER_ON: "SWITCH LASER OFF AND ON",
    Situation.ARMED: "TAP: RED DOT",
    Situation.PREVIEW: "HOLD 2 s, LIFT: ENGRAVE",
    Situation.HOLDING: "KEEP HOLDING",
    Situation.RELEASING: "LIFT YOUR FOOT TO ENGRAVE",
    Situation.MARKING: "ENGRAVING",
    Situation.DONE: "DONE. SWITCH LASER OFF",
    Situation.STOPPED: "STOPPED. SWITCH LASER OFF",
    Situation.PROBLEM: "PROBLEM",
}

# A fixed line under the instruction that comes from the mode, not from the message, so the
# screen tells the truth about the pedal and the beam even if a message is wrong.
STATE_LINE: dict[Situation, str] = {
    Situation.STARTING: "",
    Situation.NOTHING_TO_DO: "",
    Situation.JOB_WAITING_LASER_OFF: "",
    Situation.JOB_WAITING_LASER_ON: "PEDAL DEAD",
    Situation.ARMED: "PEDAL LIVE",
    Situation.PREVIEW: "PEDAL LIVE: RED DOT ON",
    Situation.HOLDING: "LASER ABOUT TO FIRE",
    Situation.RELEASING: "THE LASER FIRES WHEN YOU LIFT",
    Situation.MARKING: "LASER FIRING",
    Situation.DONE: "",
    Situation.STOPPED: "THE BLANK IS SCRAP",
    Situation.PROBLEM: "",
}

LIFT_ARROWS = frozenset({Situation.RELEASING})
"""Where an up arrow stands at each end of the instruction, on both screens: the hold is done
and lifting the foot engraves (the owner's decision of 2026-11-16). A shape in a place no
other situation uses, so "lift" is never told from "keep holding" or "engraving" by colour;
the band is steady where holding's flashes, and its bar runs down where engraving's fills."""
HOLD_SECONDS = 2.0
"""Full scale of the countdown bar while the pedal is held."""
RELEASE_SECONDS = 3.0
"""Full scale of the countdown bar after the hold: the gate's default ``release_window_s``. A
station set to a shorter window shows a bar that starts part empty."""
WARMUP_SECONDS = 15.0
"""Default full scale of the warm-up countdown bar on the small screen."""
_COUNTDOWN_FULL: dict[Situation, float] = {
    Situation.HOLDING: HOLD_SECONDS,
    Situation.RELEASING: RELEASE_SECONDS,
}
"""The countdown bars that are yellow and have their own full scale; every other one is white
and full until the last ``TIMEOUT_FULL_SCALE_S``."""
TIMEOUT_FULL_SCALE_S = 60.0
"""Full scale of the countdown bar for other timeouts: full until the last minute."""


# --------------------------------------------------------------------------------- text


_THREAD_CACHE = threading.local()


def _font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    """The bundled font at ``size``, laid out by Pillow's basic engine everywhere. Debian's
    Pillow on the Pi has raqm, which places the glyphs differently from the dev PC's Pillow;
    asking for the basic engine draws the same text on both, so what was checked here is
    what the Pi shows. The fonts are Latin only, which the basic engine lays out fully.

    Cached per thread because FreeType faces are not thread-safe and ``_fit`` / ``_big_text``
    probe up to a dozen sizes per frame.
    """
    fonts: dict[tuple[Path, int], ImageFont.FreeTypeFont] | None = getattr(
        _THREAD_CACHE, "fonts", None
    )
    if fonts is None:
        fonts = {}
        _THREAD_CACHE.fonts = fonts
    key = (path, size)
    cached = fonts.get(key)
    if cached is not None:
        return cached
    raw_files: dict[Path, bytes] | None = getattr(_THREAD_CACHE, "font_bytes", None)
    if raw_files is None:
        raw_files = {}
        _THREAD_CACHE.font_bytes = raw_files
    raw = raw_files.get(path)
    if raw is None:
        raw = path.read_bytes()
        if len(raw_files) >= 8:
            raw_files.pop(next(iter(raw_files)))
        raw_files[path] = raw
    loaded = ImageFont.truetype(io.BytesIO(raw), size, layout_engine=ImageFont.Layout.BASIC)
    if len(fonts) >= 128:
        fonts.pop(next(iter(fonts)))
    fonts[key] = loaded
    return loaded


def _line_height(font: ImageFont.FreeTypeFont) -> int:
    ascent, descent = font.getmetrics()
    return ascent + descent


TIGHT = 1.14
"""Line pitch, in ems, for the large instruction. Plex Mono's own (1.3) leaves a third of an
em above capitals. Drawn from the baseline, ``BASELINE`` ems below the top of each line, a
capital starts 0.16 em below the line top and a descender ends 0.08 em above the next one."""
BASELINE = 0.86


def _step(font: ImageFont.FreeTypeFont, leading: float | None) -> int:
    return _line_height(font) if leading is None else math.ceil(font.size * leading)


def _clean(text: str) -> str:
    """Text the bundled font can draw: control characters dropped, the rest as "?"."""
    out = []
    for ch in text:
        code = ord(ch)
        if ch in "\t\r\n":
            out.append(" ")
        elif code < 32 or 127 <= code < 160:
            continue
        elif code <= 255 or ch in _EXTRA_CHARACTERS:
            out.append(ch)
        else:
            out.append("?")
    return " ".join("".join(out).split())


def _shorten(text: str, font: ImageFont.FreeTypeFont, width: float) -> str:
    """``text``, cut and ended with an ellipsis if it is wider than ``width``."""
    if font.getlength(text) <= width:
        return text
    if font.getlength("…") > width:
        return ""
    while text and font.getlength(text.rstrip() + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: float) -> list[str]:
    """Greedy word wrap. A word wider than ``width`` stays on a line of its own."""
    lines: list[str] = []
    line = ""
    for word in text.split():
        candidate = f"{line} {word}" if line else word
        if not line or font.getlength(candidate) <= width:
            line = candidate
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _fits(
    blocks: Sequence[str],
    font: ImageFont.FreeTypeFont,
    width: float,
    height: float,
    *,
    max_lines: int,
    leading: float | None,
) -> list[list[str]] | None:
    wrapped = [_wrap(block, font, width) for block in blocks]
    if any(len(lines) > max_lines for lines in wrapped):
        return None
    if any(font.getlength(line) > width for lines in wrapped for line in lines):
        return None
    if sum(len(lines) for lines in wrapped) * _step(font, leading) > height:
        return None
    return wrapped


def _fit(
    blocks: Sequence[str],
    path: Path,
    width: float,
    height: float,
    *,
    max_lines: int,
    max_size: int,
    min_size: int,
    leading: float | None = None,
) -> tuple[ImageFont.FreeTypeFont, list[list[str]]]:
    """The largest font size (by halving) at which every block wraps into at most
    ``max_lines`` lines and they all fit in ``width`` x ``height``. If even ``min_size`` is
    too big, lines are dropped and the last one kept ends with an ellipsis."""
    best: tuple[ImageFont.FreeTypeFont, list[list[str]]] | None = None
    low, high = min_size, max(min_size, max_size)
    while low <= high:
        size = (low + high) // 2
        font = _font(path, size)
        wrapped = _fits(blocks, font, width, height, max_lines=max_lines, leading=leading)
        if wrapped is None:
            high = size - 1
        else:
            best, low = (font, wrapped), size + 1
    if best is not None:
        return best
    font = _font(path, min_size)
    budget = max(1, int(height // _step(font, leading)))
    out: list[list[str]] = []
    for block in blocks:
        lines = _wrap(block, font, width)
        keep = min(len(lines), max_lines, budget)
        if keep <= 0:
            break
        kept = lines[:keep]
        if keep < len(lines):
            kept[-1] = _shorten(" ".join(lines[keep - 1 :]) + " …", font, width)
        out.append([_shorten(line, font, width) for line in kept])
        budget -= keep
    return font, out


def _draw_lines(
    draw: ImageDraw.ImageDraw,
    lines: Sequence[str],
    font: ImageFont.FreeTypeFont,
    box: tuple[int, int, int, int],
    fill: RGB,
    *,
    center: bool = False,
    top: int | None = None,
    leading: float | None = None,
) -> int:
    """Draws lines in ``box``, centred both ways if ``center``; returns the y below them.

    With ``leading`` the lines are ``leading`` ems apart and drawn from their baselines."""
    x0, y0, x1, y1 = box
    step = _step(font, leading)
    y = top if top is not None else y0
    if center:
        y = y0 + (y1 - y0 - step * len(lines)) // 2
    for line in lines:
        x = x0 + (x1 - x0 - font.getlength(line)) / 2 if center else x0
        if leading is None:
            draw.text((x, y), line, font=font, fill=fill, anchor="la")
        else:
            draw.text((x, y + round(font.size * BASELINE)), line, font=font, fill=fill, anchor="ls")
        y += step
    return y


# --------------------------------------------------------------------------- the frame


def _status_strip(status: StationStatus) -> str:
    """Queue length, whether the laser's controller is on USB (not whether it has power),
    and whether the backend answers."""
    backend = {None: "NOT YET", True: "OK", False: "NOT REACHED"}[status.backend_ok]
    laser = "YES" if status.laser_connected else "NO"
    return f"QUEUE {status.queue_length} · LASER USB {laser} · BACKEND {backend}"


def _blank_line(status: StationStatus, materials: Mapping[str, MaterialProfile]) -> str:
    if status.job is None:
        return ""
    profile = materials.get(status.job.material)
    if profile is None or profile.lamp not in ("gold", "black"):
        return f"UNKNOWN BLANK: {status.job.material}"
    return f"BLANK: {profile.display_name}"


def _seconds(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f} s"
    if seconds < 100:
        return f"{math.ceil(seconds)} s"
    return f"{math.ceil(seconds / 60)} min"


def _bar(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    fraction: float,
    label: str,
    *,
    color: RGB,
    font: ImageFont.FreeTypeFont,
) -> None:
    """A label and a bar filled to ``fraction`` (0..1) of its length."""
    x0, y0, x1, y1 = box
    label = _shorten(label, font, (x1 - x0) * 0.45)
    draw.text((x0, (y0 + y1) / 2), label, font=font, fill=color, anchor="lm")
    left = x0 + int(font.getlength(label)) + max(6, (y1 - y0) // 2)
    if left >= x1 - 4:
        return
    line = max(2, (y1 - y0) // 10)
    draw.rectangle((left, y0, x1 - 1, y1 - 1), outline=color, width=line)
    inner = (x1 - 1 - line) - (left + line)
    filled = round(inner * min(max(fraction, 0.0), 1.0))
    if filled > 0:
        draw.rectangle(
            (left + line, y0 + line, left + line + filled - 1, y1 - 1 - line), fill=color
        )


def _up_arrow(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], color: RGB) -> None:
    """A solid arrow pointing up, filling ``box`` (x0, y0, x1, y1): a head as wide as the box
    and a stem half as wide, down to the bottom."""
    x0, y0, x1, y1 = box
    width = x1 - x0
    if width < 4 or y1 - y0 < 6:
        return
    head = min(y1 - y0, round(width * 0.9))
    middle = (x0 + x1) / 2
    draw.polygon([(middle, y0), (x1 - 1, y0 + head), (x0, y0 + head)], fill=color)
    stem = max(1, width // 4)
    if y0 + head < y1 - 1:
        draw.rectangle(
            (round(middle - stem), y0 + head, round(middle + stem) - 1, y1 - 1), fill=color
        )


def _arrow_boxes(
    box: tuple[int, int, int, int], *, share: float
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int], tuple[int, int, int, int]]:
    """``box`` split for the lift arrows: (left arrow, the text between, right arrow). Each
    arrow is ``share`` of the box's width, at most half its height, and centred in height."""
    x0, y0, x1, y1 = box
    height = y1 - y0
    width = max(4, min(round((x1 - x0) * share), height // 2))
    gap = max(3, width // 4)
    tall = min(height - 2 * gap, width * 2)
    top = y0 + (height - tall) // 2
    left = (x0 + gap, top, x0 + gap + width, top + tall)
    right = (x1 - gap - width, top, x1 - gap, top + tall)
    return left, (left[2] + gap, y0, right[0] - gap, y1), right


def render_frame(
    status: StationStatus,
    *,
    size: tuple[int, int] = (480, 320),
    thumbnail: Image.Image | None = None,
    materials: Mapping[str, MaterialProfile],
    blink_on: bool = True,
) -> Image.Image:
    """The screen for a status: pure, an RGB image of ``size``.

    From the top: the instruction (``status.message``; "PROBLEM N" for a problem) as large
    as fits in at most two lines; a line from the mode that says whether the pedal is live
    and the laser about to fire or firing; the job's label, order reference and blank; the
    thumbnail of the engraving on the blank, if given; a progress bar while engraving or a
    countdown bar for a timeout or the hold; and a small strip with the queue length, the
    laser's USB link and the backend. For a problem: its number, sentence and action from
    ``problems.PROBLEMS``. ``blink_on`` is the screen's own blink phase; the caller turns it
    about once a second. Only the hold uses it: the instruction flashes.
    """
    w, h = size
    image = Image.new("RGB", size, BLACK)
    draw = ImageDraw.Draw(image)
    situation = situation_for(status)
    problem = shown_problem(status)
    margin = max(4, round(min(w, h) * 0.03))
    gap = max(2, round(h * 0.02))

    # A problem gets a yellow frame round the screen; everything else sits inside it.
    if situation is Situation.PROBLEM and problem is not None:
        line = max(2, margin // 2)
        edge = margin // 2
        draw.rectangle((edge, edge, w - 1 - edge, h - 1 - edge), outline=YELLOW, width=line)
        margin = edge + line + max(3, margin // 2)
        instruction = f"PROBLEM {PROBLEMS[problem].flashes}"
    else:
        instruction = _clean(status.message) or FALLBACK_MESSAGE[situation]

    # The instruction band.
    fg, bg = INSTRUCTION_STYLE[situation]
    if situation is Situation.HOLDING and not blink_on:
        fg, bg = bg, fg
    band = (margin, margin, w - margin, margin + round(h * 0.42))
    if bg != BLACK:
        draw.rectangle((band[0], band[1], band[2] - 1, band[3] - 1), fill=bg)
    pad = max(4, round(h * 0.03))
    text_box = (band[0] + pad, band[1], band[2] - pad, band[3])
    if situation in LIFT_ARROWS:
        left, text_box, right = _arrow_boxes(text_box, share=0.11)
        _up_arrow(draw, left, fg)
        _up_arrow(draw, right, fg)
    font, lines = _fit(
        [instruction],
        BOLD,
        text_box[2] - text_box[0],
        band[3] - band[1] - pad,
        max_lines=2,
        max_size=round(h * 0.4),
        min_size=round(h * 0.07),
        leading=TIGHT,
    )
    _draw_lines(
        draw,
        lines[0] if lines else [],
        font,
        text_box,
        fg,
        center=True,
        leading=TIGHT,
    )

    # The status strip at the bottom.
    strip_font, strip = _fit(
        [_status_strip(status)],
        REGULAR,
        w - 2 * margin,
        h,
        max_lines=1,
        max_size=max(11, round(h * 0.055)),
        min_size=9,
    )
    strip_top = h - margin - _line_height(strip_font)
    _draw_lines(
        draw, strip[0] if strip else [], strip_font, (margin, strip_top, w, h), GREY, top=strip_top
    )

    # A progress or countdown bar above it.
    bottom = strip_top - gap
    bar_font = _font(BOLD, max(11, round(h * 0.06)))
    bar_box = (margin, bottom - round(h * 0.08), w - margin, bottom)
    if situation is Situation.MARKING and status.progress is not None:
        label = f"{round(status.progress * 100)} %"
        if status.seconds_left is not None:
            label += f" {_seconds(status.seconds_left)}"
        _bar(draw, bar_box, status.progress, label, color=WHITE, font=bar_font)
        bottom = bar_box[1] - gap
    elif status.seconds_left is not None and situation is not Situation.PROBLEM:
        full = _COUNTDOWN_FULL.get(situation, TIMEOUT_FULL_SCALE_S)
        color = YELLOW if situation in _COUNTDOWN_FULL else WHITE
        _bar(
            draw,
            bar_box,
            status.seconds_left / full,
            _seconds(status.seconds_left),
            color=color,
            font=bar_font,
        )
        bottom = bar_box[1] - gap

    # The middle: the problem's sentence and action, or the state line, the job and blank.
    middle = (margin, band[3] + gap, w - margin, bottom)
    if situation is Situation.PROBLEM and problem is not None:
        text = PROBLEMS[problem]
        font, blocks = _fit(
            [text.sentence, f"DO: {text.action}"],
            REGULAR,
            middle[2] - middle[0],
            middle[3] - middle[1],
            max_lines=6,
            max_size=round(h * 0.075),
            min_size=10,
        )
        y = middle[1]
        for block, color in zip(blocks, (WHITE, YELLOW), strict=False):
            y = _draw_lines(draw, block, font, middle, color, top=y)
        return image

    rows: list[tuple[str, Path, RGB]] = []
    if STATE_LINE[situation]:
        rows.append((STATE_LINE[situation], BOLD, YELLOW))
    if status.warming_up and situation in (Situation.ARMED, Situation.PREVIEW):
        rows.append(("WARMING UP: NO ENGRAVING YET", BOLD, YELLOW))
    if problem is not None:  # a problem while the pedal is live: the lamps show the pedal
        rows.append(
            (f"PROBLEM {PROBLEMS[problem].flashes}: {PROBLEMS[problem].sentence}", REGULAR, YELLOW)
        )
    first_beside_picture = len(rows)  # the lines about the pedal and the beam: full width
    if status.job is not None:
        reference = f"{_clean(status.job.label)}  {_clean(status.job.order_ref)}".strip()
        rows.append((reference, BOLD, WHITE))
        rows.append((_clean(_blank_line(status, materials)), REGULAR, WHITE))
    if not rows:
        return image
    size_px = max(10, min(round(h * 0.075), int((middle[3] - middle[1]) / len(rows) / 1.32)))
    step = _line_height(_font(BOLD, size_px))
    right = middle[2]
    picture_top = middle[1] + first_beside_picture * step
    if thumbnail is not None:
        side = min(middle[3] - picture_top, (middle[2] - middle[0]) * 2 // 5)
        if side > 8:
            picture = thumbnail.convert("RGB")
            picture.thumbnail((side - 4, side - 4))
            px = middle[2] - side + (side - picture.width) // 2
            py = picture_top + (side - picture.height) // 2
            image.paste(picture, (px, py))
            draw.rectangle(
                (px - 2, py - 2, px + picture.width + 1, py + picture.height + 1),
                outline=WHITE,
                width=2,
            )
            right = middle[2] - side - gap
    y = middle[1]
    for index, (text, path, color) in enumerate(rows):
        if y + step > middle[3]:
            break
        font = _font(path, size_px)
        width = (right if index >= first_beside_picture else middle[2]) - middle[0]
        draw.text((middle[0], y), _shorten(text, font, width), font=font, fill=color, anchor="la")
        y += step
    return image


# ----------------------------------------------------------------------- the operator card

BLINK_WORDS: dict[Blink, str] = {
    Blink.OFF: "-",
    Blink.ON: "ON",
    Blink.SLOW: "slow blink",
    Blink.FAST: "fast blink",
    Blink.HEARTBEAT: "1 flash / 4 s",
    Blink.HEARTBEAT2: "2 flashes / 4 s",
}
BEEP_WORDS: dict[str, str] = {
    "": "",
    "short": "short beep",
    "double": "two beeps",
    "long": "long beep",
    "tick": "ticking",
    "lift": "fast beeping",
}
ALL_DARK = "All dark: the Pi is off or the station has stopped"


def lamp_legend() -> list[tuple[str, str, str, str, str]]:
    """The card's lamp legend, generated from ``indicator.LAMP_TABLE``, the backend-silent
    rule and ``frame_for(None)``: (what is happening, GOLD/BLACK, LASER, OK, buzzer).

    When some rows show a problem's count while the pedal is live
    (``LampRow.live_problem_count``), one more row says so, right after the problem row."""
    rows = []
    problem_beep = indicator.LAMP_TABLE[Situation.PROBLEM].beep
    live = [r for r in indicator.LAMP_TABLE.values() if r.live_problem_count]
    for row in indicator.LAMP_TABLE.values():
        laser = "N flashes" if row.laser_counts_problem else BLINK_WORDS[row.laser]
        rows.append(
            (
                row.situation,
                BLINK_WORDS[row.job],
                laser,
                BLINK_WORDS[row.ok],
                BEEP_WORDS.get(row.beep, row.beep),
            )
        )
        if row.laser_counts_problem and live:
            jobs = dict.fromkeys(BLINK_WORDS[r.job] for r in live)  # in order, no repeats
            oks = dict.fromkeys(BLINK_WORDS[r.ok] for r in live)
            rows.append(
                (
                    indicator.LIVE_PROBLEM_SITUATION,
                    " or ".join(jobs),
                    "N flashes",
                    " or ".join(oks),
                    BEEP_WORDS.get(problem_beep, problem_beep),
                )
            )
    for single, double in indicator.BACKEND_SILENT_OK.items():
        rows.append(
            (
                f"{indicator.BACKEND_SILENT_SITUATION} (instead of {BLINK_WORDS[single]})",
                "as above",
                "as above",
                BLINK_WORDS[double],
                "",
            )
        )
    dark = indicator.frame_for(None, {})
    rows.append(
        (ALL_DARK, BLINK_WORDS[dark.gold], BLINK_WORDS[dark.laser], BLINK_WORDS[dark.ok], "")
    )
    return rows


@dataclass(frozen=True)
class CardSection:
    """One block of the operator card."""

    title: str
    rows: tuple[tuple[str, ...], ...] = ()
    kind: str = "table"
    """"checks" (a box to tick, text), "steps" (number, text), "banner" (the title in a
    box) or "table" (``header`` and ``widths``)."""
    header: tuple[str, ...] = ()
    widths: tuple[float, ...] = ()
    """Each column's share of the width."""
    half: bool = False
    """Two half sections in a row sit side by side."""


JOB_STEPS: tuple[tuple[str, str], ...] = (
    ("Blank in the jig, with the laser off.", ""),
    ("Goggles on.", ""),
    ("Laser on.", ""),
    ("Tap the pedal: the red outline runs.", "TAP: RED BOX"),
    ("Hold the pedal two seconds, until it says lift.", "HOLD 2 SEC"),
    ("Lift your foot: it engraves.", "LIFT: ENGRAVE"),
    ("Laser off, part out.", ""),
)
"""The ordinary job, as the card says it, and the pedal gestures in it as the small screen's
"how" page says them (empty: not a gesture). Since the owner's decision of 2026-11-16 the job
is tap, hold two seconds, lift: the laser fires on the release after the completed hold. "Laser
on" is no longer one of the "how" page's lines, which hold at most four."""
STOP_RULE = ("ANY PRESS WHILE ENGRAVING STOPS IT.", "ANY PRESS: STOP")
"""The card's banner and the same rule on the small screen."""
GESTURES: tuple[str, ...] = (*(short for _long, short in JOB_STEPS if short), STOP_RULE[1])
"""The small screen's "how" page: at most four short lines, from the card's own data."""


def operator_card_text(materials: Mapping[str, MaterialProfile]) -> list[CardSection]:
    """Everything the operator card says, in order. ``render_operator_card`` draws exactly
    this; the lamps and problems come from the code's own tables."""
    checks = (
        "Lens marked 110 fitted",
        "Red dots overlap on the blank",
        "Emergency stop out",
        "Pedal plugged in",
        "Fan on",
        "Door shut",
    )
    steps = tuple(text for text, _short in JOB_STEPS)
    blanks = tuple(
        (
            profile.lamp.upper() if profile.lamp in ("gold", "black") else "GOLD + BLACK",
            profile.display_name,
            "settings tried" if profile.calibrated else "settings not tried yet",
        )
        for _name, profile in sorted(materials.items())
    )
    problems = tuple(
        (str(text.flashes), text.sentence, text.action)
        for text in sorted(PROBLEMS.values(), key=lambda text: text.flashes)
    )
    return [
        CardSection("BEFORE THE LASER IS ON", tuple(("", c) for c in checks), "checks", half=True),
        CardSection(
            "AN ORDINARY JOB",
            tuple((str(i), s) for i, s in enumerate(steps, 1)),
            "steps",
            half=True,
        ),
        CardSection(STOP_RULE[0], kind="banner"),
        CardSection(
            "THE LAMPS",
            tuple(lamp_legend()),
            header=("WHAT IS HAPPENING", "GOLD/BLACK", "LASER", "OK", "BUZZER"),
            widths=(0.37, 0.15, 0.15, 0.19, 0.14),
        ),
        CardSection(
            "WHICH BLANK: ITS LAMP SAYS LOAD IT",
            blanks,
            header=("LAMP", "BLANK", ""),
            widths=(0.22, 0.43, 0.35),
        ),
        CardSection(
            "PROBLEMS: LASER LAMP FLASHES N TIMES, PAUSES, REPEATS",
            problems,
            header=("N", "WHAT IS WRONG", "WHAT YOU DO"),
            widths=(0.07, 0.40, 0.53),
        ),
    ]


@dataclass(frozen=True)
class _CardFonts:
    title: ImageFont.FreeTypeFont
    heading: ImageFont.FreeTypeFont
    body: ImageFont.FreeTypeFont
    bold: ImageFont.FreeTypeFont
    small: ImageFont.FreeTypeFont
    small_bold: ImageFont.FreeTypeFont


def _card_fonts(width: int, scale: float) -> _CardFonts:
    def px(share: float) -> int:
        return max(8, round(width * share * scale))

    return _CardFonts(
        title=_font(BOLD, px(0.044)),
        heading=_font(BOLD, px(0.025)),
        body=_font(REGULAR, px(0.021)),
        bold=_font(BOLD, px(0.021)),
        small=_font(REGULAR, px(0.0185)),
        small_bold=_font(BOLD, px(0.0185)),
    )


def _draw_list(
    draw: ImageDraw.ImageDraw, section: CardSection, span: tuple[int, int], y: int, f: _CardFonts
) -> int:
    x0, x1 = span
    y = _draw_lines(draw, [section.title], f.heading, (x0, y, x1, y), BLACK, top=y)
    step = _line_height(f.body)
    marker = round(step * 0.9)
    for first, text in section.rows:
        if section.kind == "checks":
            side = round(step * 0.55)
            top = y + (step - side) // 2
            draw.rectangle((x0, top, x0 + side, top + side), outline=BLACK, width=3)
        else:
            draw.text((x0, y), first, font=f.bold, fill=BLACK, anchor="la")
        lines = _wrap(text, f.body, x1 - x0 - marker)
        y = _draw_lines(draw, lines, f.body, (x0 + marker, y, x1, y), BLACK, top=y)
    return y


def _draw_table(
    draw: ImageDraw.ImageDraw, section: CardSection, span: tuple[int, int], y: int, f: _CardFonts
) -> int:
    x0, x1 = span
    y = _draw_lines(draw, [section.title], f.heading, (x0, y, x1, y), BLACK, top=y)
    pad = max(4, _line_height(f.small) // 5)
    edges = [x0]
    for share in section.widths:
        edges.append(edges[-1] + round((x1 - x0) * share))
    edges[-1] = x1
    for index, row in enumerate((section.header, *section.rows)):
        font = f.small_bold if index == 0 else f.small
        cells = [
            _wrap(cell, font, edges[i + 1] - edges[i] - 2 * pad) or [""]
            for i, cell in enumerate(row)
        ]
        height = max(len(lines) for lines in cells) * _line_height(font) + pad
        for i, cell_lines in enumerate(cells):
            left, right = edges[i] + pad, edges[i + 1] - pad
            shortened = [_shorten(line, font, right - left) for line in cell_lines]
            _draw_lines(draw, shortened, font, (left, y, right, y), BLACK, top=y + pad // 2)
        y += height
        draw.line((x0, y, x1, y), fill=BLACK, width=3 if index == 0 else 1)
    return y


def _draw_card(
    draw: ImageDraw.ImageDraw,
    sections: Sequence[CardSection],
    size: tuple[int, int],
    scale: float,
) -> int:
    """Draws the card; returns the y below the last line."""
    w, _h = size
    f = _card_fonts(w, scale)
    margin = round(w * 0.06)
    space = round(_line_height(f.body) * 0.8)
    x0, x1 = margin, w - margin
    y = margin
    y = _draw_lines(draw, ["LASER STATION"], f.title, (x0, y, x1, y), BLACK, top=y)
    note = "Class 4 laser, invisible beam. Goggles on from laser on to laser off."
    lines = _wrap(note, f.bold, x1 - x0)
    y = _draw_lines(draw, lines, f.bold, (x0, y, x1, y), BLACK, top=y)
    y += space // 2
    draw.line((x0, y, x1, y), fill=BLACK, width=4)
    y += space

    index = 0
    while index < len(sections):
        section = sections[index]
        if section.half and index + 1 < len(sections) and sections[index + 1].half:
            middle = (x0 + x1) // 2
            gutter = space
            left = _draw_list(draw, section, (x0, middle - gutter // 2), y, f)
            right = _draw_list(draw, sections[index + 1], (middle + gutter // 2, x1), y, f)
            y = max(left, right) + space
            index += 2
            continue
        if section.kind == "banner":
            height = _line_height(f.heading) + space
            draw.rectangle((x0, y, x1, y + height), outline=BLACK, width=5)
            _draw_lines(
                draw,
                [_shorten(section.title, f.heading, x1 - x0 - space)],
                f.heading,
                (x0, y, x1, y + height),
                BLACK,
                center=True,
            )
            y += height + space
        elif section.kind == "table":
            y = _draw_table(draw, section, (x0, x1), y, f) + space
        else:
            y = _draw_list(draw, section, (x0, x1), y, f) + space
        index += 1
    return y - space


def render_operator_card(
    materials: Mapping[str, MaterialProfile], *, size: tuple[int, int] = (1240, 1754)
) -> Image.Image:
    """The card printed and kept at the machine, black on white, portrait.

    The default size is the contract's (1240 x 1754 pixels): A5 at about 213 dpi. Everything
    on it comes from ``operator_card_text``. The text starts large and is made smaller step
    by step until everything fits.
    """
    w, h = size
    margin = round(w * 0.06)
    card = Image.new("RGB", size, WHITE)
    sections = operator_card_text(materials)
    for step in range(30):
        card = Image.new("RGB", size, WHITE)
        bottom = _draw_card(ImageDraw.Draw(card), sections, size, 1.3 * 0.96**step)
        if bottom <= h - margin:
            break
    return card


# ----------------------------------------------------------------------- the small screen

PAGES = ("now", "job", "how", "wifi", "about")
"""The small screen's pages in the order its button A steps through them. "now" is the main
page; ``ui.buttons.Pages`` chooses which one is shown."""

SMALL_TEXT_MIN_PX = 18
"""The smallest font on the small screen. IBM Plex Mono's capitals are 0.698 em, so 12.6 px:
1.3 mm on the Mini PiTFT, whose 240 pixels are 25 mm."""
SMALL_INSTRUCTION_MIN_CAP_PX = 24
"""In landscape the main instruction's capitals are at least this tall (2.5 mm)."""
_SMALL_INSTRUCTION_MIN_PX = 35
"""The font size whose capitals are 24.4 px."""
_SMALL_INSTRUCTION_MAX_PX = 80
"""The largest headline font: a short word ("LIFT", "HOLD", "DONE") grows until its box is
full, up to capitals of 56 px (5.8 mm)."""
_SMALL_LEADING = 1.1
"""Line pitch, in ems, of the small screen's own text. It is all capitals (0.7 em), so a
tenth of an em more than the font leaves a clear gap."""
_SMALL_MARGIN = 6
ORANGE: RGB = (255, 150, 0)  # contrast 9.6 against black
RED: RGB = (255, 110, 110)  # contrast 7.7 against black; only the red box's own outline
LANDSCAPE_SIZE = (240, 135)


class Look(str, Enum):  # noqa: UP042  as Situation
    """The "now" page's own shape for each situation (2026-11-18: the screen became the
    station's only indicator, the owner's decision; there are no lamps and no buzzer).

    Laser goggles tint every colour, so no two looks that can follow each other are told
    apart by colour: they differ in grey and at a glance, by where the light is. The
    headline's words say the same; colour is a bonus."""

    CALM = "calm"
    """Words only: starting, nothing to do, a job being prepared, with the laser off."""
    BLANK = "blank"
    """A tile in the blank's own colour, round "LOAD GOLD": a job waits for its blank."""
    DEAD = "dead"
    """A dashed frame and a slashed circle: the laser is on and the pedal is dead."""
    LIVE = "live"
    """A thick bar down each side: the pedal is live."""
    RED_BOX = "red_box"
    """The side bars and a dashed red box beside the words: the red box traces."""
    HOLD = "hold"
    """The side bars, the seconds left as one large figure, and a row of cells that fill one
    by one but never all: the hold."""
    LIFT = "lift"
    """The whole screen lit, an up arrow at each end of "LIFT": the hold is done, and lifting
    the foot engraves."""
    FIRING = "firing"
    """Hazard stripes along the top and the bottom: the laser fires."""
    DONE = "done"
    """The dashed frame and a tick: finished well; the pedal is dead."""
    STOPPED = "stopped"
    """The dashed frame and a solid square: stopped with the pedal; the pedal is dead."""
    PROBLEM = "problem"
    """A yellow frame round "PROBLEM N" and its sentence."""


SMALL_LOOK: dict[Situation, Look] = {
    Situation.STARTING: Look.CALM,
    Situation.NOTHING_TO_DO: Look.CALM,
    Situation.JOB_WAITING_LASER_OFF: Look.BLANK,
    Situation.JOB_WAITING_LASER_ON: Look.DEAD,
    Situation.ARMED: Look.LIVE,
    Situation.PREVIEW: Look.RED_BOX,
    Situation.HOLDING: Look.HOLD,
    Situation.RELEASING: Look.LIFT,
    Situation.MARKING: Look.FIRING,
    Situation.DONE: Look.DONE,
    Situation.STOPPED: Look.STOPPED,
    Situation.PROBLEM: Look.PROBLEM,
}
"""Each situation's look; ``small_look`` makes the two exceptions. The look follows the mode,
never the words: a live pedal always looks live, also while its words say "LASER OFF AND
ON" or "HELD TOO LONG"."""

# The headline of the "now" page: one or two big words that name the situation, from the
# mode, never the station's whole sentence (``small_instruction`` adds what the mode alone
# cannot say).
SMALL_INSTRUCTION: dict[Situation, str] = {
    Situation.STARTING: "STARTING",
    Situation.NOTHING_TO_DO: "NO JOB",
    Situation.JOB_WAITING_LASER_OFF: "LOAD BLANK",
    Situation.JOB_WAITING_LASER_ON: "PEDAL DEAD",
    Situation.ARMED: "PEDAL LIVE",
    Situation.PREVIEW: "RED BOX ON",
    Situation.HOLDING: "HOLD",
    Situation.RELEASING: "LIFT",
    Situation.MARKING: "ENGRAVING",
    Situation.DONE: "DONE",
    Situation.STOPPED: "STOPPED",
    Situation.PROBLEM: "PROBLEM",
}

# The line under the headline, in parts: what to do next, from the mode. The hold has none:
# its count and its cells say it.
SMALL_STATE_LINE: dict[Situation, tuple[str, ...]] = {
    Situation.STARTING: (),
    Situation.NOTHING_TO_DO: (),
    Situation.JOB_WAITING_LASER_OFF: ("BLANK, THEN LASER ON",),
    Situation.JOB_WAITING_LASER_ON: ("LASER OFF AND ON",),
    Situation.ARMED: ("TAP: RED BOX",),
    Situation.PREVIEW: ("HOLD, THEN LIFT",),
    Situation.HOLDING: (),
    Situation.RELEASING: ("TO ENGRAVE",),
    Situation.MARKING: ("LASER FIRING",),
    Situation.DONE: ("LASER OFF, PART OUT",),
    Situation.STOPPED: ("LASER OFF", "BLANK IS SCRAP"),
    Situation.PROBLEM: (),
}

HOLD_CELLS = 8
"""The hold's row of cells: one fills for each eighth of the hold, a quarter of a second
at 2 s, which is how often the station's screen thread draws a hold (``SCREEN_FAST_S``).
The last one never fills: the hold never looks complete, so the moment to lift is the
change to the LIFT page, not a bar arriving at its end."""

# The headline's and the lines' colours in each look. Yellow asks for an action; on the
# lift page everything is black on yellow.
_LOOK_COLORS: dict[Look, tuple[RGB, RGB]] = {
    Look.CALM: (WHITE, GREY),
    Look.BLANK: (WHITE, YELLOW),  # the headline takes the tile's own colour (_TILE_COLORS)
    Look.DEAD: (WHITE, YELLOW),
    Look.LIVE: (YELLOW, YELLOW),
    Look.RED_BOX: (YELLOW, YELLOW),
    Look.HOLD: (YELLOW, YELLOW),
    Look.LIFT: (BLACK, BLACK),
    Look.FIRING: (WHITE, YELLOW),
    Look.DONE: (WHITE, YELLOW),
    Look.STOPPED: (WHITE, YELLOW),
    Look.PROBLEM: (YELLOW, WHITE),
}
_LIVE_LOOKS = frozenset({Look.LIVE, Look.RED_BOX, Look.HOLD})
"""The looks of a live pedal: a thick bar down each side. Bars, not a frame: the height is
what two lines of large words and two status lines need."""
_BAR_W = 7
_DASHED = frozenset({Look.DEAD, Look.DONE, Look.STOPPED})
"""The looks of a laser that is on with the pedal dead: a dashed frame round the screen."""
_THIN_W = 3
"""The dashed frame of a dead pedal and the yellow frame of a problem."""
_STRIPE_H = 12
"""The hazard stripes' height while the laser fires."""
_STRIPE_PERIOD = 16
_ICONS = frozenset({Look.RED_BOX, Look.DEAD, Look.DONE, Look.STOPPED})
"""The looks with a sign beside the headline: the red box, a slashed circle, a tick, a
square. The sign gives way where the headline would otherwise be smaller than
``_SMALL_INSTRUCTION_MIN_PX``."""
_ICON_MAX = 56

# The "now" page's tile for a waiting job: (face, words), the blank's own colour.
_TILE_COLORS: dict[str, tuple[RGB, RGB]] = {
    "gold": ((214, 170, 70), BLACK),  # contrast 9.7
    "black": ((40, 40, 40), WHITE),  # contrast 14.7
}
_UNKNOWN_TILE: tuple[RGB, RGB] = ((80, 80, 80), WHITE)  # contrast 8.1

# The blank in the job's picture: (face, marks) for each lamp; anything else is grey.
BLANK_COLORS: dict[str, tuple[RGB, RGB]] = {
    "gold": ((214, 170, 70), (60, 40, 10)),
    "black": ((40, 40, 40), (235, 235, 235)),
}
UNKNOWN_BLANK_COLORS: tuple[RGB, RGB] = ((130, 130, 130), (0, 0, 0))
MAX_PICTURE_PATHS = 20_000
"""A plan with more paths than this is drawn from an even sample of them: dense hatching
looks the same at this size, and the picture stays quick."""
MAX_PICTURE_POINTS = 20_000
"""The most points the job's picture draws in all, whatever the plan holds (up to a million):
each costs a few microseconds of Python in the station's own process, and on the Pi a
million took 3.4 s and slowed the laser loop. Paths and the points along them are sampled
evenly (``_picture_paths``)."""

Box = tuple[int, int, int, int]
"""(x0, y0, x1, y1) in pixels."""


@dataclass(frozen=True)
class AboutStation:
    """What the "about" page says that is not in the status."""

    station_id: str
    release: str
    """The release folder's name (``deploy.ps1``: date, time and commit) or the version."""
    mode: str
    """"simulated" or "hardware"."""


def _upper(text: str) -> str:
    return _clean(text).upper()


_PEDAL_LIVE = (Situation.ARMED, Situation.PREVIEW)
_WAITING = (Situation.JOB_WAITING_LASER_OFF, Situation.JOB_WAITING_LASER_ON)


def _preparing(status: StationStatus) -> bool:
    """A job still being prepared: switching the laser on (or off and on) would not arm it."""
    return status.job is not None and status.job.state is JobState.QUEUED


def small_look(status: StationStatus) -> Look:
    """The "now" page's look (``SMALL_LOOK``): from the mode, never from the words. A job
    still being prepared with the laser off has no blank to load yet, so it looks calm;
    nothing to do with the laser on looks like any other dead pedal."""
    situation = situation_for(status)
    if situation is Situation.JOB_WAITING_LASER_OFF and _preparing(status):
        return Look.CALM
    if situation is Situation.NOTHING_TO_DO and status.mode is StationMode.NOT_ARMED:
        return Look.DEAD
    return SMALL_LOOK[situation]


def small_instruction(status: StationStatus, materials: Mapping[str, MaterialProfile]) -> str:
    """The small screen's headline: one or two big words, from the situation.

    While the pedal is live, what keeps it from doing what it normally does comes first, as
    the station's own message has it: a pedal ignored since arming or read too slowly
    ("LASER OFF AND ON"), then a hold that did not engrave ("NOT ENGRAVED", or "HELD TOO
    LONG" when the foot stayed down past the release window, for the few seconds the
    station keeps ``status.notice``). A waiting job names its blank ("LOAD GOLD")."""
    situation = situation_for(status)
    problem = shown_problem(status)
    if situation is Situation.PROBLEM and problem is not None:
        return f"PROBLEM {PROBLEMS[problem].flashes}"
    if situation in _PEDAL_LIVE:
        if status.pedal_ignored or status.pedal_read_slowly:
            return "LASER OFF AND ON"
        if status.warming_up:
            return "WARMING UP"
        if status.notice == indicator.HELD_TOO_LONG_NOTICE:
            return "HELD TOO LONG"
        if status.notice:
            return "NOT ENGRAVED"
    if situation is Situation.STARTING and "stopping" in status.message.lower():
        return "STOPPING"
    if situation in _WAITING and _preparing(status):
        return "PREPARING"  # switching the laser off and on would not arm it yet
    if situation is Situation.JOB_WAITING_LASER_OFF and status.job is not None:
        lamp = indicator.job_lamp(status, materials)
        return f"LOAD {lamp.upper()}" if lamp else "LOAD BLANK"
    return SMALL_INSTRUCTION[situation]


def _small_line(status: StationStatus) -> tuple[str, ...]:
    """The line under the headline, in parts: what to do (``SMALL_STATE_LINE``). When the
    headline is a notice ("HELD TOO LONG") or "WARMING UP", the mode's own words instead,
    so the live pedal and the red box are still named."""
    situation = situation_for(status)
    if situation in _PEDAL_LIVE and (status.warming_up or status.notice):
        return (SMALL_INSTRUCTION[situation],)
    if situation is Situation.NOTHING_TO_DO and status.mode is StationMode.NOT_ARMED:
        return ("SWITCH LASER OFF",)
    if situation in _WAITING and _preparing(status):
        return ("PEDAL DEAD",) if situation is Situation.JOB_WAITING_LASER_ON else ()
    return SMALL_STATE_LINE[situation]


def _status_parts(status: StationStatus) -> tuple[list[str], list[str]]:
    """The lines under the headline: (those that must show, those shown if they fit).

    Must show: what to do next, or the mode's own words when the headline is a notice or
    "WARMING UP"; and a problem shown while the pedal is live or the laser fires. A pedal that
    is ignored or read too slowly replaces the first two, as in the station's message: what
    counts then is switching the laser off and on. A calm page with nothing else to say says
    whether the laser's controller is on USB. If they fit: the progress and the time left
    (not in the hold or the lift, whose count and bars show it)."""
    situation = situation_for(status)
    problem = shown_problem(status)
    live = situation in _PEDAL_LIVE
    must: list[str] = []
    if live and status.pedal_ignored:
        must += ["PEDAL IGNORED", "FOOT OFF"]
    elif live and status.pedal_read_slowly:
        must.append("PEDAL READ SLOWLY")
    else:
        must += _small_line(status)
    if problem is not None and situation is not Situation.PROBLEM:
        must.append(f"PROBLEM {PROBLEMS[problem].flashes}")
    if not must and small_look(status) is Look.CALM:
        must = ["LASER ON USB" if status.laser_connected else "LASER NOT ON USB"]
    extra = []
    if situation is Situation.MARKING and status.progress is not None:
        extra.append(f"{round(min(max(status.progress, 0.0), 1.0) * 100)} %")
    counted = (Situation.PROBLEM, Situation.HOLDING, Situation.RELEASING)
    if status.seconds_left is not None and situation not in counted:
        extra.append(_seconds(status.seconds_left).upper())
    return must, extra


def small_status_line(status: StationStatus) -> list[str]:
    """The small status lines' parts, most important first (``_status_parts``)."""
    must, extra = _status_parts(status)
    return must + extra


SMALL_STATUS_LINES = {False: 2, True: 4}
"""The most status lines the "now" page gives up its room for, in landscape and in portrait.
Every combination of what must show fits in them (a test checks it); in landscape more
would make the instruction's capitals smaller than 24 px."""


def _status_lines(
    status: StationStatus, font: ImageFont.FreeTypeFont, width: float, most: int = 2
) -> list[str]:
    """One line of status, or up to ``most`` when what must show does not fit on one. A
    part too wide for a line on its own is wrapped at its spaces."""
    must, extra = _status_parts(status)
    lines: list[str] = []
    for part in must:
        if lines and font.getlength(f"{lines[-1]} · {part}") <= width:
            lines[-1] = f"{lines[-1]} · {part}"
        else:
            lines.extend(_wrap(part, font, width))
    lines = lines[:most]
    for part in extra:
        for index, line in enumerate(lines):
            if font.getlength(f"{line} · {part}") <= width:
                lines[index] = f"{line} · {part}"
                break
    return [_shorten(line, font, width) for line in lines]


def hold_count(status: StationStatus, hold_s: float = HOLD_SECONDS) -> int:
    """The hold page's large figure: the whole seconds left until the hold is done (2, then
    1), as the station's own "Keep holding: 2 s" counts them."""
    left = hold_s if status.seconds_left is None else status.seconds_left
    return max(1, math.ceil(round(min(max(left, 0.0), hold_s), 6)))


def hold_cells(status: StationStatus, hold_s: float = HOLD_SECONDS) -> int:
    """How many of the hold's ``HOLD_CELLS`` are filled: one for each eighth of the hold
    that has passed, and never all of them (``HOLD_CELLS``)."""
    if hold_s <= 0:
        return 0
    left = hold_s if status.seconds_left is None else status.seconds_left
    passed = hold_s - min(max(left, 0.0), hold_s)
    return min(HOLD_CELLS - 1, max(0, math.floor(round(passed / hold_s * HOLD_CELLS, 6))))


@dataclass(frozen=True)
class _NowLayout:
    look: Look
    instruction: Box
    """The headline's box: between the lift's arrows, or beside the hold's figure or a sign."""
    bar: Box | None
    """The hold's cells, the lift's release window or the engraving's progress."""
    rest: Box
    """The status lines' box; for a problem, the sentence's."""
    status: tuple[str, ...]
    arrows: tuple[Box, ...] = ()
    """The lift arrows' boxes, at each end of "LIFT"."""
    icon: Box | None = None
    """The hold's figure, the red box, the tick or the square."""
    band: Box | None = None
    """The tile round a waiting job's headline, in the blank's colour."""


def _inner(look: Look, size: tuple[int, int]) -> Box:
    """Inside the look's bars, frame or stripes: where the words, signs and bars go."""
    w, h = size
    m = _SMALL_MARGIN
    if look in _LIVE_LOOKS:  # 220 px between the bars: 20 capitals of the status lines
        side = 1 + _BAR_W + 2
        return (side, m, w - side, h - m)
    if look in _DASHED:
        inset = 1 + _THIN_W + 3
        return (inset, inset, w - inset, h - inset)
    if look is Look.FIRING:
        top = 1 + _STRIPE_H + 4
        return (m, top, w - m, h - top)
    return (m, m, w - m, h - m)


def _large_enough(text: str, box: Box, *, portrait: bool) -> bool:
    """Whether ``text`` fits in ``box`` at the headline's smallest size or larger."""
    font, _blocks = _fit(
        [text],
        BOLD,
        box[2] - box[0],
        box[3] - box[1],
        max_lines=3 if portrait else 2,
        max_size=_SMALL_INSTRUCTION_MIN_PX,
        min_size=SMALL_TEXT_MIN_PX,
        leading=TIGHT,
    )
    return font.size >= _SMALL_INSTRUCTION_MIN_PX


def _small_layout(
    status: StationStatus,
    size: tuple[int, int],
    materials: Mapping[str, MaterialProfile] | None = None,
) -> _NowLayout:
    """The "now" page's boxes and status lines, for its look. Every look keeps a headline
    box tall enough for capitals of 24 px in landscape, whatever must show below it."""
    look = small_look(status)
    w, h = size
    portrait = h > w
    x0, y0, x1, y1 = _inner(look, size)
    gap = 3
    headline_min = math.ceil(_SMALL_INSTRUCTION_MIN_PX * TIGHT)
    if look is Look.PROBLEM:
        top = headline_min * (2 if portrait else 1)
        return _NowLayout(look, (x0, y0, x1, y0 + top), None, (x0, y0 + top + 3, x1, y1), ())
    font = _font(BOLD, SMALL_TEXT_MIN_PX)
    lines = tuple(_status_lines(status, font, x1 - x0, SMALL_STATUS_LINES[portrait]))
    if not lines:
        status_h = 0
    elif len(lines) == 1:
        status_h = math.ceil(SMALL_TEXT_MIN_PX * TIGHT)
    else:
        status_h = math.ceil(SMALL_TEXT_MIN_PX * _SMALL_LEADING) * len(lines)
    rest = (x0, y1 - status_h, x1, y1)
    above = rest[1] - (gap if lines else 0)  # the bottom of what stands above the lines

    if look is Look.LIFT:
        # The release window's bar along the very bottom, the words above it, then "LIFT"
        # with its arrows as large as the rest allows.
        bar = (x0, y1 - 8, x1, y1)
        rest = (x0, bar[1] - gap - status_h, x1, bar[1] - gap)
        band = (x0, y0, x1, rest[1] - (gap if lines else 0))
        left, text, right = _arrow_boxes(band, share=0.10)
        return _NowLayout(look, text, bar, rest, lines, arrows=(left, right))

    if look is Look.HOLD:
        room = above - y0
        cells_h = min(48, max(16, round(room * 0.38)))
        row = (x0, y0, x1, above - gap - cells_h)
        bar = (x0, row[3] + gap, x1, above)
        if portrait:  # the figure under the word, each across the whole width
            word_h = max(headline_min, (row[3] - row[1]) // 3)
            instruction = (x0, y0, x1, y0 + word_h)
            icon = (x0, instruction[3] + gap, x1, row[3])
        else:  # the figure beside the word, at the right
            side = min(row[3] - row[1], (x1 - x0) // 3)
            icon = (x1 - side, y0, x1, row[3])
            instruction = (x0, y0, icon[0] - gap, row[3])
        return _NowLayout(look, instruction, bar, rest, lines, icon=icon)

    if look is Look.FIRING:
        bar = (x0, above - 10, x1, above) if status.progress is not None else None
        bottom = bar[1] - gap if bar is not None else above
        return _NowLayout(look, (x0, y0, x1, bottom), bar, rest, lines)

    if (
        look in (Look.LIVE, Look.RED_BOX)
        and status.warming_up
        and not status.pedal_ignored
        and not status.pedal_read_slowly
    ):
        bar = (x0, above - 10, x1, above)
        return _NowLayout(look, (x0, y0, x1, bar[1] - gap), bar, rest, lines)

    row = (x0, y0, x1, above)
    if look is Look.BLANK:
        pad = 6
        inside = (row[0] + pad, row[1] + pad, row[2] - pad, row[3] - pad)
        return _NowLayout(look, inside, None, rest, lines, band=row)
    if look in _ICONS:
        if portrait:  # the sign above the word
            side = min(row[2] - row[0], max(24, (row[3] - row[1]) // 3), _ICON_MAX)
            left = x0 + (x1 - x0 - side) // 2
            icon = (left, y0, left + side, y0 + side)
            beside = (x0, icon[3] + gap, x1, row[3])
        else:  # the sign at the left of the word
            side = min(row[3] - row[1], (x1 - x0) // 4, _ICON_MAX)
            top = y0 + (row[3] - row[1] - side) // 2
            icon = (x0, top, x0 + side, top + side)
            beside = (icon[2] + 2 * gap, y0, x1, row[3])
        text = small_instruction(status, materials or {})
        if _large_enough(text, beside, portrait=portrait):
            return _NowLayout(look, beside, None, rest, lines, icon=icon)
    return _NowLayout(look, row, None, rest, lines)


def small_instruction_font(
    status: StationStatus,
    materials: Mapping[str, MaterialProfile],
    size: tuple[int, int] = LANDSCAPE_SIZE,
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """The font and lines the "now" page draws its headline with: as large as fits in two
    lines (three in portrait; a problem's one, two in portrait), never under
    ``SMALL_TEXT_MIN_PX``."""
    return _headline(status, materials, _small_layout(status, size, materials), size)


def _headline(
    status: StationStatus,
    materials: Mapping[str, MaterialProfile],
    layout: _NowLayout,
    size: tuple[int, int],
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    box = layout.instruction
    portrait = size[1] > size[0]
    problem = layout.look is Look.PROBLEM
    font, blocks = _fit(
        [small_instruction(status, materials)],
        BOLD,
        box[2] - box[0],
        box[3] - box[1],
        max_lines=(2 if portrait else 1) if problem else (3 if portrait else 2),
        max_size=_SMALL_INSTRUCTION_MAX_PX,
        min_size=SMALL_TEXT_MIN_PX,
        leading=TIGHT,
    )
    return font, blocks[0] if blocks else []


def render_small_frame(
    status: StationStatus,
    page: str = "now",
    *,
    size: tuple[int, int] = LANDSCAPE_SIZE,
    materials: Mapping[str, MaterialProfile],
    blink_on: bool = True,
    thumbnail: Image.Image | None = None,
    about: AboutStation | None = None,
    network: NetworkInfo | None = None,
    hold_s: float = HOLD_SECONDS,
    release_s: float = RELEASE_SECONDS,
    warmup_s: float = WARMUP_SECONDS,
) -> Image.Image:
    """One page of the Mini PiTFT (240 x 135 landscape, or 135 x 240): pure, RGB.

    - "now": the situation in one or two big words (``small_instruction``) on a layout of its
      own (``small_look``), the line or two under it (``small_status_line``), and for the
      hold its count and cells, for the lift its release window, for warm-up its countdown
      bar, for the engraving its progress. A problem shows its number and sentence.
    - "job": the picture of the engraving on the blank (``thumbnail``, from
      ``render_engraving_picture``), the label, the order and the blank; or "NO JOB".
    - "how": the pedal's gestures (``GESTURES``, from the operator card's data).
    - "wifi": Wi-Fi setup QR code in hotspot mode, LAN IP and URL QR code when connected, or
      the local hostname when no network status file is present.
    - "about": the station, its mode, the laser's USB link, the backend, the release.

    Everything is capitals of at least ``SMALL_TEXT_MIN_PX``. ``hold_s``, ``release_s`` and
    ``warmup_s`` are the pedal's hold, the gate's release window and the warm-up duration,
    the full scales of their bars. ``blink_on`` is not used since 2026-11-18: nothing on the
    small screen flashes, and the hold's rhythm is its count and its cells (a flashing hold
    looked like the lift in its lit half). An unknown page draws "now".
    """
    del blink_on  # kept for the caller's one signature with ``render_frame``
    image = Image.new("RGB", size, BLACK)
    draw = ImageDraw.Draw(image)
    if page == "job":
        _small_job(draw, image, status, materials, thumbnail)
    elif page == "how":
        _small_how(draw, size)
    elif page == "wifi":
        _small_wifi(draw, image, size, network)
    elif page == "about":
        _small_about(draw, size, status, about)
    else:
        _small_now(
            image,
            draw,
            status,
            materials,
            hold_s=hold_s,
            release_s=release_s,
            warmup_s=warmup_s,
        )
    return image


def _small_now(
    image: Image.Image,
    draw: ImageDraw.ImageDraw,
    status: StationStatus,
    materials: Mapping[str, MaterialProfile],
    *,
    hold_s: float,
    release_s: float,
    warmup_s: float,
) -> None:
    size = image.size
    w, h = size
    layout = _small_layout(status, size, materials)
    look = layout.look
    fg, line_color = _LOOK_COLORS[look]

    # The look's own shapes first, one pixel in from the edge, which the panel may hide.
    edge = (1, 1, w - 2, h - 2)
    if look is Look.LIFT:
        draw.rectangle(edge, fill=YELLOW)
    elif look in _LIVE_LOOKS:
        draw.rectangle((1, 1, _BAR_W, h - 2), fill=ORANGE)
        draw.rectangle((w - 1 - _BAR_W, 1, w - 2, h - 2), fill=ORANGE)
    elif look in _DASHED:
        _dashed_rectangle(draw, edge, GREY, _THIN_W)
    elif look is Look.PROBLEM:
        draw.rectangle(edge, outline=YELLOW, width=_THIN_W)
    elif look is Look.FIRING:
        _stripes(image, (1, 1, w - 1, 1 + _STRIPE_H))
        _stripes(image, (1, h - 1 - _STRIPE_H, w - 1, h - 1))
    if layout.band is not None:
        face, fg = _tile_colors(status, materials)
        draw.rectangle(layout.band, fill=face, outline=WHITE, width=2)
    for arrow in layout.arrows:
        _up_arrow(draw, arrow, BLACK)
    if layout.icon is not None:
        if look is Look.HOLD:
            _big_text(draw, str(hold_count(status, hold_s)), layout.icon, WHITE)
        elif look is Look.RED_BOX:
            _dashed_rectangle(draw, _inset(layout.icon, 2), RED, 6, dash=9, gap=5)
        elif look is Look.DEAD:
            _not_live(draw, layout.icon, WHITE)
        elif look is Look.DONE:
            _tick(draw, layout.icon, WHITE)
        elif look is Look.STOPPED:
            _square(draw, layout.icon, WHITE)

    font, lines = _headline(status, materials, layout, size)
    _draw_lines(draw, lines, font, layout.instruction, fg, center=True, leading=TIGHT)

    rest = layout.rest
    problem = shown_problem(status)
    if look is Look.PROBLEM and problem is not None:
        sentence = _upper(PROBLEMS[problem].sentence)
        text_font, blocks = _fit(
            [sentence],
            BOLD,
            rest[2] - rest[0],
            rest[3] - rest[1],
            max_lines=10,
            max_size=24,
            min_size=SMALL_TEXT_MIN_PX,
            leading=_SMALL_LEADING,
        )
        _draw_lines(
            draw,
            blocks[0] if blocks else [],
            text_font,
            rest,
            line_color,
            top=rest[1],
            leading=_SMALL_LEADING,
        )
        return

    bar = layout.bar
    if bar is not None and look is Look.HOLD:
        _cells(draw, bar, hold_cells(status, hold_s), YELLOW)
    elif bar is not None and look is Look.LIFT:
        left = 0.0 if status.seconds_left is None else status.seconds_left
        _small_bar(draw, bar, left / release_s if release_s > 0 else 0.0, BLACK)
    elif bar is not None and status.warming_up:
        left = 0.0 if status.seconds_left is None else status.seconds_left
        scale = max(warmup_s, left) if warmup_s > 0 else max(left, 1.0)
        _small_bar(draw, bar, left / scale if scale > 0 else 0.0, YELLOW)
    elif bar is not None and status.progress is not None:
        _small_bar(draw, bar, status.progress, WHITE)

    line_font = _font(BOLD, SMALL_TEXT_MIN_PX)
    if problem is not None and look is not Look.LIFT:
        line_color = YELLOW
    leading = TIGHT if len(layout.status) == 1 else _SMALL_LEADING
    _draw_lines(
        draw, list(layout.status), line_font, rest, line_color, center=True, leading=leading
    )


def _tile_colors(
    status: StationStatus, materials: Mapping[str, MaterialProfile]
) -> tuple[RGB, RGB]:
    """The waiting job's tile: (face, words), in the blank's own colour."""
    lamp = indicator.job_lamp(status, materials)
    return _TILE_COLORS.get(lamp or "", _UNKNOWN_TILE)


def _inset(box: Box, by: int) -> Box:
    return (box[0] + by, box[1] + by, box[2] - by, box[3] - by)


def _small_bar(draw: ImageDraw.ImageDraw, box: Box, fraction: float, color: RGB) -> None:
    x0, y0, x1, y1 = box
    draw.rectangle((x0, y0, x1 - 1, y1 - 1), outline=color, width=1)
    filled = round((x1 - x0 - 4) * min(max(fraction, 0.0), 1.0))
    if filled > 0:
        draw.rectangle((x0 + 2, y0 + 2, x0 + 1 + filled, y1 - 3), fill=color)


def _cells(draw: ImageDraw.ImageDraw, box: Box, filled: int, color: RGB) -> None:
    """The hold's ``HOLD_CELLS`` cells in a row filling ``box``: the first ``filled`` solid,
    the others an outline."""
    x0, y0, x1, y1 = box
    gap = max(3, (x1 - x0) // 50)
    width = (x1 - x0 - gap * (HOLD_CELLS - 1)) / HOLD_CELLS
    for index in range(HOLD_CELLS):
        left = round(x0 + index * (width + gap))
        right = round(x0 + index * (width + gap) + width) - 1
        if index < filled:
            draw.rectangle((left, y0, right, y1 - 1), fill=color)
        else:
            draw.rectangle((left, y0, right, y1 - 1), outline=GREY, width=2)


def _dashed_rectangle(
    draw: ImageDraw.ImageDraw,
    box: Box,
    color: RGB,
    width: int,
    *,
    dash: int = 10,
    gap: int = 6,
) -> None:
    """A rectangle's outline in dashes, ``width`` thick, inside ``box`` (its corners
    included)."""
    x0, y0, x1, y1 = box
    for x in range(x0, x1 + 1, dash + gap):
        end = min(x + dash - 1, x1)
        draw.rectangle((x, y0, end, y0 + width - 1), fill=color)
        draw.rectangle((x, y1 - width + 1, end, y1), fill=color)
    for y in range(y0, y1 + 1, dash + gap):
        end = min(y + dash - 1, y1)
        draw.rectangle((x0, y, x0 + width - 1, end), fill=color)
        draw.rectangle((x1 - width + 1, y, x1, end), fill=color)


def _stripes(image: Image.Image, box: Box) -> None:
    """Hazard stripes, yellow and black at 45 degrees, filling ``box``."""
    x0, y0, x1, y1 = box
    size = (x1 - x0, y1 - y0)
    stripes: dict[tuple[int, int], Image.Image] | None = getattr(_THREAD_CACHE, "stripes", None)
    if stripes is None:
        stripes = {}
        _THREAD_CACHE.stripes = stripes
    band = stripes.get(size)
    if band is None:
        band = Image.new("RGB", size, BLACK)
        draw = ImageDraw.Draw(band)
        w, h = size
        half = _STRIPE_PERIOD // 2
        for start in range(-h, w + h, _STRIPE_PERIOD):
            draw.polygon(
                [(start, h), (start + half, h), (start + half + h, 0), (start + h, 0)], fill=YELLOW
            )
        if len(stripes) >= 8:
            stripes.pop(next(iter(stripes)))
        stripes[size] = band
    image.paste(band, (x0, y0))


def _tick(draw: ImageDraw.ImageDraw, box: Box, color: RGB) -> None:
    """A tick filling ``box``."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    points = [
        (x0 + 0.08 * w, y0 + 0.55 * h),
        (x0 + 0.38 * w, y0 + 0.85 * h),
        (x0 + 0.92 * w, y0 + 0.15 * h),
    ]
    draw.line(points, fill=color, width=max(3, round(min(w, h) * 0.16)), joint="curve")


def _not_live(draw: ImageDraw.ImageDraw, box: Box, color: RGB) -> None:
    """A circle with a slash through it, as on a "no" sign, in the middle of ``box``: the
    pedal does nothing."""
    x0, y0, x1, y1 = box
    side = min(x1 - x0, y1 - y0)
    left, top = x0 + (x1 - x0 - side) // 2, y0 + (y1 - y0 - side) // 2
    width = max(3, side // 8)
    draw.ellipse((left, top, left + side - 1, top + side - 1), outline=color, width=width)
    inset = side * 0.17
    draw.line(
        [(left + inset, top + inset), (left + side - 1 - inset, top + side - 1 - inset)],
        fill=color,
        width=width,
    )


def _hourglass(draw: ImageDraw.ImageDraw, box: Box, color: RGB) -> None:
    """An hourglass in the middle of ``box``: two triangles tip to tip between two bars."""
    x0, y0, x1, y1 = box
    side = min(x1 - x0, y1 - y0)
    left, top = x0 + (x1 - x0 - side) // 2, y0 + (y1 - y0 - side) // 2
    right, bottom = left + side - 1, top + side - 1
    bar = max(3, side // 9)
    inset = side * 0.14
    middle = (left + right) / 2, (top + bottom) / 2
    draw.rectangle((left, top, right, top + bar - 1), fill=color)
    draw.rectangle((left, bottom - bar + 1, right, bottom), fill=color)
    draw.polygon([(left + inset, top + bar), (right - inset, top + bar), middle], fill=color)
    draw.polygon([(left + inset, bottom - bar), (right - inset, bottom - bar), middle], fill=color)


def _square(draw: ImageDraw.ImageDraw, box: Box, color: RGB) -> None:
    """A solid square, as on a "stop" button, in the middle of ``box``."""
    x0, y0, x1, y1 = box
    side = round(min(x1 - x0, y1 - y0) * 0.78)
    left, top = x0 + (x1 - x0 - side) // 2, y0 + (y1 - y0 - side) // 2
    draw.rectangle((left, top, left + side - 1, top + side - 1), fill=color)


def _big_text(draw: ImageDraw.ImageDraw, text: str, box: Box, color: RGB) -> None:
    """A few characters as large as their own ink fits in ``box``, centred by their ink."""
    x0, y0, x1, y1 = box
    best: tuple[ImageFont.FreeTypeFont, tuple[float, float, float, float]] | None = None
    low, high = SMALL_TEXT_MIN_PX, 2 * max(1, y1 - y0)
    while low <= high:
        size = (low + high) // 2
        font = _font(BOLD, size)
        ink = font.getbbox(text, anchor="ls")
        if ink[2] - ink[0] <= x1 - x0 and ink[3] - ink[1] <= y1 - y0:
            best, low = (font, ink), size + 1
        else:
            high = size - 1
    if best is None:
        return
    font, (left, top, right, bottom) = best
    x = x0 + (x1 - x0 - (right - left)) / 2 - left
    y = y0 + (y1 - y0 - (bottom - top)) / 2 - top
    draw.text((x, y), text, font=font, fill=color, anchor="ls")


def _small_heading(
    draw: ImageDraw.ImageDraw, size: tuple[int, int], page: str, more: str = ""
) -> int:
    """The page's name (and ``more`` when it fits) at the top left, and its place among the
    pages at the top right; returns the y below them."""
    w, _h = size
    m = _SMALL_MARGIN
    font = _font(BOLD, SMALL_TEXT_MIN_PX)
    count = f"{PAGES.index(page) + 1}/{len(PAGES)}"
    room = w - 2 * m - font.getlength(count) - font.getlength("  ")
    title = f"{page.upper()} · {more}" if more else page.upper()
    if font.getlength(title) > room:
        title = page.upper()
    step = math.ceil(SMALL_TEXT_MIN_PX * TIGHT)
    _draw_lines(draw, [title], font, (m, m, w - m, m + step), WHITE, top=m - 2, leading=TIGHT)
    if count:
        x = w - m - font.getlength(count)
        draw.text(
            (x, m - 2 + round(font.size * BASELINE)), count, font=font, fill=GREY, anchor="ls"
        )
    y = m - 2 + step + 1
    draw.line((m, y, w - m - 1, y), fill=GREY, width=1)
    return y + 4


def _small_job(
    draw: ImageDraw.ImageDraw,
    image: Image.Image,
    status: StationStatus,
    materials: Mapping[str, MaterialProfile],
    thumbnail: Image.Image | None,
) -> None:
    w, h = image.size
    m = _SMALL_MARGIN
    top = _small_heading(draw, image.size, "job", f"QUEUE {status.queue_length}")
    job = status.job
    if job is None:
        font, blocks = _fit(
            ["NO JOB"],
            BOLD,
            w - 2 * m,
            h - m - top,
            max_lines=1,
            max_size=48,
            min_size=SMALL_TEXT_MIN_PX,
            leading=TIGHT,
        )
        _draw_lines(
            draw,
            blocks[0] if blocks else [],
            font,
            (m, top, w - m, h - m),
            WHITE,
            center=True,
            leading=TIGHT,
        )
        return
    portrait = h > w
    lamp = indicator.job_lamp(status, materials)
    if portrait:
        picture_box = (m, top, w - m, top + (w - 2 * m) * 3 // 4)
        text_box = (m, picture_box[3] + 6, w - m, h - m)
    else:
        picture_box = (m, top, m + (w - 2 * m) // 2, h - m)
        text_box = (picture_box[2] + 8, top, w - m, h - m)
    _small_picture(
        draw,
        image,
        picture_box,
        thumbnail=thumbnail,
        lamp=lamp,
        preparing=job.state is JobState.QUEUED,
    )

    profile = materials.get(job.material)
    blank = (
        _upper(profile.display_name)
        if profile is not None and lamp is not None
        else f"UNKNOWN: {_upper(job.material)}"
    )
    rows = [
        (_upper(job.label) or "NO LABEL", WHITE, 2),
        (_upper(job.order_ref), GREY, 1),
        (blank, YELLOW if lamp is None else WHITE, 2),
    ]
    x0, y, x1, y1 = text_box
    width = x1 - x0
    font = _font(BOLD, SMALL_TEXT_MIN_PX)
    step = math.ceil(SMALL_TEXT_MIN_PX * _SMALL_LEADING)
    for text, color, most in rows:
        if not text:
            continue
        lines = _wrap(text, font, width)
        kept = lines[:most]
        if len(lines) > most:
            kept[-1] = _shorten(" ".join(lines[most - 1 :]), font, width)
        for line in kept:
            if y + step > y1:
                return
            _draw_lines(
                draw,
                [_shorten(line, font, width)],
                font,
                (x0, y, x1, y + step),
                color,
                top=y,
                leading=_SMALL_LEADING,
            )
            y += step
        y += 3


def _small_picture(
    draw: ImageDraw.ImageDraw,
    image: Image.Image,
    box: tuple[int, int, int, int],
    *,
    thumbnail: Image.Image | None,
    lamp: str | None,
    preparing: bool,
) -> None:
    """The engraving on the blank, fitted in ``box`` with a white outline; without one, the
    blank's face in its colour with a word saying why there is no picture."""
    x0, y0, x1, y1 = box
    inner_w, inner_h = x1 - x0 - 2, y1 - y0 - 2
    if thumbnail is not None:
        picture = thumbnail.convert("RGB")
        picture.thumbnail((inner_w, inner_h))
    else:
        face, _marks = BLANK_COLORS.get(lamp or "", UNKNOWN_BLANK_COLORS)
        side = min(inner_w, round(inner_h * 4 / 3))
        picture = Image.new("RGB", (side, min(inner_h, round(side * 3 / 4))), face)
    px = x0 + 1 + (inner_w - picture.width) // 2
    py = y0 + 1 + (inner_h - picture.height) // 2
    image.paste(picture, (px, py))
    draw.rectangle((px - 1, py - 1, px + picture.width, py + picture.height), outline=WHITE)
    if thumbnail is None:
        word = "PREPARING" if preparing else "NO PICTURE"
        font, blocks = _fit(
            [word],
            BOLD,
            picture.width - 6,
            picture.height - 4,
            max_lines=2,
            max_size=24,
            min_size=SMALL_TEXT_MIN_PX,
            leading=TIGHT,
        )
        face, marks = BLANK_COLORS.get(lamp or "", UNKNOWN_BLANK_COLORS)
        _draw_lines(
            draw,
            blocks[0] if blocks else [],
            font,
            (px + 3, py, px + picture.width - 3, py + picture.height),
            marks,
            center=True,
            leading=TIGHT,
        )


def _small_how(draw: ImageDraw.ImageDraw, size: tuple[int, int]) -> None:
    w, h = size
    m = _SMALL_MARGIN
    top = _small_heading(draw, size, "how")
    portrait = h > w
    font, blocks = _fit(
        list(GESTURES),
        BOLD,
        w - 2 * m,
        h - m - top,
        max_lines=2 if portrait else 1,
        max_size=24,
        min_size=SMALL_TEXT_MIN_PX,
        leading=_SMALL_LEADING,
    )
    # The stop rule is last and white like the first; the gestures between are yellow. One
    # colour for every line drawn, so no line can be dropped for want of one.
    colors = [WHITE if index in (0, len(blocks) - 1) else YELLOW for index in range(len(blocks))]
    y = top
    for block, color in zip(blocks, colors, strict=True):
        y = _draw_lines(
            draw, block, font, (m, y, w - m, h - m), color, top=y, leading=_SMALL_LEADING
        )


def _wrap_token(text: str, font: ImageFont.FreeTypeFont, width: float, max_lines: int) -> list[str]:
    """Wrap ``text`` into at most ``max_lines`` lines fitting ``width``, splitting long
    unbroken tokens (SSIDs, hostnames, IPv4 addresses) cleanly before shortening."""
    if not text or max_lines <= 0 or width <= 0:
        return []
    if font.getlength(text) <= width:
        return [text]
    if max_lines == 1:
        return [_shorten(text, font, width)]
    words = _wrap(text, font, width)
    if len(words) <= max_lines and all(font.getlength(line) <= width for line in words):
        return words
    out: list[str] = []
    rest = text.strip()
    while rest and len(out) < max_lines - 1:
        if font.getlength(rest) <= width:
            out.append(rest)
            return out
        cut = 0
        for idx in range(1, len(rest) + 1):
            if font.getlength(rest[:idx].rstrip()) <= width:
                cut = idx
            else:
                break
        if cut <= 0:
            return out
        piece = rest[:cut]
        best = -1
        for sep in (" ", ".", "-", "_", "/"):
            pos = piece.rfind(sep)
            if pos > 0 and pos >= cut // 2:
                best = max(best, pos + (0 if sep == " " else 1))
        if best > 0:
            cut = best
        part = rest[:cut].strip()
        if part:
            out.append(part)
        rest = rest[cut:].lstrip()
    if rest:
        out.append(_shorten(rest, font, width))
    return out


def _draw_wifi_lines(
    draw: ImageDraw.ImageDraw,
    blocks: Sequence[tuple[Sequence[str], RGB]],
    font: ImageFont.FreeTypeFont,
    step: int,
    box: Box,
) -> None:
    x0, y, x1, y1 = box
    width = x1 - x0
    if width <= 0 or y >= y1:
        return
    for lines, color in blocks:
        for line in lines:
            if not line:
                continue
            if y + step > y1:
                return
            _draw_lines(
                draw,
                [_shorten(line, font, width)],
                font,
                (x0, y, x1, y + step),
                color,
                top=y,
                leading=_SMALL_LEADING,
            )
            y += step


def _small_wifi(
    draw: ImageDraw.ImageDraw,
    image: Image.Image,
    size: tuple[int, int],
    network: NetworkInfo | None,
) -> None:
    w, h = size
    m = _SMALL_MARGIN
    mode = network.mode if network is not None else "unknown"
    badge = {"hotspot": "SETUP", "connected": "ONLINE"}.get(mode, "")
    top = _small_heading(draw, size, "wifi", badge)
    font = _font(BOLD, SMALL_TEXT_MIN_PX)
    step = math.ceil(SMALL_TEXT_MIN_PX * _SMALL_LEADING)
    avail_w = w - 2 * m
    avail_h = h - m - top

    if network is None or mode not in ("hotspot", "connected"):
        host = (
            _upper(f"{network.hostname}.local")
            if network is not None and network.hostname
            else "LASER-PI.LOCAL"
        )
        blocks = (
            (_wrap_token(host, font, avail_w, 2), WHITE),
            (_wrap_token("NO WIFI STATUS", font, avail_w, 2), GREY),
        )
        _draw_wifi_lines(draw, blocks, font, step, (m, top, w - m, h - m))
        return

    portrait = h > w
    qr_max = min(avail_w, avail_h - 4 * step - 6) if portrait else min(avail_h, avail_w // 2)

    if mode == "hotspot":
        ssid = network.ssid or "B4-Laser-Setup"
        qr_text = network.wifi_qr or wifi_qr_payload(ssid, network.hotspot_password)
    else:
        hostname = network.hostname or "laser-pi"
        qr_text = (
            f"http://{network.ip4}"
            if network.ip4
            else (network.lan_url or f"http://{hostname}.local")
        )

    qr_img: Image.Image | None = None
    if qr_max >= 25:
        try:
            qr_img = render_qr_image(qr_text, max_px=qr_max, quiet_modules=2)
        except ValueError:
            qr_img = None

    if qr_img is not None:
        if portrait:
            qx = m + (avail_w - qr_img.width) // 2
            qy = top
            image.paste(qr_img, (qx, qy))
            text_box = (m, qy + qr_img.height + 6, w - m, h - m)
        else:
            qx = m
            qy = top + (avail_h - qr_img.height) // 2
            image.paste(qr_img, (qx, qy))
            text_box = (qx + qr_img.width + 6, top, w - m, h - m)
    else:
        text_box = (m, top, w - m, h - m)

    text_w = text_box[2] - text_box[0]
    budget = max(1, (text_box[3] - text_box[1]) // step)

    if mode == "hotspot":
        ssid = network.ssid or "B4-Laser-Setup"
        detail = (
            _upper(network.hotspot_password)
            if network.hotspot_password
            else _upper(network.portal_ip or "10.42.0.1")
        )
        blocks = (
            (_wrap_token("SCAN WIFI", font, text_w, 1), YELLOW),
            (_wrap_token(_upper(ssid), font, text_w, 2 if budget >= 4 else 1), WHITE),
            (_wrap_token(detail, font, text_w, 1), GREY),
        )
    else:
        hostname = network.hostname or "laser-pi"
        host_label = _upper(f"{hostname}.local")
        ip_label = _upper(network.ip4 or "NO IP")
        conn_label = _upper(
            network.ssid or ("ETHERNET" if network.connection == "ethernet" else "ONLINE")
        )
        ip_lines = _wrap_token(ip_label, font, text_w, 2)
        remaining = budget - len(ip_lines)
        host_lines = _wrap_token(host_label, font, text_w, 2 if remaining >= 3 else 1)
        conn_lines = _wrap_token(conn_label, font, text_w, max(1, remaining - len(host_lines)))
        blocks = (
            (host_lines, WHITE),
            (ip_lines, YELLOW if network.ip4 else GREY),
            (conn_lines, GREY),
        )

    _draw_wifi_lines(draw, blocks, font, step, text_box)


def _backend_words(status: StationStatus) -> str | None:
    """When the backend was last reached, or whether it is; None while the status says
    nothing about it. As built the station is never told (the fetcher passes it no word of
    its syncs), so the "about" page leaves the line out rather than always say "not known"."""
    when = status.last_sync_at
    if when and len(when) >= 16 and when[4] == "-" and when[10] == "T":
        return f"BACKEND {when[5:10]} {when[11:16]}"
    return {None: None, True: "BACKEND OK", False: "BACKEND NOT REACHED"}[status.backend_ok]


def _release_words(release: str) -> str:
    """``20261116-155003-afb1f8497c`` (``deploy.ps1``'s name) is said by its commit."""
    parts = release.split("-")
    if len(parts) == 3 and all(part.isalnum() for part in parts) and len(parts[0]) == 8:
        return f"RELEASE {parts[2]}"
    return f"RELEASE {release}"


def about_lines(status: StationStatus, about: AboutStation | None) -> list[str]:
    """The "about" page's lines, in capitals: the station, its mode, the laser's USB link,
    the backend (only when the status says something about it) and the release."""
    lines = []
    if about is not None:
        lines += [f"STATION {about.station_id}", f"{about.mode} MODE"]
    lines.append(f"LASER ON USB: {'YES' if status.laser_connected else 'NO'}")
    backend = _backend_words(status)
    if backend is not None:
        lines.append(backend)
    if about is not None:
        lines.append(_release_words(about.release))
    return [_upper(line) for line in lines]


def _small_about(
    draw: ImageDraw.ImageDraw,
    size: tuple[int, int],
    status: StationStatus,
    about: AboutStation | None,
) -> None:
    w, h = size
    m = _SMALL_MARGIN
    top = _small_heading(draw, size, "about")
    font = _font(BOLD, SMALL_TEXT_MIN_PX)
    step = math.ceil(SMALL_TEXT_MIN_PX * _SMALL_LEADING)
    y = top
    for line in about_lines(status, about):
        if y + step > h - m + 2:
            break
        text = _shorten(line, font, w - 2 * m)
        _draw_lines(
            draw, [text], font, (m, y, w - m, y + step), WHITE, top=y, leading=_SMALL_LEADING
        )
        y += step


# ------------------------------------------------------------------- the job's picture


def render_engraving_picture(
    plan: CompiledPlan,
    jig: JigCalibration,
    *,
    lamp: str | None = "gold",
    size: tuple[int, int] = (160, 122),
    max_paths: int = MAX_PICTURE_PATHS,
) -> Image.Image:
    """The engraving on the blank's face, as the operator sees it: the plan's marks carried
    back from FIELD millimetres to the face through the jig, on the blank's colour
    (``BLANK_COLORS``). Pure. As large as fits in ``size`` with the face's own shape."""
    face_w, face_h = jig.face_width_mm, jig.face_height_mm
    scale = min(size[0] / face_w, size[1] / face_h)
    width, height = max(1, round(face_w * scale)), max(1, round(face_h * scale))
    face, marks = BLANK_COLORS.get(lamp or "", UNKNOWN_BLANK_COLORS)
    picture = Image.new("RGB", (width, height), face)
    draw = ImageDraw.Draw(picture)
    angle = math.radians(jig.rotation_deg)
    cos, sin = math.cos(angle), math.sin(angle)
    cx, cy = jig.centre_mm
    half_w, half_h = face_w / 2, face_h / 2

    def to_picture(point: tuple[float, float]) -> tuple[float, float]:
        dx, dy = point[0] - cx, point[1] - cy
        ux, uy = dx * cos + dy * sin, -dx * sin + dy * cos
        # Rounded, so that cos(90°) = 6e-17 cannot tip a level line onto the next row.
        return round((ux + half_w) * scale, 6), round((half_h - uy) * scale, 6)

    paths = [path for each in plan.passes for path in each.paths]
    for kept in _picture_paths(paths, max_paths=max_paths):
        points = [to_picture(p) for p in kept]
        if len(points) == 1:
            draw.point(points, fill=marks)
        elif points:
            draw.line(points, fill=marks, width=1)
    return picture


def _picture_paths(
    paths: Sequence[MarkPath],
    *,
    max_paths: int = MAX_PICTURE_PATHS,
    max_points: int = MAX_PICTURE_POINTS,
) -> list[Sequence[tuple[float, float]]]:
    """The points the picture draws: at most ``max_points`` in all. At most a quarter of
    that many paths, evenly sampled (and no more than ``max_paths``), and along each kept
    path every k-th point with its first and last, k the same for all: half the budget for
    the sampled points and half for the two ends of each path."""
    budget = max(4, max_points)
    keep = max(1, min(max_paths, budget // 4))
    kept = paths[:: max(1, math.ceil(len(paths) / keep))]
    total = sum(len(path.points) for path in kept)
    step = max(1, math.ceil(total / (budget // 2)))
    out: list[Sequence[tuple[float, float]]] = []
    for path in kept:
        points = path.points
        if step > 1 and len(points) > 2:
            sample = list(points[::step])
            if (len(points) - 1) % step:
                sample.append(points[-1])
            points = tuple(sample)
        out.append(points)
    return out


def render_screen_fault(size: tuple[int, int] = LANDSCAPE_SIZE) -> Image.Image:
    """What the screen shows when its page could not be drawn: never the last picture, which
    may be out of date. "SCREEN FAULT: LASER OFF FIRST" in yellow inside a yellow frame. Pure,
    and as plain as a picture can be, so that it can still be drawn when a page cannot.

    Changed 2026-11-18: it said "SEE THE LAMPS", and the station has no lamps any more (the
    owner's decision). The screen is the only indicator, so without it the safe act is the
    calm stop's for a hold that may be done: the laser's switch off first, the foot only
    after. That is safe whatever the station was doing."""
    w, h = size
    image = Image.new("RGB", size, BLACK)
    draw = ImageDraw.Draw(image)
    draw.rectangle((1, 1, w - 2, h - 2), outline=YELLOW, width=3)
    m = _SMALL_MARGIN + 2
    font, blocks = _fit(
        ["SCREEN FAULT:", "LASER OFF FIRST"],
        BOLD,
        w - 2 * m,
        h - 2 * m,
        max_lines=2,
        max_size=max(SMALL_TEXT_MIN_PX, min(w, h) // 4),
        min_size=SMALL_TEXT_MIN_PX,
        leading=TIGHT,
    )
    lines = [line for block in blocks for line in block]
    _draw_lines(draw, lines, font, (m, m, w - m, h - m), YELLOW, center=True, leading=TIGHT)
    return image


WAIT_WORDS = ("WAIT", "DON'T MOVE FOOT", "LASER OFF FIRST")
"""The WAIT page's headline and its two lines (``render_wait_frame``)."""
_WAIT_FRAME_W = 5


def render_wait_frame(size: tuple[int, int] = LANDSCAPE_SIZE) -> Image.Image:
    """The page while the screen cannot say what lifting the foot would do (added 2026-11-18,
    after review; ``stationd.screen_page`` decides when): the laser loop's report is late
    while the pedal is live, the hold is done but its record is not taken, or the supervisor
    still says a hold is on after the gate has left it. Pure.

    "WAIT", "DON'T MOVE FOOT", "LASER OFF FIRST": the back-out rule, right whether the foot is
    up or down, and never the word "lift". A thick white frame and an hourglass, which no
    other page has, so it is not taken for the hold or the lift at a glance."""
    w, h = size
    image = Image.new("RGB", size, BLACK)
    draw = ImageDraw.Draw(image)
    draw.rectangle((1, 1, w - 2, h - 2), outline=WHITE, width=_WAIT_FRAME_W)
    inset = 1 + _WAIT_FRAME_W + 3
    x0, y0, x1, y1 = inset, inset, w - inset, h - inset
    headline, *lines = WAIT_WORDS
    font = _font(BOLD, SMALL_TEXT_MIN_PX)
    wrapped = [part for line in lines for part in _wrap(line, font, x1 - x0)]
    step = math.ceil(SMALL_TEXT_MIN_PX * _SMALL_LEADING)
    rest = (x0, y1 - step * len(wrapped), x1, y1)
    row = (x0, y0, x1, rest[1] - 3)
    if h > w:  # portrait: the hourglass above the word
        side = min(x1 - x0, (row[3] - row[1]) // 2, _ICON_MAX)
        icon = (x0 + (x1 - x0 - side) // 2, y0, x0 + (x1 - x0 - side) // 2 + side, y0 + side)
        text = (x0, icon[3] + 3, x1, row[3])
    else:  # the hourglass at the left of the word
        side = min(row[3] - row[1], (x1 - x0) // 4, _ICON_MAX)
        top = y0 + (row[3] - row[1] - side) // 2
        icon = (x0, top, x0 + side, top + side)
        text = (icon[2] + 6, y0, x1, row[3])
    _hourglass(draw, icon, WHITE)
    big, blocks = _fit(
        [headline],
        BOLD,
        text[2] - text[0],
        text[3] - text[1],
        max_lines=1,
        max_size=_SMALL_INSTRUCTION_MAX_PX,
        min_size=SMALL_TEXT_MIN_PX,
        leading=TIGHT,
    )
    _draw_lines(draw, blocks[0] if blocks else [], big, text, WHITE, center=True, leading=TIGHT)
    _draw_lines(draw, wrapped, font, rest, YELLOW, center=True, leading=_SMALL_LEADING)
    return image


def render_rehearsal_card(
    name: str,
    where: str,
    number: int,
    total: int,
    size: tuple[int, int] = LANDSCAPE_SIZE,
) -> Image.Image:
    """The card ``laserctl rehearse`` shows before each page (added 2026-11-18): the page's
    name, and where commissioning meets it. Pure.

    Never like a page of the station's: a solid grey band across the top, which no page has,
    with "REHEARSAL" and the count in black; the name in white capitals, as large as fits;
    where, in grey, at the bottom."""
    w, h = size
    image = Image.new("RGB", size, BLACK)
    draw = ImageDraw.Draw(image)
    m = _SMALL_MARGIN
    font = _font(BOLD, SMALL_TEXT_MIN_PX)
    step = math.ceil(SMALL_TEXT_MIN_PX * TIGHT)
    count = f"{number}/{total}"
    heading = "REHEARSAL"
    rule = m - 2 + step + 1
    draw.rectangle((1, 1, w - 2, rule), fill=GREY)
    _draw_lines(draw, [heading], font, (m, m, w - m, m + step), BLACK, top=m - 2, leading=TIGHT)
    if font.getlength(f"{heading}  {count}") <= w - 2 * m:  # not on a narrow portrait panel
        baseline = m - 2 + round(font.size * BASELINE)
        x = w - m - font.getlength(count)
        draw.text((x, baseline), count, font=font, fill=BLACK, anchor="ls")
    places = [_shorten(line, font, w - 2 * m) for line in _wrap(_upper(where), font, w - 2 * m)]
    places = places[:2]
    below = (m, h - m - step * len(places), w - m, h - m)
    _draw_lines(draw, places, font, below, GREY, top=below[1], leading=TIGHT)
    box = (m, rule + 4, w - m, below[1] - 3)
    big, blocks = _fit(
        [_upper(name)],
        BOLD,
        box[2] - box[0],
        box[3] - box[1],
        max_lines=3,
        max_size=40,
        min_size=SMALL_TEXT_MIN_PX,
        leading=TIGHT,
    )
    _draw_lines(draw, blocks[0] if blocks else [], big, box, WHITE, center=True, leading=TIGHT)
    return image


# --------------------------------------------------------------------- the test pattern

BUTTON_PLACES_NATIVE: dict[str, tuple[float, float]] = {"a": (0.3, 1.0), "b": (0.7, 1.0)}
"""Where the Mini PiTFT's buttons sit, as fractions of the panel's own portrait (rotation 0,
x to the right, y down). Adafruit's guide says that in its landscape (rotation 90) the top
button is GPIO23 (A) and the bottom one GPIO24 (B); that they sit at the left end there is
read from its pictures and NOT confirmed. ``laserctl screen-test`` shows it on the panel."""


def button_places(size: tuple[int, int], rotation: int) -> dict[str, tuple[float, float]]:
    """Each button's place on a picture of ``size`` shown at ``rotation`` (counted as Adafruit
    counts it: degrees counter-clockwise from the panel's own portrait), in pixels."""
    w, h = size
    places = {}
    for name, (u, v) in BUTTON_PLACES_NATIVE.items():
        x, y = {0: (u, v), 90: (1 - v, u), 180: (1 - u, 1 - v), 270: (v, 1 - u)}[rotation % 360]
        places[name] = (x * (w - 1), y * (h - 1))
    return places


def render_test_pattern(
    size: tuple[int, int],
    *,
    rotation: int | None = 90,
    pressed: Iterable[str] = (),
) -> Image.Image:
    """What ``laserctl screen-test`` shows, to tell the rotation, the offsets and the colour
    order at a glance: a one-pixel white frame on the outermost pixels; "TOP LEFT" in that
    corner; pure red, green and blue blocks labelled R, G and B; and "A" and "B" next to
    where each button sits (``button_places``), lit while that button was just pressed.
    Without a rotation (a screen that is not the Mini PiTFT) the letters are left out."""
    w, h = size
    image = Image.new("RGB", size, BLACK)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, w - 1, h - 1), outline=WHITE, width=1)
    font = _font(BOLD, SMALL_TEXT_MIN_PX + 2)
    corner = (3, 3, 3 + round(font.getlength("TOP LEFT")), 3 + round(font.size * 0.9))
    draw.text((3, 3 + round(font.size * BASELINE)), "TOP LEFT", font=font, fill=WHITE, anchor="ls")

    block = max(16, min(w, h) // 5)
    gap = block // 3
    x = (w - 3 * block - 2 * gap) // 2
    y = (h - block) // 2 - block // 4
    label = _font(BOLD, SMALL_TEXT_MIN_PX + 2)
    for color, letter in (((255, 0, 0), "R"), ((0, 255, 0), "G"), ((0, 0, 255), "B")):
        draw.rectangle((x, y, x + block - 1, y + block - 1), fill=color)
        draw.text((x + block / 2, y + block + 3), letter, font=label, fill=WHITE, anchor="mt")
        x += block + gap

    note = _font(REGULAR, SMALL_TEXT_MIN_PX)
    if rotation is not None:
        text = f"ROTATION {rotation}"
        draw.text((w / 2, y + block + 28), text, font=note, fill=GREY, anchor="mt")
        lit = set(pressed)
        side = 28
        for name, (bx, by) in button_places(size, rotation).items():
            cx = min(max(bx, 4 + side / 2), w - 5 - side / 2)
            cy = min(max(by, 4 + side / 2), h - 5 - side / 2)
            box = (round(cx - side / 2), round(cy - side / 2))
            if box[0] <= corner[2] + 2 and box[1] <= corner[3] + 2:  # clear of "TOP LEFT"
                box = (box[0], corner[3] + 4)
            rect = (box[0], box[1], box[0] + side - 1, box[1] + side - 1)
            on = name in lit
            draw.rectangle(rect, fill=WHITE if on else BLACK, outline=YELLOW, width=2)
            draw.text(
                ((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2 + 1),
                name.upper(),
                font=label,
                fill=BLACK if on else YELLOW,
                anchor="mm",
            )
    return image


# --------------------------------------------------------------------------- the displays


@runtime_checkable
class Display(Protocol):
    def show(self, frame: Image.Image) -> None: ...

    def close(self) -> None: ...


class NullDisplay:
    """Shows nothing. For a station without a screen."""

    def show(self, frame: Image.Image) -> None:
        pass

    def close(self) -> None:
        pass


class PngFileDisplay:
    """Writes the latest frame to a PNG file, atomically (a temporary file, then a rename).

    Used until a screen exists. The folder must exist (``ConfigError`` otherwise). A write
    error later is logged once and never raised. ``close`` removes the file, so a stale
    frame cannot outlive the station.
    """

    def __init__(self, path: str) -> None:
        self._path = Path(path)
        if not self._path.parent.is_dir():
            raise ConfigError(
                f"The folder for the screen picture, {self._path.parent}, is missing."
            )
        self._partial = self._path.with_name(f".{self._path.name}.partial")
        self._failed = False

    def show(self, frame: Image.Image) -> None:
        try:
            frame.save(self._partial, "PNG")
            os.replace(self._partial, self._path)
        except Exception:
            if not self._failed:
                log.warning("The screen picture could not be written.", exc_info=True)
                self._failed = True
            with contextlib.suppress(OSError):
                self._partial.unlink(missing_ok=True)

    def close(self) -> None:
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            log.debug("Could not remove the screen picture.", exc_info=True)


class FramebufferDisplay:
    """A Linux framebuffer such as ``/dev/fb0``, in 16-bit RGB565 or 32-bit XRGB8888.

    The panel's geometry comes from sysfs (``virtual_size``, ``bits_per_pixel`` and, if it is
    there, ``stride``, under ``sysfs_root``/fbN). A wrong or missing device raises
    ``ConfigError`` here and nothing later: a write error in ``show`` is logged once. Frames
    are scaled to fit the panel, keeping their shape, on black. ``close`` blanks the panel.
    """

    def __init__(self, device: str = "/dev/fb0", *, sysfs_root: str = "/sys/class/graphics"):
        self._device = Path(device)
        info = Path(sysfs_root) / self._device.name
        try:
            width, height = (int(v) for v in (info / "virtual_size").read_text().split(","))
            bpp = int((info / "bits_per_pixel").read_text())
            stride_file = info / "stride"
            stride = int(stride_file.read_text()) if stride_file.exists() else width * bpp // 8
            with open(self._device, "r+b"):
                pass
        except (OSError, ValueError) as exc:
            raise ConfigError(f"The screen {device} cannot be used.") from exc
        if bpp not in (16, 32) or width <= 0 or height <= 0 or stride < width * bpp // 8:
            raise ConfigError(f"The screen {device} has a pixel format the station cannot draw.")
        self.size = (width, height)
        self._bpp = bpp
        self._stride = stride
        self._failed = False
        self._closed = False

    def _pixels(self, frame: Image.Image) -> bytes:
        width, height = self.size
        canvas = Image.new("RGB", self.size, BLACK)
        picture = frame.convert("RGB")
        scale = min(width / picture.width, height / picture.height)
        fitted = (max(1, round(picture.width * scale)), max(1, round(picture.height * scale)))
        if fitted != picture.size:
            picture = picture.resize(fitted, Image.Resampling.LANCZOS)
        canvas.paste(picture, ((width - fitted[0]) // 2, (height - fitted[1]) // 2))
        red, green, blue = canvas.split()
        if self._bpp == 16:  # RGB565, little-endian: the low byte first
            high = ImageChops.add(red.point(lambda v: v & 0xF8), green.point(lambda v: v >> 5))
            low = ImageChops.add(
                green.point(lambda v: (v << 3) & 0xE0), blue.point(lambda v: v >> 3)
            )
            data = Image.merge("LA", (low, high)).tobytes()
        else:  # XRGB8888, little-endian: bytes B, G, R, X
            data = Image.merge("RGBA", (blue, green, red, Image.new("L", self.size, 255))).tobytes()
        row = width * self._bpp // 8
        if self._stride == row:
            return data
        padding = bytes(self._stride - row)
        return b"".join(data[y * row : (y + 1) * row] + padding for y in range(height))

    def _write(self, data: bytes) -> None:
        try:
            with open(self._device, "r+b", buffering=0) as fb:
                fb.write(data)
        except Exception:
            if not self._failed:
                log.warning("The screen could not be written.", exc_info=True)
                self._failed = True

    def show(self, frame: Image.Image) -> None:
        if self._closed:
            return
        try:
            data = self._pixels(frame)
        except Exception:
            if not self._failed:
                log.warning("The frame could not be converted for the screen.", exc_info=True)
                self._failed = True
            return
        self._write(data)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._write(bytes(self._stride * self.size[1]))


# ------------------------------------------------------------- the Mini PiTFT's ST7789 panel

ST7789_PANEL = (135, 240)
"""The Mini PiTFT 1.14 inch panel in its own portrait: a 135 x 240 window inside the ST7789's
240 x 320 memory."""

ST7789_ROTATIONS: dict[int, tuple[int, int, int]] = {
    0: (0xC0, 53, 40),
    90: (0x60, 40, 53),
    180: (0x00, 52, 40),
    270: (0xA0, 40, 52),
}
"""For each rotation: the MADCTL byte, and the column and row where the visible window starts
in the controller's memory. A rotation is counted as Adafruit's examples count it: degrees
counter-clockwise from the panel's own portrait, which Adafruit's driver sets with MADCTL
0xC0 and offsets 53 and 40; 90 is the landscape of Adafruit's examples. 135 is odd inside 240,
so the window is 52 columns from one side and 53 from the other, and which one a rotation
sees depends on whether it mirrors the columns. The four agree with Adafruit's Arduino
driver (Adafruit_ST7789) and with TFT_eSPI for this panel."""

# ST7789 commands (Sitronix ST7789V datasheet, chapter 9.1).
_SWRESET, _SLPIN, _SLPOUT, _NORON, _INVON = 0x01, 0x10, 0x11, 0x13, 0x21
_DISPOFF, _DISPON, _CASET, _RASET, _RAMWR = 0x28, 0x29, 0x2A, 0x2B, 0x2C
_MADCTL, _COLMOD = 0x36, 0x3A
_COLMOD_RGB565 = 0x55
"""65K colours on the RGB interface and 16 bits a pixel on the control interface."""
_MADCTL_EXCHANGE = 0x20

SPIDEV_BUFSIZ = "/sys/module/spidev/parameters/bufsiz"
"""The largest single transfer the kernel's spidev takes (4096 unless set otherwise)."""
DEFAULT_TRANSFER = 4096
FORBID_SPI_ENV = "LASERSTATION_FORBID_SPI"


def rgb565(picture: Image.Image) -> bytes:
    """An RGB picture as the panel takes it: 16 bits a pixel, red in the top five bits, green
    in the middle six, blue in the bottom five, each pixel sent high byte first."""
    import numpy as np  # noqa: PLC0415  only where a panel is driven

    if picture.mode != "RGB":
        picture = picture.convert("RGB")
    raw = np.asarray(picture, dtype=np.uint8)
    value = (
        ((raw[..., 0].astype(np.uint16) & 0xF8) << 8)
        | ((raw[..., 1].astype(np.uint16) & 0xFC) << 3)
        | (raw[..., 2] >> 3)
    )
    return value.astype(">u2", copy=False).tobytes()


def _open_spidev(bus: int, device: int) -> Any:
    """``/dev/spidev<bus>.<device>`` through the ``spidev`` module (Debian's python3-spidev).
    Refused while ``LASERSTATION_FORBID_SPI=1``, which the tests set."""
    if os.environ.get(FORBID_SPI_ENV) == "1":
        raise ConfigError(f"This process may not open a real SPI device ({FORBID_SPI_ENV}=1).")
    import spidev  # noqa: PLC0415  only on the Pi, only here

    spi = spidev.SpiDev()
    spi.open(bus, device)
    return spi


def _spidev_bufsiz(path: str = SPIDEV_BUFSIZ) -> int:
    try:
        value = int(Path(path).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return DEFAULT_TRANSFER
    return value if value > 0 else DEFAULT_TRANSFER


class St7789Display:
    """The Adafruit Mini PiTFT's 1.14 inch ST7789 panel, driven from user space over
    ``/dev/spidev`` with gpiozero for the data/command pin, the backlight and an optional
    reset pin. No kernel display driver is used.

    ``show`` only swaps in the newest frame and returns. A small daemon thread starts the
    panel (the datasheet's sequence, the memory cleared to black before the display comes
    on), then writes each frame that differs from the one shown as one window write
    (CASET, RASET, RAMWR) in transfers of at most the size spidev allows. A frame of another
    size is fitted onto the panel, keeping its shape, on black.

    The backlight comes on with the first frame, goes to ``backlight_idle`` (0 is off; any
    value between 0 and 1 dims it by PWM) once nothing has changed for
    ``backlight_timeout_s`` (0: never), and comes back at the next change or ``wake``. While
    ``stay_lit(True)`` holds (the station's feeder sets it while the pedal is live, the hold
    runs or the laser fires), it never dims; only the rules below can darken it then.

    **The panel never shows an old picture lit.** The backlight is off while a frame cannot
    be converted (until a good one comes), while a transfer hangs for more than ``HANG_S``
    (found by the caller's next ``show`` or ``wake``, since the driver's thread is the one
    stuck), when no new frame has come for ``stale_after_s`` (None: never; the station's
    feeder sends one at least every 5 s, so silence means it stopped) or, while
    ``stay_lit(True)`` holds and ``stale_live_s`` is given, for ``stale_live_s`` (added
    2026-11-18, M1: the station's feeder then sends its page at least every 0.25 s, so a
    frozen HOLD goes dark within a second), and for good after ``go_dark``, which a process
    about to end without ``close`` calls. After a failed write
    the waiting frame is drawn as soon as the panel is started again, and every
    ``REFRESH_S`` the panel's settings and its frame are sent again, so a panel that lost
    them is right within a minute; nothing visible changes on one that kept them.

    ``on_glass`` (added 2026-11-18, M1) is the frame the panel shows, lit, as far as this
    driver can tell: the last frame it wrote, or found already there, while the panel is
    started, no transfer has hung past ``HANG_S``, the backlight is on and nothing has
    darkened it; None otherwise. While a new frame is being written it is still the old
    one. The station's feeder holds it to the page it decided, and the laser fires on a
    lift only if the panel showed LIFT when the foot came up.

    Nothing is ever raised into the caller after construction. A failed transfer is logged
    once and the panel is started again every ``RETRY_S``; ``healthy`` is False after a
    failure, while a transfer hangs for more than ``HANG_S``, and after ``close``. ``close``
    blanks the panel, puts it to sleep, switches the backlight off and releases the pins
    and the SPI device; it returns within about a second even if a transfer hangs.

    A pin or SPI device that cannot be used raises ``ConfigError`` here, with every pin
    freed again. ``spi``, ``open_spi``, ``pin_factory``, ``clock``, ``sleep`` and
    ``max_transfer`` are for tests.
    """

    HANG_S = 2.0
    RETRY_S = 5.0
    REFRESH_S = 60.0
    REASSERT_S = 1.0
    CLOSE_WAIT_S = 1.0
    TICK_S = 0.25
    SUMMARY_EVERY_S = 600.0
    BACKLIGHT_HZ = 500

    def __init__(
        self,
        *,
        spi_bus: int = 0,
        spi_device: int = 0,
        dc_pin: int = 25,
        backlight_pin: int | None = 22,
        reset_pin: int | None = None,
        rotation: int = 90,
        speed_hz: int = 16_000_000,
        backlight_timeout_s: float = 300.0,
        backlight_idle: float = 0.2,
        stale_after_s: float | None = None,
        stale_live_s: float | None = None,
        spi: Any = None,
        open_spi: Callable[[int, int], Any] | None = None,
        pin_factory: Any = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        max_transfer: int | None = None,
    ) -> None:
        if rotation not in ST7789_ROTATIONS:
            raise ConfigError("The screen's rotation must be 0, 90, 180 or 270.")
        self.rotation = rotation
        self._madctl, self._x_offset, self._y_offset = ST7789_ROTATIONS[rotation]
        width, height = ST7789_PANEL
        exchanged = bool(self._madctl & _MADCTL_EXCHANGE)
        self.size: tuple[int, int] = (height, width) if exchanged else (width, height)
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._timeout_s = backlight_timeout_s
        self._idle = backlight_idle
        self._stale_after_s = stale_after_s
        self._stale_live_s = stale_live_s
        self._max_transfer = max(1, max_transfer or _spidev_bufsiz())
        self._speed_hz = speed_hz
        self._devices: dict[str, Any] = {}
        self._backlight_lock = threading.Lock()
        self._black = bytes(self.size[0] * self.size[1] * 2)
        self._spi: Any = None
        # The SPI device first: where it cannot be opened (or the tests forbid it), no pin
        # is touched at all.
        try:
            self._spi = spi if spi is not None else (open_spi or _open_spidev)(spi_bus, spi_device)
            self._spi.max_speed_hz = speed_hz
            self._spi.mode = 0
        except ConfigError:
            self._release()
            raise
        except Exception as exc:
            self._release()
            raise ConfigError(
                f"The screen's SPI device /dev/spidev{spi_bus}.{spi_device} cannot be opened; "
                "is SPI switched on?"
            ) from exc
        self._claim(dc_pin, backlight_pin, reset_pin, pin_factory)

        self._pending: Image.Image | None = None
        self._taken: object = None
        self._shown: bytes | None = None
        self._frames = 0
        self._frames_since = 0
        self._summary_at = self._clock()
        self._changed_at = -math.inf
        self._woken_at = -math.inf
        self._stay_lit = False
        self._lit_at = -math.inf
        """When ``stay_lit`` last turned on: the live staleness counts from then at the earliest."""
        self._fed_at = self._clock()
        self._glass: Image.Image | None = None
        """The frame last written to the panel, or found already there (``on_glass``)."""
        self._refreshed_at = -math.inf
        self._level: float | None = None
        self._level_at = -math.inf
        self._bad_frame = False
        self._dark_for_good = False
        self._ready = False
        self._started_once = False
        self._ok = False
        self._failing = False
        self._retry_at = -math.inf
        self._busy_since: float | None = None
        self._closed = False
        self._warned: set[str] = set()
        self._kick = threading.Event()
        self._stopping = threading.Event()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="laserstation-screen", daemon=True)
        self._thread.start()

    def _claim(
        self, dc_pin: int, backlight_pin: int | None, reset_pin: int | None, pin_factory: Any
    ) -> None:
        from gpiozero import (  # noqa: PLC0415  only on the Pi, only here
            DigitalOutputDevice,
            PWMOutputDevice,
        )

        pins: list[tuple[str, int, Callable[[int], Any]]] = [
            ("data/command", dc_pin, lambda p: DigitalOutputDevice(p, pin_factory=pin_factory))
        ]
        if backlight_pin is not None:
            if 0.0 < self._idle < 1.0:
                pins.append(
                    (
                        "backlight",
                        backlight_pin,
                        lambda p: PWMOutputDevice(
                            p, frequency=self.BACKLIGHT_HZ, pin_factory=pin_factory
                        ),
                    )
                )
            else:
                pins.append(
                    (
                        "backlight",
                        backlight_pin,
                        lambda p: DigitalOutputDevice(p, pin_factory=pin_factory),
                    )
                )
        if reset_pin is not None:
            pins.append(
                (
                    "reset",
                    reset_pin,
                    lambda p: DigitalOutputDevice(p, initial_value=True, pin_factory=pin_factory),
                )
            )
        for name, pin, make in pins:
            try:
                self._devices[name] = make(pin)
            except Exception as exc:
                self._release()
                raise ConfigError(f"GPIO{pin} for the screen's {name} pin cannot be used.") from exc

    # ------------------------------------------------------------------ the caller's side

    @property
    def healthy(self) -> bool:
        """Whether the panel is started and its last transfer worked, right now; since
        2026-11-18 also False after ``go_dark``."""
        busy = self._busy_since
        hung = busy is not None and time.monotonic() - busy > self.HANG_S
        return self._ok and not hung and not self._closed and not self._dark_for_good

    @property
    def showing(self) -> bool:
        """Whether a picture is up and lit, or will be at the next change (added 2026-11-18,
        after review, for the screen's part in arming): a first frame came, the last one could
        be converted, a new one came within ``stale_after_s``, and ``go_dark`` was not called.
        A backlight dimmed for want of a change still counts as showing."""
        stale = self._stale(self._clock())
        return self._frames > 0 and not self._bad_frame and not self._dark_for_good and not stale

    @property
    def on_glass(self) -> Image.Image | None:
        """The frame the panel shows, lit, as far as this driver can tell (added 2026-11-18,
        M1): the last frame it wrote, or found already there, while the panel is started, no
        transfer has hung past ``HANG_S``, the backlight is on and nothing has darkened it.
        None otherwise. Read from any thread."""
        frame = self._glass
        if frame is None or self._closed or not self._ready:
            return None
        if self._bad_frame or self._dark_for_good or self._stale(self._clock()):
            return None
        busy = self._busy_since
        if busy is not None and time.monotonic() - busy > self.HANG_S:
            return None
        level = self._level
        if self._devices.get("backlight") is not None and (level is None or level <= 0.0):
            return None
        return frame

    def show(self, frame: Image.Image) -> None:
        if self._closed:
            return
        self._fed_at = self._clock()
        self._pending = frame
        self._kick.set()
        self._dark_while_hung()

    def wake(self) -> None:
        """Bring the backlight back, as a button press does."""
        if self._closed:
            return
        self._woken_at = self._clock()
        self._kick.set()
        self._dark_while_hung()

    def stay_lit(self, lit: bool) -> None:
        """While ``lit``, the backlight never dims for want of a change (added 2026-11-18:
        while the pedal is live, during the hold and while the laser fires, the screen is the
        only indicator). Only the idle timeout is suspended: a frame that cannot be
        converted, a hanging transfer, a feeder gone silent (``stale_after_s``) and
        ``go_dark`` still switch it off."""
        if self._closed or bool(lit) == self._stay_lit:
            return
        if lit:
            self._lit_at = self._clock()  # before the flag: never stale for an old frame
        self._stay_lit = bool(lit)
        self._kick.set()

    def go_dark(self) -> None:
        """Switch the backlight off at once and for good, from any thread and without the SPI
        bus: for a process about to end without ``close`` (the station's watchdog). The panel
        keeps its picture, unlit. Never raises."""
        with self._backlight_lock:
            self._dark_for_good = True
            self._backlight_off_locked()
            self._level = None

    def _dark_while_hung(self) -> None:
        """On the caller's side, because the driver's own thread is the one stuck: while a
        transfer hangs, the half-written or old picture is not left lit. The driver sets the
        backlight again once the transfer returns."""
        busy = self._busy_since
        if busy is not None and time.monotonic() - busy > self.HANG_S:
            with self._backlight_lock:
                self._backlight_off_locked()
                self._level = None

    def close(self) -> None:
        first = not self._closed
        self._closed = True
        self._stopping.set()
        self._kick.set()
        if not self._done.wait(self.CLOSE_WAIT_S):
            if first:
                log.warning("The screen could not be blanked: a transfer to it is hanging.")
            self._backlight_off()

    # ------------------------------------------------------------------- the thread

    def _run(self) -> None:
        try:
            while not self._stopping.is_set():
                try:
                    self._step()
                except Exception:  # a bug, not hardware: keep going, unhealthy
                    self._fail("thread", "The screen hit an unexpected error.")
                self._kick.wait(self.TICK_S)
                self._kick.clear()
        finally:
            self._finish()
            self._done.set()

    def _step(self) -> None:
        now = self._clock()
        if not self._ready:
            if now < self._retry_at:
                return
            try:
                self._start_panel()
            except Exception:
                self._lost(now)
                return
            self._refreshed_at = now
            self._taken = None  # the frame waiting since the failure is drawn now
        frame = self._pending
        if frame is not None and frame is not self._taken:
            self._taken = frame
            self._draw(frame, now)
        elif self._shown is not None and now - self._refreshed_at >= self.REFRESH_S:
            self._refresh(now)
        if self._ready:
            self._backlight_step(now)
        self._summary(now)

    def _lost(self, now: float) -> None:
        """A transfer failed: dark, and the panel is started again after ``RETRY_S``."""
        self._fail("spi", "The screen could not be written; it is tried again every 5 s.")
        self._ready = False
        self._shown = None
        self._glass = None
        self._retry_at = now + self.RETRY_S
        self._set_backlight(0.0)

    def _draw(self, frame: Image.Image, now: float) -> None:
        try:
            data = self._pixels(frame)
        except Exception:
            self._fail("frame", "A picture could not be converted for the screen.")
            self._bad_frame = True  # dark until a good one: never the old picture lit
            return
        self._bad_frame = False
        if data == self._shown and self._frames > 0:
            self._glass = frame  # the same picture is already there
            return
        try:
            self._window(data)
        except Exception:
            self._lost(now)
            return
        self._glass = frame
        self._shown = data
        self._changed_at = now
        self._frames += 1
        self._frames_since += 1
        self._good()
        if self._frames == 1:
            log.info("The screen shows its first frame.")

    def _start_panel(self) -> None:
        """The datasheet's start: reset, sleep out, 16-bit colour, the rotation, inversion on
        (this panel needs it), normal mode, the memory cleared to black, display on."""
        reset = self._devices.get("reset")
        if reset is not None:
            reset.off()
            self._sleep(0.01)
            reset.on()
            self._sleep(0.12)
        self._command(_SWRESET)
        self._sleep(0.15)  # 5 ms; 120 ms before sleep-out when it was asleep
        self._command(_SLPOUT)
        self._sleep(0.12)  # 5 ms; 120 ms before any sleep-in
        self._settings()
        self._glass = None  # its memory is cleared to black next
        self._window(self._black)
        self._command(_DISPON)
        self._sleep(0.01)
        self._shown = self._black
        if not self._started_once:
            self._started_once = True
            log.info(
                "The screen is started: ST7789 %d x %d, rotation %d, SPI at %d MHz in "
                "transfers of %d bytes.",
                self.size[0],
                self.size[1],
                self.rotation,
                self._speed_hz // 1_000_000,
                self._max_transfer,
            )
        self._ready = True
        self._good()

    def _settings(self) -> None:
        """16-bit colour, the rotation, inversion on (this panel needs it), normal mode."""
        self._command(_COLMOD, bytes([_COLMOD_RGB565]))
        self._command(_MADCTL, bytes([self._madctl]))
        self._command(_INVON)
        self._command(_NORON)

    def _refresh(self, now: float) -> None:
        """The settings and the shown frame sent again, without a reset and without clearing
        the memory: a panel that kept them shows no change, and one that lost them (a loose
        board, a static spark) is right again. The frame goes before display-on, so a panel
        that was reset never shows its noise."""
        shown = self._shown
        if shown is None:
            return
        try:
            self._command(_SLPOUT)
            self._sleep(0.01)  # 5 ms after sleep-out
            self._settings()
            self._window(shown)
            self._command(_DISPON)
        except Exception:
            self._lost(now)
            return
        self._refreshed_at = now

    def _pixels(self, frame: Image.Image) -> bytes:
        picture = frame if frame.mode == "RGB" else frame.convert("RGB")
        if picture.size != self.size:
            width, height = self.size
            scale = min(width / picture.width, height / picture.height)
            fitted = (max(1, round(picture.width * scale)), max(1, round(picture.height * scale)))
            canvas = Image.new("RGB", self.size, BLACK)
            canvas.paste(
                picture.resize(fitted, Image.Resampling.LANCZOS),
                ((width - fitted[0]) // 2, (height - fitted[1]) // 2),
            )
            picture = canvas
        return rgb565(picture)

    def _window(self, data: bytes) -> None:
        width, height = self.size
        x, y = self._x_offset, self._y_offset
        self._command(_CASET, struct.pack(">HH", x, x + width - 1))
        self._command(_RASET, struct.pack(">HH", y, y + height - 1))
        self._command(_RAMWR, data)

    def _command(self, command: int, data: bytes = b"") -> None:
        dc = self._devices["data/command"]
        self._busy_since = time.monotonic()
        try:
            dc.off()
            self._spi.writebytes2(bytes([command]))
            if data:
                dc.on()
                view = memoryview(data)
                for start in range(0, len(data), self._max_transfer):
                    self._spi.writebytes2(view[start : start + self._max_transfer])
        finally:
            self._busy_since = None

    def _stale(self, now: float) -> bool:
        """No new frame for too long: ``stale_live_s`` while told to stay lit, counted from the
        later of the last frame and that moment, else ``stale_after_s``."""
        if self._stay_lit and self._stale_live_s is not None:
            return now - max(self._fed_at, self._lit_at) > self._stale_live_s
        return self._stale_after_s is not None and now - self._fed_at > self._stale_after_s

    def _stale_limit(self) -> float | None:
        if self._stay_lit and self._stale_live_s is not None:
            return self._stale_live_s
        return self._stale_after_s

    def _backlight_step(self, now: float) -> None:
        stale = self._stale(now)
        if stale and "stale" not in self._warned:
            self._warned.add("stale")
            log.warning(
                "No new picture reached the screen for %g s, so its backlight is off until one "
                "comes.",
                self._stale_limit(),
            )
        if self._frames == 0 or self._bad_frame or self._dark_for_good or stale:
            self._set_backlight(0.0, now)
            return
        quiet = now - max(self._changed_at, self._woken_at)
        bright = self._stay_lit or self._timeout_s <= 0 or quiet < self._timeout_s
        self._set_backlight(1.0 if bright else self._idle, now)

    def _set_backlight(self, level: float, now: float | None = None) -> None:
        """Drive the backlight to ``level``. The same level is driven again every
        ``REASSERT_S`` (added 2026-11-18, after review): something outside this process may
        have changed the pin (``screenoff`` pulls GPIO22 low with ``pinctrl`` after each
        failed start of the service while ``laserctl rehearse`` holds the screen), and only the
        level this thread has just decided is ever driven again, so a stale picture, a bad
        frame and ``go_dark`` still win."""
        with self._backlight_lock:
            if self._dark_for_good and level > 0.0:
                return
            device = self._devices.get("backlight")
            if device is None:
                return
            due = now is None or now - self._level_at >= self.REASSERT_S
            if level == self._level and not due:
                return
            try:
                device.value = level
            except Exception:
                self._fail("backlight", "The screen's backlight could not be set.")
                return
            self._level = level
            if now is not None:
                self._level_at = now

    def _backlight_off(self) -> None:
        with self._backlight_lock:
            self._backlight_off_locked()

    def _backlight_off_locked(self) -> None:
        device = self._devices.get("backlight")
        if device is None:
            return
        try:
            device.off()
        except Exception:
            log.debug("Could not switch the screen's backlight off.", exc_info=True)

    def _summary(self, now: float) -> None:
        if now - self._summary_at < self.SUMMARY_EVERY_S:
            return
        if self._frames_since:
            log.info(
                "The screen wrote %d frames in the last %d min.",
                self._frames_since,
                round((now - self._summary_at) / 60),
            )
        self._summary_at = now
        self._frames_since = 0

    def _good(self) -> None:
        self._ok = True
        if self._failing:
            self._failing = False
            log.info("The screen works again.")

    def _fail(self, key: str, message: str) -> None:
        self._ok = False
        self._failing = True
        if key not in self._warned:
            self._warned.add(key)
            log.warning(message, exc_info=True)

    def _finish(self) -> None:
        """On the way out: blank the panel and put it to sleep, backlight off, all freed."""
        self._ok = False
        self._glass = None
        if self._ready:
            try:
                self._window(self._black)
                self._command(_DISPOFF)
                self._command(_SLPIN)
            except Exception:
                log.debug("Could not blank the screen.", exc_info=True)
        self._ready = False
        self._backlight_off()
        self._release()

    def _release(self) -> None:
        with self._backlight_lock:
            devices, self._devices = self._devices, {}
        for device in devices.values():
            try:
                device.close()
            except Exception:
                log.debug("Could not release a screen pin.", exc_info=True)
        if self._spi is not None:
            try:
                self._spi.close()
            except Exception:
                log.debug("Could not close the screen's SPI device.", exc_info=True)
            self._spi = None
