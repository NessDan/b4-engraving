"""Pure geometry for the engraving station: artwork in, laser paths out. No I/O.

Heavy third-party submodules (``region``, ``render``, ``normalize``) are loaded on demand so
importing ``laserstation.geometry`` or its stdlib submodules does not pull in ``numpy``,
``shapely``, ``PIL`` or ``svgelements``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from laserstation.geometry.flatten import flatten_cubic, flatten_quadratic
from laserstation.geometry.hatch import Segment, hatch
from laserstation.geometry.profile import (
    ProfileLimits,
    check_profile_svg,
    parse_profile_svg,
    write_profile_svg,
)
from laserstation.geometry.strokefont import SUPPORTED, text_polylines, text_width
from laserstation.geometry.transform import FaceToField

if TYPE_CHECKING:
    from laserstation.geometry.normalize import NormalizeReport, normalize_paths, normalize_svg
    from laserstation.geometry.region import Region
    from laserstation.geometry.render import render_preview, render_region, render_segments

_LAZY_EXPORTS: dict[str, str] = {
    "NormalizeReport": "normalize",
    "Region": "region",
    "normalize_paths": "normalize",
    "normalize_svg": "normalize",
    "render_preview": "render",
    "render_region": "render",
    "render_segments": "render",
}

__all__ = [
    "SUPPORTED",
    "FaceToField",
    "NormalizeReport",
    "ProfileLimits",
    "Region",
    "Segment",
    "check_profile_svg",
    "flatten_cubic",
    "flatten_quadratic",
    "hatch",
    "normalize_paths",
    "normalize_svg",
    "parse_profile_svg",
    "render_preview",
    "render_region",
    "render_segments",
    "text_polylines",
    "text_width",
    "write_profile_svg",
]


def __getattr__(name: str) -> object:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(f"{__name__}.{module_name}")
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *__all__])
