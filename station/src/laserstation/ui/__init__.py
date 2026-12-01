"""What the owner sees at the machine: lamps, a buzzer, a screen and the printed card.

- ``problems``: the fixed list of problems (flash count, sentence, action, what clears it).
- ``indicator``: the lamp table (``frame_for``), the rhythms (``lamp_is_lit``) and the lamps.
- ``display``: the screen frame (``render_frame``), the printed card and the screens.

Importing this package loads neither Pillow nor gpiozero. The display names are loaded on
first use, and gpiozero only inside the GPIO indicators.
"""

from __future__ import annotations

import importlib
from typing import Any

from laserstation.ui.indicator import (
    Blink,
    FourLampIndicator,
    Indicator,
    LampFrame,
    NullIndicator,
    OnboardLampIndicator,
    RecordingIndicator,
    RgbLampIndicator,
    frame_for,
    lamp_is_lit,
)
from laserstation.ui.problems import PROBLEMS, ProblemText, shown_problem

_FROM_DISPLAY = (
    "Display",
    "FramebufferDisplay",
    "NullDisplay",
    "PngFileDisplay",
    "render_frame",
    "render_operator_card",
)

__all__ = [
    "PROBLEMS",
    "Blink",
    "Display",
    "FourLampIndicator",
    "FramebufferDisplay",
    "Indicator",
    "LampFrame",
    "NullDisplay",
    "NullIndicator",
    "OnboardLampIndicator",
    "PngFileDisplay",
    "ProblemText",
    "RecordingIndicator",
    "RgbLampIndicator",
    "frame_for",
    "lamp_is_lit",
    "render_frame",
    "render_operator_card",
    "shown_problem",
]


def __getattr__(name: str) -> Any:
    """The display names, imported (with Pillow) only when first asked for."""
    if name in _FROM_DISPLAY:
        return getattr(importlib.import_module("laserstation.ui.display"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
