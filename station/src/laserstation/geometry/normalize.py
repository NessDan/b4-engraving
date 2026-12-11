"""Convert rich SVG artwork, such as the factory files, into the engraving profile.

The profile (``docs/engraving-profile.md``) is tiny on purpose. Artwork made in a drawing
program is not: it has groups, transforms, nested ``<svg>`` viewports, CSS classes,
strokes, guide lines in other colours and hidden layers. This module turns such a file
into the filled outlines a browser would paint in the engrave colours, and writes them as
a profile file.

What gets engraved is what a browser shows in an engrave colour:

- A shape's fill or stroke is engraved when its colour is one of ``engrave_colors``. A
  stroke becomes the filled outline of the stroke, with its width, caps, joins, miter
  limit and dashes, worked out in the shape's own coordinates and then transformed, as
  SVG does.
- Paint in any other colour is not engraved and is counted in the report. Where such
  paint is drawn *over* engraved paint it hides it in the browser, so it is cut out of
  the engraving too (white keycaps on a black keyboard, for example), and counted again
  as "covers engraving".
- Content that overflows a nested ``<svg>`` viewport is clipped, as the browser clips it.
- Explicit ``<clipPath>`` references (``clip-path="url(#id)"``, honoring ``clip-rule`` and
  ``clipPathUnits``) clip engraved and covering paint to the clip path's filled silhouette.
- Hidden content (``display: none``, ``visibility: hidden``, opacity 0) is skipped and
  counted.
- Engraved parts narrower than ``THIN_PART_MM`` (0.002 mm) are dropped and counted: a
  browser does not show them, and the laser would burn each one a beam wide.

Anything that cannot be turned into one tone is refused with ArtworkError rather than
guessed: text, images, masks, filters, gradients, patterns, markers, paint
that is partly transparent in an engrave colour, and CSS this module does not understand.
An unknown colour is refused, never taken for black.

The file is read with this module's own tree walker, which does the cascade, the
transforms and the viewports. svgelements is used only to turn one element into its
segments (path data, rectangles, circles, ellipses, polygons) and to look up colour
names, and it is imported inside the functions that need it. Geometry is always taken
from ``shape.segments(transformed=True)``: svgelements leaves the transform of a rotated
ellipse on the element, and other ways of reading the shape then return it unrotated.
Here every shape is built without a transform and the walker applies the full transform
to the segments itself.
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree

import shapely
from shapely import affinity

from laserstation.errors import ArtworkError
from laserstation.geometry.flatten import flatten_cubic, flatten_quadratic
from laserstation.geometry.profile import _GRID_NUMBER, SVG_NAMESPACE, _three_decimals
from laserstation.geometry.region import Region
from laserstation.model import Artwork, Bounds, FilledPath, Point

log = logging.getLogger(__name__)

MAX_INPUT_BYTES = 10_000_000
"""The largest rich file accepted. The factory files are about 120 KB."""

MAX_ELEMENTS = 200_000
"""The most elements one file may render, counting each ``<use>`` copy again."""

MAX_DEPTH = 200
"""The deepest nesting of elements accepted."""

ROOT_SCALE_TOLERANCE = 0.005
"""How far the root's millimetres per user unit may be from 1."""

THIN_PART_MM = 0.002
"""Engraved parts narrower than this are dropped. A browser does not show them (a strip
0.001 mm wide covers 2% of a pixel at 20 px/mm), and the laser would burn each as a line
its own beam wide. Files written with three decimals leave such strips where shapes
should meet: the bottom label's QR modules sit 0.001 mm apart, so hatch lines ran along
the strips between them, across the code."""

_THIN_PART_MITRE_LIMIT = 50.0
"""Mitred offsets so corners stay sharp, up to this ratio so tips down to about 2 degrees
survive the narrowing and widening unchanged; only strips go."""

_SVG = "{" + SVG_NAMESPACE + "}"
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"

Affine = tuple[float, float, float, float, float, float]
"""An SVG matrix (a, b, c, d, e, f): x' = a x + c y + e, y' = b x + d y + f."""

_IDENTITY: Affine = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


@dataclass(frozen=True)
class NormalizeReport:
    """What the conversion did."""

    engraved_shapes: int
    """How many shapes (each ``<use>`` copy counted again) gave at least one engraved paint."""
    ignored: tuple[tuple[str, int], ...]
    """(reason, count) for everything not engraved, sorted by reason. For example
    ("stroke #2f7de1", 3), ("display none", 40) or ("covers engraving: fill #ffffff", 2)."""
    bounds_mm: Bounds | None
    """Bounding box of the engraved area in FACE millimetres."""


def normalize_svg(
    data: bytes,
    *,
    face_width_mm: float = 80.0,
    face_height_mm: float = 61.0,
    engrave_colors: frozenset[str] = frozenset({"#000000"}),
    tolerance_mm: float = 0.01,
) -> tuple[bytes, NormalizeReport]:
    """Convert a rich SVG into a profile file, and report what was and was not engraved.

    The root's user units must be millimetres on the face, with the face's corner at user
    (0, 0), as in the factory artwork. Curves stay curves (arcs become cubic curves);
    shapes made by stroking, clipping or covering come out as straight-line outlines
    within ``tolerance_mm`` of the true shape.

    The result is not checked against the engrave window; ``parse_profile_svg`` does that.
    Every coordinate is written on the profile's 0.001 mm grid (rule 9): rounded to three
    decimals, with no exponent and no plus sign, 0 where it rounds to -0, and a space
    between every two numbers.

    Raises ArtworkError for a file that cannot be converted faithfully, that engraves
    nothing, or that reaches beyond 999.999 mm either way, which rule 9 cannot write.
    Raises ValueError for a tolerance that is not a positive finite number or an engrave
    colour that is not a colour.
    """
    items, report = _normalize(data, face_width_mm, face_height_mm, engrave_colors, tolerance_mm)
    return _write_profile(items, face_width_mm, face_height_mm), report


def normalize_paths(
    data: bytes,
    *,
    face_width_mm: float = 80.0,
    face_height_mm: float = 61.0,
    engrave_colors: frozenset[str] = frozenset({"#000000"}),
    tolerance_mm: float = 0.01,
) -> tuple[tuple[FilledPath, ...], NormalizeReport]:
    """The same conversion as ``normalize_svg``, as flattened paths instead of a file.

    Curves are flattened to within ``tolerance_mm``. This is the geometry the profile
    file describes, before it is rounded to three decimals: tests compare the two.
    """
    items, report = _normalize(data, face_width_mm, face_height_mm, engrave_colors, tolerance_mm)
    return tuple(item.filled_path(tolerance_mm) for item in items), report


# ----------------------------------------------------------------------- the walk


def _normalize(
    data: bytes,
    face_width_mm: float,
    face_height_mm: float,
    engrave_colors: frozenset[str],
    tolerance_mm: float,
) -> tuple[list[_Item], NormalizeReport]:
    import svgelements  # noqa: PLC0415 - only this module may need it, and only here

    if not isinstance(data, bytes):
        raise TypeError("the artwork must be given as bytes")
    if not (math.isfinite(tolerance_mm) and tolerance_mm > 0.0):
        raise ValueError("the tolerance must be a positive, finite number of millimetres")
    for size in (face_width_mm, face_height_mm):
        if not (math.isfinite(size) and size > 0.0):
            raise ValueError("the face size must be a positive, finite number of millimetres")

    colours = _Colours(svgelements)
    engrave = set()
    for text in engrave_colors:
        try:
            engrave.add(colours.parse(text)[0])
        except ArtworkError as bad:
            raise ValueError(f"{text!r} is not a colour") from bad

    root = _read_xml(data)
    walker = _Walker(
        svgelements=svgelements,
        colours=colours,
        engrave=frozenset(engrave),
        tolerance=tolerance_mm,
        rules=_collect_css(root),
        ids=_collect_ids(root),
    )
    walker.walk_root(root)

    items = [item for item in walker.items if not item.is_empty()]
    thinned = sum(_drop_thin_parts(item, tolerance_mm) for item in items)
    if thinned:
        walker.ignored[f"parts thinner than {THIN_PART_MM:g} mm"] += thinned
        items = [item for item in items if not item.is_empty()]
    region = Region.from_artwork(
        Artwork(
            face_width_mm=float(face_width_mm),
            face_height_mm=float(face_height_mm),
            paths=tuple(item.filled_path(tolerance_mm) for item in items),
            sha256="",
        )
    )
    if region.is_empty:
        raise ArtworkError(
            "The artwork has nothing in the engrave colours, so there is nothing to engrave."
        )
    report = NormalizeReport(
        engraved_shapes=walker.engraved_shapes,
        ignored=tuple(sorted(walker.ignored.items())),
        bounds_mm=region.bounds,
    )
    return items, report


def _drop_thin_parts(item: _Item, tolerance: float) -> bool:
    """Remove the item's engraved parts narrower than ``THIN_PART_MM``.

    The area is narrowed by half that width and widened again (a morphological opening),
    which leaves everything wider unchanged and loses every strip narrower. What the
    opening adds by rounding, it may not keep: the result is cut back to the original.
    The item is only changed when that removes more than a sliver, so ordinary artwork
    keeps its curves. Returns True if the item was changed.
    """
    area = item.geometry(tolerance)
    half = THIN_PART_MM / 2.0
    mitred = {"join_style": "mitre", "mitre_limit": _THIN_PART_MITRE_LIMIT}
    eroded = shapely.buffer(area, -half, **mitred)
    if not shapely.is_valid(eroded):
        eroded = _polygonal(shapely.make_valid(eroded))
    opened = shapely.buffer(eroded, half, **mitred)
    if not shapely.is_valid(opened):
        opened = _polygonal(shapely.make_valid(opened))
    kept = shapely.intersection(opened, area)
    if area.area - kept.area <= _SLIVER_MM2:
        return False
    item.replace(kept)
    return True


def _read_xml(data: bytes) -> ElementTree.Element:
    if len(data) > MAX_INPUT_BYTES:
        raise ArtworkError(f"The artwork file is larger than {MAX_INPUT_BYTES:,} bytes.")
    if b"<!ENTITY" in data:
        raise ArtworkError("The artwork file declares XML entities, which are not accepted.")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as not_xml:
        raise ArtworkError("The artwork file is not well-formed XML.") from not_xml
    if root.tag != _SVG + "svg":
        raise ArtworkError("The artwork file's outermost element is not <svg>.")
    return root


def _collect_ids(root: ElementTree.Element) -> dict[str, ElementTree.Element]:
    """Elements by id. As in a browser, the first element with an id wins."""
    ids: dict[str, ElementTree.Element] = {}
    for element in root.iter():
        name = element.get("id")
        if name is not None and name not in ids:
            ids[name] = element
    return ids


_NOT_RENDERED = frozenset(
    {
        "defs", "style", "title", "desc", "metadata", "linearGradient", "radialGradient",
        "pattern", "clipPath", "mask", "marker", "symbol", "filter", "script", "font",
        "font-face", "color-profile", "cursor", "view", "animate", "animateMotion",
        "animateTransform", "set", "mpath", "stop",
    }
)  # fmt: skip

_REFUSED = frozenset(
    {
        "text", "tspan", "textPath", "image", "foreignObject", "switch", "video", "audio",
        "canvas", "iframe",
    }
)  # fmt: skip

_SHAPES = frozenset({"path", "rect", "circle", "ellipse", "line", "polyline", "polygon"})
_CONTAINERS = frozenset({"g", "a"})
_CLIP_URL = re.compile(r"url\(\s*(['\"]?)#([^'\"\)\s]+)\1\s*\)", re.IGNORECASE)


@dataclass
class _Context:
    """What an element inherits from where it stands."""

    ctm: Affine
    """From the element's parent's user space to FACE millimetres."""
    style: dict[str, str]
    """The parent's computed style."""
    viewport: tuple[float, float]
    """Width and height, in the parent's user units, of the nearest viewport."""
    clip: shapely.Geometry | None
    """The area nested viewports leave visible, in FACE millimetres. None: no limit."""
    opacity: float
    """The product of the ancestors' opacity."""
    depth: int
    chain: tuple[int, ...]
    """id() of every element being drawn on the way here, to catch <use> loops."""
    clip_path: shapely.Geometry | None = None
    """The area explicit <clipPath> references leave visible, in FACE millimetres."""


@dataclass
class _Walker:
    svgelements: Any
    colours: _Colours
    engrave: frozenset[str]
    tolerance: float
    rules: list[_Rule]
    ids: dict[str, ElementTree.Element]
    items: list[_Item] = field(default_factory=list)
    ignored: Counter[str] = field(default_factory=Counter)
    engraved_shapes: int = 0
    visited: int = 0

    # -------------------------------------------------------------- structure

    def walk_root(self, root: ElementTree.Element) -> None:
        style = _computed_style(root, "svg", self.rules, _INITIAL_STYLE)
        if root.get("transform") is not None:
            raise ArtworkError("The outermost <svg> has a transform, which is not accepted.")
        view_box = _view_box(root.get("viewBox"))
        if view_box is None:
            raise ArtworkError("The outermost <svg> has no viewBox, so its units are unknown.")
        _, _, view_width, view_height = view_box
        for name, units in (("width", view_width), ("height", view_height)):
            size_mm = _absolute_mm(root.get(name), name)
            scale = size_mm / units
            if abs(scale - 1.0) > ROOT_SCALE_TOLERANCE:
                raise ArtworkError(
                    f"The outermost <svg> is {scale:.4g} mm per unit in {name}; "
                    "it must be 1 millimetre per unit."
                )
        if style["display"] == "none":
            raise ArtworkError("The outermost <svg> is not displayed, so nothing would engrave.")
        self._refuse_effects("svg", style)
        context = _Context(
            ctm=_IDENTITY,
            style=style,
            viewport=(view_width, view_height),
            clip=None,
            opacity=_opacity(style["opacity"]),
            depth=0,
            chain=(id(root),),
            clip_path=None,
        )
        self._apply_clip_path("svg", context)
        self._children(root, context)

    def _children(self, element: ElementTree.Element, context: _Context) -> None:
        for child in element:
            self._walk(child, context)

    def _walk(self, element: ElementTree.Element, parent: _Context) -> None:
        if not isinstance(element.tag, str) or not element.tag.startswith(_SVG):
            return  # comments, and elements of other programs (Inkscape, Illustrator)
        tag = element.tag[len(_SVG) :]
        self.visited += 1
        if self.visited > MAX_ELEMENTS:
            raise ArtworkError(f"The artwork has more than {MAX_ELEMENTS:,} elements to draw.")
        if parent.depth >= MAX_DEPTH:
            raise ArtworkError(f"The artwork nests elements more than {MAX_DEPTH} deep.")
        if tag in _NOT_RENDERED:
            return

        style = _computed_style(element, tag, self.rules, parent.style)
        if style["display"] == "none":
            self.ignored["display none"] += _count_shapes(element)
            return
        if tag in _REFUSED:
            raise ArtworkError(
                f"The file contains a <{tag}> element; text and images must be turned into "
                "outlines first."
            )
        self._refuse_effects(tag, style)

        context = _Context(
            ctm=parent.ctm,
            style=style,
            viewport=parent.viewport,
            clip=parent.clip,
            opacity=parent.opacity * _opacity(style["opacity"]),
            depth=parent.depth + 1,
            chain=(*parent.chain, id(element)),
            clip_path=parent.clip_path,
        )
        if tag in _CONTAINERS:
            context.ctm = _compose(parent.ctm, _transform(element.get("transform")))
            self._apply_clip_path(tag, context)
            self._children(element, context)
        elif tag == "svg":
            if element.get("transform") is not None:
                raise ArtworkError("A nested <svg> has a transform, which is not accepted.")
            self._viewport(element, tag, context, size_from=element)
        elif tag == "use":
            self._use(element, context)
        elif tag in _SHAPES:
            context.ctm = _compose(parent.ctm, _transform(element.get("transform")))
            self._shape(element, tag, context)
        else:
            self.ignored[f"unknown element <{tag}>"] += 1

    def _refuse_effects(self, tag: str, style: dict[str, str]) -> None:
        for name, what in (
            ("mask", "a mask"),
            ("filter", "a filter"),
        ):
            if style[name] != "none":
                raise ArtworkError(
                    f"A <{tag}> element uses {what}, which the converter cannot turn into outlines."
                )
        if style["transform"] != "none":
            raise ArtworkError(f"A <{tag}> element has a CSS transform, which is not accepted.")

    def _apply_clip_path(
        self, tag: str, context: _Context, local_bounds: Bounds | None = None
    ) -> None:
        raw = context.style["clip-path"].strip()
        if raw.lower() == "none":
            return
        area = self._resolve_clip_path(raw, tag, context, local_bounds)
        context.clip_path = (
            area
            if context.clip_path is None
            else _polygonal(shapely.intersection(context.clip_path, area))
        )

    def _resolve_clip_path(
        self,
        raw: str,
        tag: str,
        context: _Context,
        local_bounds: Bounds | None = None,
    ) -> shapely.Geometry:
        match = _CLIP_URL.fullmatch(raw)
        if match is None:
            raise ArtworkError(
                f"A <{tag}> element uses clip-path {raw[:40]!r}, which the converter cannot turn "
                "into outlines."
            )
        target_id = match.group(2)
        clip_el = self.ids.get(target_id)
        if clip_el is None or clip_el.tag != _SVG + "clipPath":
            raise ArtworkError(
                f"A <{tag}> element refers to clipPath #{target_id[:40]}, which is not a "
                "<clipPath> in the file."
            )
        if id(clip_el) in context.chain:
            raise ArtworkError("A <clipPath> refers to itself.")
        if context.depth >= MAX_DEPTH:
            raise ArtworkError(f"The artwork nests elements more than {MAX_DEPTH} deep.")

        clip_style = _computed_style(clip_el, "clipPath", self.rules, _INITIAL_STYLE)
        self._refuse_effects("clipPath", clip_style)
        if clip_style["display"] == "none":
            return shapely.Polygon()

        units = clip_el.get("clipPathUnits", "userSpaceOnUse").strip()
        if units == "userSpaceOnUse":
            base_ctm = context.ctm
            clip_viewport = context.viewport
        elif units == "objectBoundingBox":
            if local_bounds is None or not all(math.isfinite(v) for v in local_bounds):
                raise ArtworkError(
                    'A <clipPath> with clipPathUnits="objectBoundingBox" may be used only on a '
                    "shape."
                )
            x0, y0, x1, y1 = local_bounds
            width, height = x1 - x0, y1 - y0
            if width <= 0.0 or height <= 0.0:
                return shapely.Polygon()
            base_ctm = _compose(context.ctm, (width, 0.0, 0.0, height, x0, y0))
            clip_viewport = (1.0, 1.0)
        else:
            raise ArtworkError(f"A <clipPath> has unknown clipPathUnits {units[:40]!r}.")

        clip_ctm = _compose(base_ctm, _transform(clip_el.get("transform")))
        clip_ctx = _Context(
            ctm=clip_ctm,
            style=clip_style,
            viewport=clip_viewport,
            clip=None,
            opacity=1.0,
            depth=context.depth + 1,
            chain=(*context.chain, id(clip_el)),
            clip_path=None,
        )
        parts: list[shapely.Geometry] = []
        for child in clip_el:
            self._clip_walk(child, clip_ctx, parts)
        area = _polygonal(shapely.unary_union(parts)) if parts else shapely.Polygon()
        outer_raw = clip_style["clip-path"].strip()
        if outer_raw.lower() != "none":
            outer = self._resolve_clip_path(outer_raw, "clipPath", clip_ctx)
            area = _polygonal(shapely.intersection(area, outer))
        return area

    def _clip_walk(
        self,
        element: ElementTree.Element,
        parent: _Context,
        parts: list[shapely.Geometry],
    ) -> None:
        if not isinstance(element.tag, str) or not element.tag.startswith(_SVG):
            return
        tag = element.tag[len(_SVG) :]
        self.visited += 1
        if self.visited > MAX_ELEMENTS:
            raise ArtworkError(f"The artwork has more than {MAX_ELEMENTS:,} elements to draw.")
        if parent.depth >= MAX_DEPTH:
            raise ArtworkError(f"The artwork nests elements more than {MAX_DEPTH} deep.")
        if tag in _NOT_RENDERED:
            return
        style = _computed_style(element, tag, self.rules, parent.style)
        if style["display"] == "none":
            return
        if tag in _REFUSED:
            raise ArtworkError(
                f"The file contains a <{tag}> element; text and images must be turned into "
                "outlines first."
            )
        self._refuse_effects(tag, style)

        ctx = _Context(
            ctm=_compose(parent.ctm, _transform(element.get("transform"))),
            style=style,
            viewport=parent.viewport,
            clip=None,
            opacity=1.0,
            depth=parent.depth + 1,
            chain=(*parent.chain, id(element)),
            clip_path=parent.clip_path,
        )
        if tag == "use":
            href = element.get("href", element.get(_XLINK_HREF))
            if href is None:
                return
            if not href.startswith("#"):
                raise ArtworkError("A <use> refers to another file, which is not accepted.")
            target = self.ids.get(href[1:])
            if target is None:
                raise ArtworkError("A <use> refers to an element that is not in the file.")
            if id(target) in ctx.chain:
                raise ArtworkError("A <use> refers to itself or to an element that contains it.")
            if not (isinstance(target.tag, str) and target.tag.startswith(_SVG)):
                return
            target_tag = target.tag[len(_SVG) :]
            if target_tag in ("svg", "symbol"):
                raise ArtworkError("A <use> inside a <clipPath> may refer only to shapes.")
            self._apply_clip_path("use", ctx)
            x = _length(element.get("x"), "x", ctx.viewport)
            y = _length(element.get("y"), "y", ctx.viewport)
            ctx.ctm = _compose(ctx.ctm, (1.0, 0.0, 0.0, 1.0, x, y))
            self._clip_walk(target, ctx, parts)
        elif tag in _CONTAINERS:
            self._apply_clip_path(tag, ctx)
            for child in element:
                self._clip_walk(child, ctx, parts)
        elif tag in _SHAPES:
            if style["visibility"] != "visible" or tag == "line":
                return
            local = _local_subpaths(
                self.svgelements,
                element,
                tag,
                ctx.viewport,
                ctm=ctx.ctm,
                tolerance=self.tolerance,
            )
            if not local:
                return
            self._apply_clip_path(tag, ctx, local_bounds=_subpaths_bounds(local))
            geom = _Item.from_fill(local, ctx.ctm, style["clip-rule"]).geometry(self.tolerance)
            if ctx.clip_path is not None:
                geom = _polygonal(shapely.intersection(geom, ctx.clip_path))
            if not geom.is_empty:
                parts.append(geom)
        else:
            raise ArtworkError(
                f"A <clipPath> contains a <{tag}> element, which cannot be used to clip."
            )

    def _viewport(
        self,
        element: ElementTree.Element,
        tag: str,
        context: _Context,
        size_from: Mapping[str, str] | ElementTree.Element,
        x_y_from: ElementTree.Element | None = None,
    ) -> None:
        """A nested <svg>, or a <symbol> drawn by <use>: map its viewBox, clip, draw."""
        place = element if x_y_from is None else x_y_from
        view_w, view_h = context.viewport
        x = _length(place.get("x"), "x", context.viewport) if x_y_from is None else 0.0
        y = _length(place.get("y"), "y", context.viewport) if x_y_from is None else 0.0
        width = _length(size_from.get("width", "100%"), "x", (view_w, view_h))
        height = _length(size_from.get("height", "100%"), "y", (view_w, view_h))
        if width < 0 or height < 0:
            raise ArtworkError(f"A <{tag}> has a negative width or height.")
        if width == 0 or height == 0:
            return  # SVG draws nothing in an empty viewport.

        view_box = _view_box(element.get("viewBox"))
        if view_box is None:
            inner: Affine = (1.0, 0.0, 0.0, 1.0, x, y)
            inner_viewport = (width, height)
        else:
            inner = _view_box_transform(view_box, (x, y, width, height), element)
            inner_viewport = (view_box[2], view_box[3])

        overflow = context.style.get("overflow", "")
        if overflow in ("visible", "auto"):
            clip = context.clip
        else:
            corners = [(x, y), (x + width, y), (x + width, y + height), (x, y + height)]
            box = shapely.Polygon([_apply(context.ctm, p) for p in corners])
            clip = box if context.clip is None else shapely.intersection(context.clip, box)

        context.ctm = _compose(context.ctm, inner)
        context.viewport = inner_viewport
        context.clip = clip
        self._apply_clip_path(tag, context)
        self._children(element, context)

    def _use(self, element: ElementTree.Element, context: _Context) -> None:
        href = element.get("href", element.get(_XLINK_HREF))
        if href is None:
            return
        if not href.startswith("#"):
            raise ArtworkError("A <use> refers to another file, which is not accepted.")
        target = self.ids.get(href[1:])
        if target is None:
            raise ArtworkError("A <use> refers to an element that is not in the file.")
        if id(target) in context.chain:
            raise ArtworkError("A <use> refers to itself or to an element that contains it.")
        if not (isinstance(target.tag, str) and target.tag.startswith(_SVG)):
            return
        x = _length(element.get("x"), "x", context.viewport)
        y = _length(element.get("y"), "y", context.viewport)
        context.ctm = _compose(context.ctm, _transform(element.get("transform")))
        self._apply_clip_path("use", context)
        context.ctm = _compose(context.ctm, (1.0, 0.0, 0.0, 1.0, x, y))

        target_tag = target.tag[len(_SVG) :]
        if target_tag in ("symbol", "svg"):
            style = _computed_style(target, target_tag, self.rules, context.style)
            if style["display"] == "none":
                self.ignored["display none"] += _count_shapes(target)
                return
            self._refuse_effects(target_tag, style)
            sized = {
                name: value
                for name in ("width", "height")
                if (value := element.get(name, target.get(name))) is not None
            }
            inner = _Context(
                ctm=context.ctm,
                style=style,
                viewport=context.viewport,
                clip=context.clip,
                opacity=context.opacity * _opacity(style["opacity"]),
                depth=context.depth + 1,
                chain=(*context.chain, id(target)),
                clip_path=context.clip_path,
            )
            if target_tag == "svg":
                self._viewport(target, "svg", inner, size_from=sized)
            else:
                self._viewport(target, "symbol", inner, size_from=sized, x_y_from=target)
            return
        self._walk(target, context)

    # ----------------------------------------------------------------- shapes

    def _shape(self, element: ElementTree.Element, tag: str, context: _Context) -> None:
        style = context.style
        if style["visibility"] != "visible":
            self.ignored["visibility hidden"] += 1
            return
        if tag in ("path", "line", "polyline", "polygon") and any(
            style[name] != "none" for name in ("marker-start", "marker-mid", "marker-end")
        ):
            raise ArtworkError(f"A <{tag}> has markers, which the converter cannot draw.")

        local = _local_subpaths(
            self.svgelements,
            element,
            tag,
            context.viewport,
            ctm=context.ctm,
            tolerance=self.tolerance,
        )
        if not local:
            return
        self._apply_clip_path(tag, context, local_bounds=_subpaths_bounds(local))

        engraved = False
        for kind in _paint_order(style["paint-order"]):
            if kind == "fill" and tag == "line":
                continue  # a line has no inside to fill
            paint = self._paint(style, kind, tag)
            if paint is None:
                continue
            colour, alpha = paint
            alpha *= context.opacity
            if alpha == 0.0:
                self.ignored[f"transparent {kind}"] += 1
                continue
            if colour not in self.engrave and not self.items:
                # Nothing engraved yet that this paint could hide.
                self.ignored[f"{kind} {colour}"] += 1
                continue
            if kind == "fill":
                item = _Item.from_fill(local, context.ctm, style["fill-rule"])
            else:
                item = _stroke_item(local, style, context, self.tolerance)
                if item is None:
                    continue
            if colour in self.engrave:
                if alpha < 1.0:
                    raise ArtworkError(
                        f"A <{tag}> is drawn partly transparent in an engrave colour; the "
                        "laser marks one tone only."
                    )
                if context.clip_path is not None:
                    item.clip(context.clip_path, self.tolerance)
                if context.clip is not None and item.clip(context.clip, self.tolerance):
                    self.ignored["clipped by a nested <svg> viewport"] += 1
                self.items.append(item)
                engraved = True
            else:
                self.ignored[f"{kind} {colour}"] += 1
                if context.clip_path is not None:
                    item.clip(context.clip_path, self.tolerance)
                if context.clip is not None:
                    item.clip(context.clip, self.tolerance)
                if self._cover(item, alpha, tag):
                    self.ignored[f"covers engraving: {kind} {colour}"] += 1
        if engraved:
            self.engraved_shapes += 1

    def _paint(self, style: dict[str, str], kind: str, tag: str) -> tuple[str, float] | None:
        """The colour and total opacity of a fill or stroke, or None for no paint."""
        value = style[kind]
        if value == "none":
            return None
        if value.startswith("url("):
            raise ArtworkError(
                f"A <{tag}> is painted with a gradient or pattern ({kind}), which cannot be "
                "engraved in one tone."
            )
        if value == "currentcolor":
            value = style["color"]
        colour, alpha = self.colours.parse(value)
        alpha *= _opacity(style[f"{kind}-opacity"])
        return colour, alpha

    def _cover(self, cover: _Item, alpha: float, tag: str) -> bool:
        """Cut paint in another colour out of the engraving drawn before it.

        Returns True if it hid any engraving.
        """
        if not self.items:
            return False
        box = cover.box
        candidates = [item for item in self.items if _boxes_overlap(item.box, box)]
        if not candidates:
            return False
        area = cover.geometry(self.tolerance)
        hid = False
        for item in candidates:
            item_area = item.geometry(self.tolerance)
            if shapely.intersection(item_area, area).area <= _SLIVER_MM2:
                continue
            if alpha < 1.0:
                raise ArtworkError(
                    f"A partly transparent <{tag}> is drawn over engraved artwork, so the "
                    "result is neither marked nor bare."
                )
            item.replace(shapely.difference(item_area, area))
            hid = True
        return hid


_SLIVER_MM2 = 1e-6

_CLIP_NOISE_MM2 = 1e-9
"""Artwork that ends exactly on a nested viewport's edge can stick out by rounding alone
(1e-14 mm2 in the factory files). Less than this outside is not clipped, so the shape
keeps its curves. Real overflow in those files is about 1e-3 mm2."""


def _count_shapes(element: ElementTree.Element) -> int:
    return sum(
        1
        for node in element.iter()
        if isinstance(node.tag, str)
        and node.tag.startswith(_SVG)
        and node.tag[len(_SVG) :] in _SHAPES
    )


def _boxes_overlap(a: Bounds, b: Bounds) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _paint_order(value: str) -> list[str]:
    if value == "normal":
        return ["fill", "stroke"]
    words = [word for word in value.split() if word in ("fill", "stroke")]
    for word in ("fill", "stroke"):
        if word not in words:
            words.append(word)
    return words


# ------------------------------------------------------------------------- items


@dataclass(frozen=True)
class _Subpath:
    """One subpath in absolute coordinates.

    ``segments`` are ("L", (end,)), ("Q", (control, end)) or ("C", (c1, c2, end)).
    """

    start: Point
    segments: tuple[tuple[str, tuple[Point, ...]], ...]
    closed: bool

    def transformed(self, m: Affine) -> _Subpath:
        return _Subpath(
            start=_apply(m, self.start),
            segments=tuple((kind, tuple(_apply(m, p) for p in pts)) for kind, pts in self.segments),
            closed=self.closed,
        )

    def points(self) -> Iterator[Point]:
        yield self.start
        for _, pts in self.segments:
            yield from pts

    def flattened(self, tolerance: float) -> tuple[list[Point], list[bool]]:
        """The polyline within ``tolerance``, and for each point whether it lies inside a
        curve (True) or at a corner or end the file wrote (False)."""
        points = [self.start]
        inside_curve = [False]
        current = self.start
        for kind, pts in self.segments:
            try:
                if kind == "L":
                    new = [pts[0]]
                elif kind == "Q":
                    new = flatten_quadratic(current, pts[0], pts[1], tolerance)
                else:
                    new = flatten_cubic(current, pts[0], pts[1], pts[2], tolerance)
            except ValueError as too_large:
                raise ArtworkError("The artwork has a curve too large to convert.") from too_large
            points.extend(new)
            inside_curve.extend([True] * (len(new) - 1) + [False])
            current = pts[-1]
        return points, inside_curve


class _Item:
    """One engraved paint: a fill kept as curves, or an area kept as a shapely geometry."""

    def __init__(
        self,
        curves: tuple[_Subpath, ...] | None,
        fill_rule: str,
        area: shapely.Geometry | None,
    ) -> None:
        self.curves = curves
        self.fill_rule = fill_rule
        self._area = area
        if curves is not None:
            xs = [p[0] for sub in curves for p in sub.points()]
            ys = [p[1] for sub in curves for p in sub.points()]
            self.box: Bounds = (min(xs), min(ys), max(xs), max(ys))
        else:
            self.box = _geometry_box(area)

    @classmethod
    def from_fill(cls, local: Sequence[_Subpath], ctm: Affine, fill_rule: str) -> _Item:
        rule = fill_rule if fill_rule in ("nonzero", "evenodd") else "nonzero"
        return cls(tuple(sub.transformed(ctm) for sub in local), rule, None)

    @classmethod
    def from_area(cls, area: shapely.Geometry) -> _Item:
        return cls(None, "evenodd", area)

    def rings(self, tolerance: float) -> tuple[tuple[Point, ...], ...]:
        if self.curves is None:
            return _geometry_rings(self._area)
        rings = []
        for sub in self.curves:
            ring = _clean_ring(sub.flattened(tolerance)[0])
            if len(ring) >= 3:
                rings.append(ring)
        return tuple(rings)

    def filled_path(self, tolerance: float) -> FilledPath:
        rule = "evenodd" if self.curves is None else self.fill_rule
        return FilledPath(rings=self.rings(tolerance), fill_rule=rule)  # type: ignore[arg-type]

    def geometry(self, tolerance: float) -> shapely.Geometry:
        """The filled area as a valid shapely geometry."""
        if self._area is None:
            path = self.filled_path(tolerance)
            artwork = Artwork(face_width_mm=1.0, face_height_mm=1.0, paths=(path,), sha256="")
            self._area = Region.from_artwork(artwork).to_shapely()
        return self._area

    def replace(self, area: shapely.Geometry) -> None:
        """From now on the item is this area, written as straight-line outlines."""
        self.curves = None
        self.fill_rule = "evenodd"
        self._area = _polygonal(area)
        self.box = _geometry_box(self._area)

    def clip(self, clip: shapely.Geometry, tolerance: float) -> bool:
        """Cut the item to the clip area. Returns True if anything was cut off."""
        if clip.is_empty:
            had_area = not self.is_empty()
            self.replace(shapely.Polygon())
            return had_area
        if self.curves is not None and all(
            # Each Bezier curve lies inside the convex hull of its control points.
            clip.covers(shapely.MultiPoint(pts).convex_hull)
            for sub in self.curves
            if (pts := list(sub.points()))
        ):
            return False
        area = self.geometry(tolerance)
        if clip.covers(area) or shapely.difference(area, clip).area <= _CLIP_NOISE_MM2:
            return False
        self.replace(shapely.intersection(area, clip))
        return True

    def is_empty(self) -> bool:
        if self.curves is not None:
            return not any(sub.segments for sub in self.curves)
        return self._area is None or self._area.is_empty or self._area.area <= _SLIVER_MM2


def _subpaths_bounds(local: Sequence[_Subpath]) -> Bounds | None:
    xs: list[float] = []
    ys: list[float] = []
    for sub in local:
        for x, y in sub.points():
            xs.append(x)
            ys.append(y)
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _geometry_box(area: shapely.Geometry | None) -> Bounds:
    if area is None or area.is_empty:
        return (math.inf, math.inf, -math.inf, -math.inf)
    min_x, min_y, max_x, max_y = area.bounds
    return (float(min_x), float(min_y), float(max_x), float(max_y))


def _polygonal(area: shapely.Geometry) -> shapely.Geometry:
    """Only the polygons of a geometry: an intersection can also leave lines and points."""
    polygons = []
    stack = [area]
    while stack:
        geometry = stack.pop()
        if geometry.geom_type == "Polygon":
            if not geometry.is_empty:
                polygons.append(geometry)
        elif geometry.geom_type in ("MultiPolygon", "GeometryCollection"):
            stack.extend(geometry.geoms)
    if not polygons:
        return shapely.Polygon()
    return shapely.make_valid(shapely.unary_union(polygons))


def _geometry_rings(area: shapely.Geometry | None) -> tuple[tuple[Point, ...], ...]:
    if area is None:
        return ()
    rings = []
    stack = [area]
    polygons = []
    while stack:
        geometry = stack.pop()
        if geometry.geom_type == "Polygon":
            polygons.append(geometry)
        elif geometry.geom_type in ("MultiPolygon", "GeometryCollection"):
            stack.extend(geometry.geoms)
    polygons.sort(key=lambda polygon: polygon.bounds)
    for polygon in polygons:
        if polygon.is_empty:
            continue
        for ring in (polygon.exterior, *polygon.interiors):
            points = _clean_ring([(float(x), float(y)) for x, y in ring.coords])
            if len(points) >= 3:
                rings.append(points)
    return tuple(rings)


def _clean_ring(points: Sequence[Point]) -> tuple[Point, ...]:
    ring = [points[0]]
    for point in points[1:]:
        if point != ring[-1]:
            ring.append(point)
    while len(ring) > 1 and ring[-1] == ring[0]:
        ring.pop()
    return tuple(ring)


# ----------------------------------------------------------------- shape geometry


def _local_subpaths(
    se: Any,
    element: ElementTree.Element,
    tag: str,
    viewport: tuple[float, float],
    *,
    ctm: Affine,
    tolerance: float,
) -> list[_Subpath]:
    """The shape's outline in its own user space, from svgelements' segments.

    The shape is built without a transform, so ``segments(transformed=True)`` gives its
    local coordinates and nothing is left behind on the element.
    """

    def length(name: str, axis: str, default: str = "0") -> float:
        return _length(element.get(name, default), axis, viewport)

    if tag == "path":
        d = element.get("d", "")
        _check_path_data(d)
        if d.strip() == "":
            return []
        shape = se.Path(d)
    elif tag == "rect":
        width, height = length("width", "x"), length("height", "y")
        if width < 0 or height < 0:
            raise ArtworkError("A <rect> has a negative width or height.")
        if width == 0 or height == 0:
            return []
        rx_text, ry_text = element.get("rx", "auto"), element.get("ry", "auto")
        rx = None if rx_text.strip() == "auto" else _length(rx_text, "x", viewport)
        ry = None if ry_text.strip() == "auto" else _length(ry_text, "y", viewport)
        rx = ry if rx is None else rx
        ry = rx if ry is None else ry
        rx, ry = rx or 0.0, ry or 0.0
        if rx < 0 or ry < 0:
            raise ArtworkError("A <rect> has a negative corner radius.")
        rx, ry = min(rx, width / 2), min(ry, height / 2)
        if rx == 0 or ry == 0:
            rx = ry = 0.0
        shape = se.Rect(
            x=length("x", "x"), y=length("y", "y"), width=width, height=height, rx=rx, ry=ry
        )
    elif tag == "circle":
        r = length("r", "other")
        if r < 0:
            raise ArtworkError("A <circle> has a negative radius.")
        if r == 0:
            return []
        shape = se.Circle(cx=length("cx", "x"), cy=length("cy", "y"), r=r)
    elif tag == "ellipse":
        rx_text, ry_text = element.get("rx", "auto"), element.get("ry", "auto")
        rx = None if rx_text.strip() == "auto" else _length(rx_text, "x", viewport)
        ry = None if ry_text.strip() == "auto" else _length(ry_text, "y", viewport)
        rx = ry if rx is None else rx
        ry = rx if ry is None else ry
        if rx is None or ry is None or rx < 0 or ry < 0:
            raise ArtworkError("An <ellipse> has a missing or negative radius.")
        if rx == 0 or ry == 0:
            return []
        shape = se.Ellipse(cx=length("cx", "x"), cy=length("cy", "y"), rx=rx, ry=ry)
    elif tag == "line":
        start = (length("x1", "x"), length("y1", "y"))
        end = (length("x2", "x"), length("y2", "y"))
        return [_Subpath(start=start, segments=(("L", (end,)),), closed=False)]
    else:  # polyline, polygon
        numbers = _numbers(element.get("points", ""), f"<{tag}> points")
        if len(numbers) % 2 == 1:
            raise ArtworkError(f"A <{tag}> has an odd count of numbers in its points.")
        if len(numbers) < 2:
            return []
        pts = [(numbers[i], numbers[i + 1]) for i in range(0, len(numbers), 2)]
        segments = tuple(("L", (p,)) for p in pts[1:])
        return [_Subpath(start=pts[0], segments=segments, closed=tag == "polygon")]

    scale = _largest_scale(ctm)
    return _from_segments(se, shape.segments(transformed=True), tolerance / max(scale, 1e-300))


def _from_segments(se: Any, segments: Sequence[Any], tolerance: float) -> list[_Subpath]:
    """svgelements segments into subpaths, arcs turned into cubic curves."""
    subpaths: list[_Subpath] = []
    start: Point | None = None
    current: Point | None = None
    pieces: list[tuple[str, tuple[Point, ...]]] = []
    closed = False

    def finish() -> None:
        if start is not None:
            subpaths.append(_Subpath(start=start, segments=tuple(pieces), closed=closed))

    for segment in segments:
        if isinstance(segment, se.Move):
            finish()
            start = current = _pt(segment.end)
            pieces, closed = [], False
            continue
        if isinstance(segment, se.Close):
            closed = True
            finish()
            current = start
            start, pieces, closed = None, [], False
            continue
        if start is None:
            # A drawing command straight after Z starts a new subpath where the last began.
            start = current = current if current is not None else (0.0, 0.0)
        if isinstance(segment, se.Line):
            pieces.append(("L", (_pt(segment.end),)))
        elif isinstance(segment, se.QuadraticBezier):
            pieces.append(("Q", (_pt(segment.control), _pt(segment.end))))
        elif isinstance(segment, se.CubicBezier):
            pieces.append(("C", (_pt(segment.control1), _pt(segment.control2), _pt(segment.end))))
        elif isinstance(segment, se.Arc):
            pieces.extend(_arc_pieces(segment, tolerance))
        else:
            raise ArtworkError("The artwork has a path segment the converter does not know.")
        current = pieces[-1][1][-1]
    finish()
    return subpaths


def _arc_pieces(arc: Any, tolerance: float) -> list[tuple[str, tuple[Point, ...]]]:
    """An elliptical arc as cubic curves within a small part of the tolerance.

    A cubic curve over a quarter of a circle of radius r strays by at most 2.7e-4 r, and
    the error falls with the sixth power of the angle covered.
    """
    end = _pt(arc.end)
    radius = max(abs(arc.rx), abs(arc.ry))
    sweep = abs(arc.sweep)
    if radius == 0.0 or sweep == 0.0 or not math.isfinite(radius):
        return [("L", (end,))]
    quarters = sweep / (math.pi / 2)
    per_quarter = max(1.0, (radius * 2.7e-4 / (tolerance / 10.0)) ** (1.0 / 6.0))
    count = max(1, math.ceil(quarters * per_quarter - 1e-9))
    pieces = []
    for curve in arc.as_cubic_curves(count):
        pieces.append(("C", (_pt(curve.control1), _pt(curve.control2), _pt(curve.end))))
    if not pieces:
        return [("L", (end,))]
    kind, pts = pieces[-1]
    pieces[-1] = (kind, (*pts[:-1], end))
    return pieces


def _pt(point: Any) -> Point:
    x, y = float(point.x), float(point.y)
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ArtworkError("The artwork has a coordinate that is not a finite number.")
    return (x, y)


# ------------------------------------------------------------------------ strokes


def _stroke_item(
    local: Sequence[_Subpath], style: dict[str, str], context: _Context, tolerance: float
) -> _Item | None:
    """The filled outline of a stroke, built in local units and then transformed."""
    viewport = context.viewport
    width = _length(style["stroke-width"], "other", viewport)
    if width < 0:
        raise ArtworkError("A stroke has a negative width.")
    if width == 0:
        return None
    if style["vector-effect"] == "non-scaling-stroke":
        raise ArtworkError("A stroke uses non-scaling-stroke, which is not accepted.")
    cap = style["stroke-linecap"]
    join = style["stroke-linejoin"]
    if cap not in ("butt", "round", "square"):
        raise ArtworkError(f"A stroke has the line cap {cap!r}, which is not known.")
    if join not in ("miter", "round", "bevel"):
        raise ArtworkError(f"A stroke has the line join {join!r}, which is not accepted.")
    miter_limit = _number(style["stroke-miterlimit"], "stroke-miterlimit")
    if miter_limit < 1.0:
        raise ArtworkError("A stroke has a miter limit below 1.")
    dashes = _dash_array(style["stroke-dasharray"], viewport)
    dash_offset = _length(style["stroke-dashoffset"], "other", viewport)

    scale = _largest_scale(context.ctm)
    if scale == 0.0:
        return None
    local_tolerance = tolerance / scale / 2.0
    half = width / 2.0
    pen = _Pen(half, cap, join, miter_limit, _disc_segments(half, local_tolerance))
    outline = _stroke_outline(local, pen, dashes, dash_offset, local_tolerance)
    if outline.is_empty:
        return None
    a, b, c, d, e, f = context.ctm
    area = affinity.affine_transform(outline, [a, c, b, d, e, f])
    area = _polygonal(shapely.make_valid(area))
    if area.is_empty:
        return None
    return _Item.from_area(area)


@dataclass(frozen=True)
class _Pen:
    """How a stroke is drawn, in the shape's own units."""

    half: float
    """Half the stroke width."""
    cap: str
    join: str
    miter_limit: float
    disc_segments: int
    """Segments per quarter circle for round caps and joins."""


def _stroke_outline(
    subpaths: Sequence[_Subpath],
    pen: _Pen,
    dashes: list[float] | None,
    dash_offset: float,
    tolerance: float,
) -> shapely.Geometry:
    """The union of every piece of the stroke: a rectangle per straight segment, a join
    at every corner, and a cap at every open end."""
    parts: list[shapely.Geometry] = []
    for sub in subpaths:
        drawn = bool(sub.segments) or sub.closed
        if not drawn:
            continue
        points, inside_curve = sub.flattened(tolerance)
        points, inside_curve = _without_repeats(points, inside_curve, sub.closed)
        if dashes is None:
            runs = [(points, inside_curve, sub.closed and len(points) > 1)]
        else:
            runs = _dash(points, inside_curve, sub.closed, dashes, dash_offset)
        for run_points, run_inside, run_closed in runs:
            parts.extend(_stroke_run(run_points, run_inside, run_closed, pen))
    if not parts:
        return shapely.Polygon()
    return shapely.unary_union(parts)


def _disc_segments(radius: float, tolerance: float) -> int:
    """Segments per quarter circle so an inscribed polygon strays less than ``tolerance``."""
    if tolerance >= radius:
        return 4
    per_quarter = math.pi / (4.0 * math.acos(1.0 - tolerance / radius))
    return max(4, min(256, math.ceil(per_quarter)))


def _without_repeats(
    points: list[Point], inside_curve: list[bool], closed: bool
) -> tuple[list[Point], list[bool]]:
    kept = [points[0]]
    flags = [inside_curve[0]]
    for point, flag in zip(points[1:], inside_curve[1:], strict=True):
        if point == kept[-1]:
            flags[-1] = flags[-1] and flag
            continue
        kept.append(point)
        flags.append(flag)
    if closed and len(kept) > 1 and kept[-1] == kept[0]:
        flags[0] = flags[0] and flags[-1]
        kept.pop()
        flags.pop()
    return kept, flags


def _dash(
    points: list[Point],
    inside_curve: list[bool],
    closed: bool,
    dashes: list[float],
    offset: float,
) -> list[tuple[list[Point], list[bool], bool]]:
    """Cut a polyline into its dashes. Each dash is an open run."""
    if closed and len(points) > 1:
        points = [*points, points[0]]
        inside_curve = [*inside_curve, inside_curve[0]]
    lengths = [math.dist(points[i], points[i + 1]) for i in range(len(points) - 1)]
    total = sum(lengths)
    pattern = dashes if len(dashes) % 2 == 0 else dashes * 2
    period = sum(pattern)
    if total == 0.0:
        return [([points[0]], [False], False)]
    if period / total < 1e-6 or total / period * len(pattern) > 1_000_000:
        raise ArtworkError("A dashed stroke has dashes too small to draw.")
    position = -(offset % period)
    runs = []
    index = 0
    while position <= total:
        length = pattern[index % len(pattern)]
        if index % 2 == 0:
            start, end = max(position, 0.0), min(position + length, total)
            if end >= start and position + length >= 0.0:
                runs.append(_sub_polyline(points, inside_curve, lengths, start, end))
        position += length
        index += 1
    return runs


def _sub_polyline(
    points: list[Point], inside_curve: list[bool], lengths: list[float], start: float, end: float
) -> tuple[list[Point], list[bool], bool]:
    """The part of a polyline between two distances along it."""

    def at(distance: float) -> tuple[int, Point]:
        walked = 0.0
        for i, length in enumerate(lengths):
            if distance <= walked + length or i == len(lengths) - 1:
                share = 0.0 if length == 0 else min(max((distance - walked) / length, 0.0), 1.0)
                (x0, y0), (x1, y1) = points[i], points[i + 1]
                return i, (x0 + share * (x1 - x0), y0 + share * (y1 - y0))
            walked += length
        return len(lengths) - 1, points[-1]

    first_index, first = at(start)
    last_index, last = at(end)
    run = [first]
    flags = [False]
    for i in range(first_index + 1, last_index + 1):
        if points[i] != run[-1]:
            run.append(points[i])
            flags.append(inside_curve[i])
    if last != run[-1]:
        run.append(last)
        flags.append(False)
    flags[-1] = False
    if len(run) == 1 and first_index + 1 < len(points):
        # A dash of no length still has a direction, for a square cap.
        run.append(run[0])
        flags.append(False)
    return run, flags, False


def _stroke_run(
    points: list[Point], inside_curve: list[bool], closed: bool, pen: _Pen
) -> list[shapely.Geometry]:
    half, cap = pen.half, pen.cap
    parts: list[shapely.Geometry] = []
    distinct = [points[0]]
    for point in points[1:]:
        if point != distinct[-1]:
            distinct.append(point)
    if len(distinct) == 1:
        # A subpath of no length: a dot with round caps, a square with square caps.
        x, y = distinct[0]
        if cap == "round":
            parts.append(shapely.Point(x, y).buffer(half, quad_segs=pen.disc_segments))
        elif cap == "square":
            direction = (1.0, 0.0)
            if len(points) > 1:
                direction = _unit(points[0], points[-1]) or direction
            parts.append(_square_cap_dot((x, y), direction, half))
        return parts

    count = len(points)
    for i in range(count - 1 + (1 if closed else 0)):
        a, b = points[i], points[(i + 1) % count]
        piece = _segment_box(a, b, half)
        if piece is not None:
            parts.append(piece)

    corners = range(count) if closed else range(1, count - 1)
    for i in corners:
        a, v, b = points[i - 1], points[i], points[(i + 1) % count]
        piece = _join((a, v, b), pen, inside_curve=inside_curve[i])
        if piece is not None:
            parts.append(piece)

    if not closed:
        for end, toward in ((points[0], points[1]), (points[-1], points[-2])):
            piece = _cap(end, toward, pen)
            if piece is not None:
                parts.append(piece)
    return parts


def _unit(a: Point, b: Point) -> Point | None:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length == 0.0:
        return None
    return (dx / length, dy / length)


def _segment_box(a: Point, b: Point, half: float) -> shapely.Geometry | None:
    d = _unit(a, b)
    if d is None:
        return None
    nx, ny = -d[1] * half, d[0] * half
    return shapely.Polygon(
        [
            (a[0] + nx, a[1] + ny),
            (b[0] + nx, b[1] + ny),
            (b[0] - nx, b[1] - ny),
            (a[0] - nx, a[1] - ny),
        ]
    )


_SMOOTH_COS = math.cos(0.5)
"""Inside a flattened curve, chords that turn by less than this angle are joined with a
miter, which then lies within h * angle**2 / 8 of the true offset curve."""


def _join(
    corner: tuple[Point, Point, Point], pen: _Pen, *, inside_curve: bool
) -> shapely.Geometry | None:
    """The join at v between the segments a-v and v-b, on the outside of the turn."""
    a, v, b = corner
    half, join, miter_limit = pen.half, pen.join, pen.miter_limit
    d1, d2 = _unit(a, v), _unit(v, b)
    if d1 is None or d2 is None:
        return None
    cross = d1[0] * d2[1] - d1[1] * d2[0]
    dot = d1[0] * d2[0] + d1[1] * d2[1]
    if cross == 0.0 and dot > 0.0:
        return None  # straight on
    if inside_curve:
        join = "miter" if dot >= _SMOOTH_COS else "round"
        miter_limit = math.inf
    if join == "round":
        return shapely.Point(v).buffer(half, quad_segs=pen.disc_segments)
    side = -1.0 if cross > 0.0 else 1.0
    n1 = (-d1[1], d1[0])
    n2 = (-d2[1], d2[0])
    p1 = (v[0] + side * half * n1[0], v[1] + side * half * n1[1])
    p2 = (v[0] + side * half * n2[0], v[1] + side * half * n2[1])
    if join == "miter" and 1.0 + dot > 1e-12:
        ratio = math.sqrt(2.0 / (1.0 + dot))  # miter length / stroke width, as SVG defines it
        if ratio <= miter_limit:
            k = side * half / (1.0 + dot)
            tip = (v[0] + k * (n1[0] + n2[0]), v[1] + k * (n1[1] + n2[1]))
            return shapely.Polygon([v, p1, tip, p2])
    triangle = shapely.Polygon([v, p1, p2])
    return triangle if triangle.area > 0.0 else None


def _cap(end: Point, toward: Point, pen: _Pen) -> shapely.Geometry | None:
    half = pen.half
    if pen.cap == "butt":
        return None
    if pen.cap == "round":
        return shapely.Point(end).buffer(half, quad_segs=pen.disc_segments)
    d = _unit(toward, end)
    if d is None:
        return None
    nx, ny = -d[1] * half, d[0] * half
    fx, fy = d[0] * half, d[1] * half
    return shapely.Polygon(
        [
            (end[0] + nx, end[1] + ny),
            (end[0] + nx + fx, end[1] + ny + fy),
            (end[0] - nx + fx, end[1] - ny + fy),
            (end[0] - nx, end[1] - ny),
        ]
    )


def _square_cap_dot(centre: Point, direction: Point, half: float) -> shapely.Geometry:
    dx, dy = direction[0] * half, direction[1] * half
    nx, ny = -dy, dx
    x, y = centre
    return shapely.Polygon(
        [
            (x + dx + nx, y + dy + ny),
            (x - dx + nx, y - dy + ny),
            (x - dx - nx, y - dy - ny),
            (x + dx - nx, y + dy - ny),
        ]
    )


def _dash_array(value: str, viewport: tuple[float, float]) -> list[float] | None:
    if value == "none":
        return None
    parts = [part for part in re.split(r"[\s,]+", value.strip()) if part]
    dashes = [_length(part, "other", viewport) for part in parts]
    if any(dash < 0 for dash in dashes):
        raise ArtworkError("A stroke has a negative dash length.")
    if not dashes or sum(dashes) == 0.0:
        return None
    return dashes


# -------------------------------------------------------------------- transforms


def _compose(outer: Affine, inner: Affine) -> Affine:
    """The matrix that applies ``inner`` first and then ``outer``."""
    a1, b1, c1, d1, e1, f1 = outer
    a2, b2, c2, d2, e2, f2 = inner
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _apply(m: Affine, p: Point) -> Point:
    x, y = p
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def _largest_scale(m: Affine) -> float:
    """The largest factor by which the matrix stretches any length."""
    a, b, c, d = m[0], m[1], m[2], m[3]
    s = a * a + b * b + c * c + d * d
    det = a * d - b * c
    root = math.sqrt(max(s * s - 4 * det * det, 0.0))
    return math.sqrt((s + root) / 2.0)


_NUMBER_TEXT = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_NUMBER = re.compile(_NUMBER_TEXT)
_TRANSFORM_FUNCTION = re.compile(
    r"\s*(matrix|translate|scale|rotate|skewX|skewY)\s*\(([^()]*)\)\s*,?"
)
_TRANSFORM_ARGUMENTS = {
    "matrix": (6,),
    "translate": (1, 2),
    "scale": (1, 2),
    "rotate": (1, 3),
    "skewX": (1,),
    "skewY": (1,),
}


def _transform(text: str | None) -> Affine:
    """A transform attribute as one matrix. Anything SVG would not accept is refused."""
    if text is None or text.strip() == "":
        return _IDENTITY
    result = _IDENTITY
    position = 0
    while position < len(text):
        match = _TRANSFORM_FUNCTION.match(text, position)
        if match is None:
            if text[position:].strip() == "":
                break
            raise ArtworkError("An element has a transform that is not written as SVG allows.")
        name = match.group(1)
        args = _numbers(match.group(2), "transform")
        if len(args) not in _TRANSFORM_ARGUMENTS[name]:
            raise ArtworkError(
                f"An element's transform has {name} with the wrong number of values."
            )
        result = _compose(result, _transform_function(name, args))
        position = match.end()
    return result


def _transform_function(name: str, args: list[float]) -> Affine:
    if name == "matrix":
        a, b, c, d, e, f = args
        return (a, b, c, d, e, f)
    if name == "translate":
        return (1.0, 0.0, 0.0, 1.0, args[0], args[1] if len(args) > 1 else 0.0)
    if name == "scale":
        sx = args[0]
        sy = args[1] if len(args) > 1 else sx
        return (sx, 0.0, 0.0, sy, 0.0, 0.0)
    if name == "rotate":
        angle = math.radians(args[0])
        c, s = math.cos(angle), math.sin(angle)
        turn = (c, s, -s, c, 0.0, 0.0)
        if len(args) == 3:
            cx, cy = args[1], args[2]
            return _compose(
                (1.0, 0.0, 0.0, 1.0, cx, cy), _compose(turn, (1.0, 0.0, 0.0, 1.0, -cx, -cy))
            )
        return turn
    if name == "skewX":
        return (1.0, 0.0, math.tan(math.radians(args[0])), 1.0, 0.0, 0.0)
    return (1.0, math.tan(math.radians(args[0])), 0.0, 1.0, 0.0, 0.0)


def _numbers(text: str, what: str) -> list[float]:
    """Numbers separated by white space and at most one comma."""
    values = []
    position = 0
    text = text.strip()
    expect_number = False
    while position < len(text):
        match = _NUMBER.match(text, position)
        if match is None:
            raise ArtworkError(f"The artwork has {what} that is not written as SVG allows.")
        value = float(match.group())
        if not math.isfinite(value):
            raise ArtworkError(f"The artwork has {what} with a number too large to use.")
        values.append(value)
        position = match.end()
        separator = re.compile(r"\s*,?\s*").match(text, position)
        assert separator is not None  # the pattern matches the empty string
        expect_number = "," in separator.group()
        if separator.end() == position and position < len(text) and text[position] not in "+-.":
            raise ArtworkError(f"The artwork has {what} that is not written as SVG allows.")
        position = separator.end()
    if expect_number:
        raise ArtworkError(f"The artwork has {what} that ends in a comma.")
    return values


def _view_box(text: str | None) -> tuple[float, float, float, float] | None:
    if text is None:
        return None
    values = _numbers(text, "a viewBox")
    if len(values) != 4:
        raise ArtworkError("A viewBox does not have exactly four numbers.")
    if values[2] < 0 or values[3] < 0:
        raise ArtworkError("A viewBox has a negative width or height.")
    if values[2] == 0 or values[3] == 0:
        return None
    return values[0], values[1], values[2], values[3]


_ALIGNS = {
    "xminymin": (0.0, 0.0), "xmidymin": (0.5, 0.0), "xmaxymin": (1.0, 0.0),
    "xminymid": (0.0, 0.5), "xmidymid": (0.5, 0.5), "xmaxymid": (1.0, 0.5),
    "xminymax": (0.0, 1.0), "xmidymax": (0.5, 1.0), "xmaxymax": (1.0, 1.0),
}  # fmt: skip


def _view_box_transform(
    view_box: tuple[float, float, float, float],
    viewport: tuple[float, float, float, float],
    element: ElementTree.Element,
) -> Affine:
    """The viewBox to viewport mapping of SVG, with preserveAspectRatio."""
    vx, vy, vw, vh = view_box
    x, y, width, height = viewport
    words = element.get("preserveAspectRatio", "xMidYMid meet").split()
    if words and words[0] == "defer":
        words = words[1:]
    align = words[0].lower() if words else "xmidymid"
    meet_or_slice = words[1] if len(words) > 1 else "meet"
    if (
        len(words) > 2
        or meet_or_slice not in ("meet", "slice")
        or (align != "none" and align not in _ALIGNS)
    ):
        raise ArtworkError(
            "An element has a preserveAspectRatio that is not written as SVG allows."
        )
    sx, sy = width / vw, height / vh
    if align == "none":
        return (sx, 0.0, 0.0, sy, x - vx * sx, y - vy * sy)
    s = min(sx, sy) if meet_or_slice == "meet" else max(sx, sy)
    ax, ay = _ALIGNS[align]
    tx = x - vx * s + ax * (width - vw * s)
    ty = y - vy * s + ay * (height - vh * s)
    return (s, 0.0, 0.0, s, tx, ty)


# ------------------------------------------------------------------------ lengths

_LENGTH = re.compile(rf"\s*({_NUMBER_TEXT})\s*(px|mm|cm|in|pt|pc|%)?\s*")
_UNIT_PX = {
    None: 1.0,
    "px": 1.0,
    "mm": 96.0 / 25.4,
    "cm": 96.0 / 2.54,
    "in": 96.0,
    "pt": 96.0 / 72.0,
    "pc": 16.0,
}


def _length(text: str | None, axis: str, viewport: tuple[float, float]) -> float:
    """A length in user units. Percentages are of the nearest viewport, as SVG says."""
    if text is None:
        return 0.0
    match = _LENGTH.fullmatch(text)
    if match is None:
        raise ArtworkError(f"The artwork has the length {text[:40]!r}, which is not understood.")
    value = float(match.group(1))
    if not math.isfinite(value):
        raise ArtworkError("The artwork has a length too large to use.")
    unit = match.group(2)
    if unit == "%":
        width, height = viewport
        reference = {"x": width, "y": height}.get(axis, math.hypot(width, height) / math.sqrt(2.0))
        return value / 100.0 * reference
    return value * _UNIT_PX[unit]


def _absolute_mm(text: str | None, name: str) -> float:
    if text is None:
        raise ArtworkError(f"The outermost <svg> has no {name}, so its size is unknown.")
    match = _LENGTH.fullmatch(text)
    if match is None or match.group(2) == "%":
        raise ArtworkError(f"The outermost <svg> has a {name} that is not an absolute length.")
    value = float(match.group(1)) * _UNIT_PX[match.group(2)] * 25.4 / 96.0
    if not (math.isfinite(value) and value > 0.0):
        raise ArtworkError(f"The outermost <svg> has a {name} that is not a positive length.")
    return value


def _number(text: str, what: str) -> float:
    match = _NUMBER.fullmatch(text.strip())
    if match is None:
        raise ArtworkError(f"The artwork has a {what} that is not a number.")
    return float(match.group())


def _opacity(text: str) -> float:
    text = text.strip()
    match = re.fullmatch(rf"({_NUMBER_TEXT})(%?)", text)
    if match is None:
        raise ArtworkError(f"The artwork has the opacity {text[:40]!r}, which is not understood.")
    value = float(match.group(1)) / (100.0 if match.group(2) else 1.0)
    return min(max(value, 0.0), 1.0)


# ------------------------------------------------------------------- path data

_PATH_ARGUMENTS = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}
_PATH_NUMBER = re.compile(_NUMBER_TEXT)


def _check_path_data(d: str) -> None:
    """Refuse path data with any mistake in it.

    A browser draws a path up to its first mistake and silently drops the rest, and
    svgelements does the same. Artwork that differs from what its author drew must not
    reach the laser, so the whole text is checked first.
    """
    position = 0
    length = len(d)

    def skip_space(pos: int) -> int:
        while pos < length and d[pos] in " \t\r\n":
            pos += 1
        return pos

    def skip_separator(pos: int) -> tuple[int, bool]:
        pos = skip_space(pos)
        if pos < length and d[pos] == ",":
            return skip_space(pos + 1), True
        return pos, False

    def bad(problem: str) -> ArtworkError:
        return ArtworkError(f"A path's data {problem}, so it cannot be drawn as written.")

    position = skip_space(0)
    first = True
    while position < length:
        letter = d[position]
        command = letter.upper()
        if command not in _PATH_ARGUMENTS:
            raise bad(f"has {letter!r} where a command letter should be")
        if first and command != "M":
            raise bad("does not start with a move")
        first = False
        position = skip_space(position + 1)
        count = _PATH_ARGUMENTS[command]
        if count == 0:
            continue
        while True:
            for index in range(count):
                if command == "A" and index in (3, 4):
                    if position >= length or d[position] not in "01":
                        raise bad("has an arc flag that is not 0 or 1")
                    position += 1
                else:
                    match = _PATH_NUMBER.match(d, position)
                    if match is None:
                        raise bad(f"lacks a number after {letter!r}")
                    if not math.isfinite(float(match.group())):
                        raise bad("has a number too large to use")
                    position = match.end()
                if index < count - 1:
                    position, _ = skip_separator(position)
            position, comma = skip_separator(position)
            if position < length and (d[position] in "+-.0123456789"):
                continue
            if comma:
                raise bad("has a comma that is not between two numbers")
            break


# ------------------------------------------------------------------------- colour

_HEX = re.compile(r"#([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
_FUNCTION = re.compile(r"(rgba?|hsla?)\(\s*([^()]*)\)", re.IGNORECASE)
_NAME = re.compile(r"[a-zA-Z]+")


class _Colours:
    """Reads CSS colours into ("#rrggbb", alpha). Unknown colours are refused."""

    def __init__(self, svgelements: Any) -> None:
        self._lookup: Callable[[str], int] = svgelements.Color.parse_color_lookup
        self._black = svgelements.Color.rgb_to_int(0, 0, 0)

    def parse(self, text: str) -> tuple[str, float]:
        value = text.strip()
        match = _HEX.fullmatch(value)
        if match is not None:
            digits = match.group(1)
            if len(digits) in (3, 4):
                digits = "".join(ch * 2 for ch in digits)
            alpha = int(digits[6:8], 16) / 255.0 if len(digits) == 8 else 1.0
            return "#" + digits[:6].lower(), alpha
        match = _FUNCTION.fullmatch(value)
        if match is not None:
            return self._function(match.group(1).lower(), match.group(2), text)
        if _NAME.fullmatch(value):
            name = value.lower()
            if name == "transparent":
                return "#000000", 0.0
            packed = self._lookup(name)
            if packed == self._black and name != "black":
                raise self._unknown(text)
            red, green, blue = (packed >> 24) & 0xFF, (packed >> 16) & 0xFF, (packed >> 8) & 0xFF
            return f"#{red:02x}{green:02x}{blue:02x}", 1.0
        raise self._unknown(text)

    @staticmethod
    def _unknown(text: str) -> ArtworkError:
        return ArtworkError(
            f"The artwork uses the colour {text.strip()[:40]!r}, which is not known."
        )

    def _function(self, name: str, body: str, text: str) -> tuple[str, float]:
        alpha_text = None
        if "/" in body:
            body, alpha_text = body.split("/", 1)
        parts = [part for part in re.split(r"\s*,\s*|\s+", body.strip()) if part]
        if alpha_text is None and len(parts) == 4:
            alpha_text = parts.pop()
        if len(parts) != 3:
            raise self._unknown(text)
        alpha = 1.0 if alpha_text is None else self._channel(alpha_text, 1.0, text)
        if name.startswith("rgb"):
            red, green, blue = (round(self._channel(part, 255.0, text)) for part in parts)
        else:
            hue = self._number(parts[0].removesuffix("deg"), text) % 360.0
            saturation = self._channel(parts[1], 1.0, text, percent_only=True)
            lightness = self._channel(parts[2], 1.0, text, percent_only=True)
            red, green, blue = _hsl_to_rgb(hue, saturation, lightness)
        return f"#{red:02x}{green:02x}{blue:02x}", min(max(alpha, 0.0), 1.0)

    def _number(self, part: str, text: str) -> float:
        if _NUMBER.fullmatch(part) is None:
            raise self._unknown(text)
        return float(part)

    def _channel(self, part: str, full: float, text: str, *, percent_only: bool = False) -> float:
        part = part.strip()
        if part.endswith("%"):
            value = self._number(part[:-1], text) / 100.0 * full
        elif percent_only:
            raise self._unknown(text)
        else:
            value = self._number(part, text)
        return min(max(value, 0.0), full)


def _hsl_to_rgb(hue: float, saturation: float, lightness: float) -> tuple[int, int, int]:
    chroma = (1.0 - abs(2.0 * lightness - 1.0)) * saturation
    h = hue / 60.0
    x = chroma * (1.0 - abs(h % 2.0 - 1.0))
    sectors = [
        (chroma, x, 0.0),
        (x, chroma, 0.0),
        (0.0, chroma, x),
        (0.0, x, chroma),
        (x, 0.0, chroma),
        (chroma, 0.0, x),
    ]
    r, g, b = sectors[int(h) % 6]
    m = lightness - chroma / 2.0
    return round((r + m) * 255), round((g + m) * 255), round((b + m) * 255)


# ---------------------------------------------------------------------------- CSS

_PROPERTIES: dict[str, tuple[str, bool]] = {
    # name: (initial value, inherited)
    "fill": ("black", True),
    "fill-rule": ("nonzero", True),
    "clip-rule": ("nonzero", True),
    "fill-opacity": ("1", True),
    "stroke": ("none", True),
    "stroke-width": ("1", True),
    "stroke-linecap": ("butt", True),
    "stroke-linejoin": ("miter", True),
    "stroke-miterlimit": ("4", True),
    "stroke-dasharray": ("none", True),
    "stroke-dashoffset": ("0", True),
    "stroke-opacity": ("1", True),
    "color": ("black", True),
    "visibility": ("visible", True),
    "paint-order": ("normal", True),
    "marker-start": ("none", True),
    "marker-mid": ("none", True),
    "marker-end": ("none", True),
    "display": ("inline", False),
    "opacity": ("1", False),
    "clip-path": ("none", False),
    "mask": ("none", False),
    "filter": ("none", False),
    "overflow": ("", False),
    "vector-effect": ("none", False),
    "transform": ("none", False),
}

_INITIAL_STYLE = {name: initial for name, (initial, _) in _PROPERTIES.items()}

_KEYWORD_VALUED = frozenset(
    {
        "fill", "stroke", "color", "fill-rule", "clip-rule", "stroke-linecap", "stroke-linejoin",
        "visibility", "paint-order", "display", "overflow", "vector-effect",
    }
)  # fmt: skip
"""Properties whose values are compared as lower-case keywords (colour names included)."""

_NOT_ATTRIBUTES = frozenset({"transform"})
"""The transform attribute is read separately, as a matrix, not as a style."""


@dataclass(frozen=True)
class _Rule:
    tag: str | None
    classes: tuple[str, ...]
    ident: str | None
    specificity: tuple[int, int, int]
    order: int
    declarations: tuple[tuple[str, str, bool], ...]

    def matches(self, element: ElementTree.Element, tag: str) -> bool:
        if self.tag is not None and self.tag != tag:
            return False
        if self.ident is not None and element.get("id") != self.ident:
            return False
        if self.classes:
            have = set(element.get("class", "").split())
            if not set(self.classes) <= have:
                return False
        return True


_SELECTOR = re.compile(r"(\*|[A-Za-z_][\w-]*)?((?:[.#][A-Za-z_-][\w-]*)*)")
_SIMPLE_PART = re.compile(r"([.#])([A-Za-z_-][\w-]*)")
_CSS_COMMENT_OR_STRING = re.compile(
    r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|/\*[\s\S]*?(?:\*/|\Z)"""
)


def _strip_css_comments(text: str) -> str:
    """Replace CSS comments outside quoted strings with a single space."""
    if "/*" not in text:
        return text
    return _CSS_COMMENT_OR_STRING.sub(
        lambda m: " " if m.group().startswith("/*") else m.group(), text
    )


def _collect_css(root: ElementTree.Element) -> list[_Rule]:
    """Every rule of every <style> element, in document order."""
    rules: list[_Rule] = []
    for element in root.iter(_SVG + "style"):
        if element.get("type", "text/css").strip().lower() not in ("text/css", ""):
            continue
        if element.get("media") not in (None, "", "all", "screen"):
            raise ArtworkError("A <style> element is limited to some media, which is not accepted.")
        rules.extend(_parse_css(element.text or "", len(rules)))
    return rules


def _parse_css(text: str, first_order: int) -> list[_Rule]:
    text = _strip_css_comments(text)
    rules: list[_Rule] = []
    position = 0
    order = first_order
    while True:
        while position < len(text) and text[position] in " \t\r\n":
            position += 1
        if position >= len(text):
            break
        if text.startswith("<!--", position) or text.startswith("-->", position):
            position += 4 if text.startswith("<!--", position) else 3
            continue
        if text[position] == "@":
            keyword = re.match(r"@[\w-]*", text[position:])
            name = keyword.group() if keyword else "@"
            if name in ("@charset", "@namespace"):
                end = text.find(";", position)
                if end < 0:
                    raise ArtworkError("The file's CSS has an @-rule without an end.")
                position = end + 1
                continue
            if name == "@font-face":
                end = text.find("}", position)
                if end < 0:
                    raise ArtworkError("The file's CSS has an @font-face without an end.")
                position = end + 1
                continue
            raise ArtworkError(
                f"The file's CSS uses {name}, which the converter does not understand."
            )
        open_brace = text.find("{", position)
        close_brace = text.find("}", open_brace + 1)
        if open_brace < 0 or close_brace < 0:
            raise ArtworkError("The file's CSS is not written as CSS allows.")
        selectors = text[position:open_brace]
        block = text[open_brace + 1 : close_brace]
        if "{" in block:
            raise ArtworkError(
                "The file's CSS nests rules, which the converter does not understand."
            )
        declarations = _declarations(block)
        for selector in selectors.split(","):
            rules.append(_rule(selector.strip(), order, declarations))
            order += 1
        position = close_brace + 1
    return rules


def _rule(selector: str, order: int, declarations: tuple[tuple[str, str, bool], ...]) -> _Rule:
    match = _SELECTOR.fullmatch(selector)
    if selector == "" or match is None:
        raise ArtworkError(
            f"The file's CSS uses the selector {selector[:40]!r}, which the converter does not "
            "understand."
        )
    tag = match.group(1)
    classes = []
    ident = None
    ids = 0
    for kind, name in _SIMPLE_PART.findall(match.group(2)):
        if kind == ".":
            classes.append(name)
        else:
            # Two different ids can never both match: "\0" is no element's id.
            ident = "\0" if ident is not None and ident != name else name
            ids += 1
    types = 0 if tag in (None, "*") else 1
    return _Rule(
        tag=None if tag in (None, "*") else tag,
        classes=tuple(classes),
        ident=ident,
        specificity=(ids, len(classes), types),
        order=order,
        declarations=declarations,
    )


def _declarations(block: str) -> tuple[tuple[str, str, bool], ...]:
    """name, value, important. Unknown properties are kept and later ignored."""
    block = _strip_css_comments(block)
    result = []
    for part in block.split(";"):
        if part.strip() == "":
            continue
        name, colon, value = part.partition(":")
        if not colon:
            raise ArtworkError("The file's CSS has a declaration without a colon.")
        value = value.strip()
        important = False
        if re.search(r"!\s*important\s*$", value, flags=re.IGNORECASE):
            important = True
            value = re.sub(r"!\s*important\s*$", "", value, flags=re.IGNORECASE).strip()
        name = name.strip().lower()
        if name == "marker":
            result.extend(
                (side, value, important) for side in ("marker-start", "marker-mid", "marker-end")
            )
        else:
            result.append((name, value, important))
    return tuple(result)


def _computed_style(
    element: ElementTree.Element, tag: str, rules: Sequence[_Rule], parent: dict[str, str]
) -> dict[str, str]:
    """The cascade: presentation attributes, then CSS rules by specificity and order, then
    the style attribute, then !important rules, then !important in the style attribute."""
    specified: dict[str, str] = {}
    for name in _PROPERTIES:
        if name not in _NOT_ATTRIBUTES and element.get(name) is not None:
            specified[name] = element.get(name, "")

    matching = sorted(
        (rule for rule in rules if rule.matches(element, tag)),
        key=lambda rule: (rule.specificity, rule.order),
    )
    inline = _declarations(element.get("style", ""))
    for important in (False, True):
        for rule in matching:
            for name, value, flag in rule.declarations:
                if flag == important:
                    specified[name] = value
        for name, value, flag in inline:
            if flag == important:
                specified[name] = value

    computed: dict[str, str] = {}
    for name, (initial, inherited) in _PROPERTIES.items():
        value = specified.get(name)
        if value is not None:
            value = value.strip()
            if name in _KEYWORD_VALUED:
                value = value.lower()
        if value in (None, "", "unset", "revert"):
            value = "inherit" if inherited else "initial"
        if value == "inherit":
            value = parent.get(name, initial)
        elif value == "initial":
            value = initial
        computed[name] = value
    return computed


# ---------------------------------------------------------------------- writing


def _write_profile(items: Sequence[_Item], face_width_mm: float, face_height_mm: float) -> bytes:
    width, height = _size_text(face_width_mm), _size_text(face_height_mm)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="{SVG_NAMESPACE}" width="{width}mm" height="{height}mm" '
        f'viewBox="0 0 {width} {height}" data-engraving-profile="1">',
    ]
    for item in items:
        d = _item_path_data(item)
        if d == "":
            continue
        rule = (
            ' fill-rule="evenodd"' if (item.curves is None or item.fill_rule == "evenodd") else ""
        )
        lines.append(f'  <path d="{d}"{rule}/>')
    lines.append("</svg>")
    return ("\n".join(lines) + "\n").encode("ascii")


def _item_path_data(item: _Item) -> str:
    parts = []
    if item.curves is not None:
        for sub in item.curves:
            if not sub.segments:
                continue
            words = [f"M{_xy(sub.start)}"]
            for kind, pts in sub.segments:
                words.append(kind + " ".join(_xy(p) for p in pts))
            words.append("Z")
            parts.append(" ".join(words))
    else:
        for ring in item.rings(0.0):
            words = []
            for p in ring:
                text = _xy(p)
                if not words or text != words[-1]:
                    words.append(text)
            if len(words) > 1 and words[-1] == words[0]:
                words.pop()
            if len(words) >= 3:
                parts.append("M" + " L".join(words) + " Z")
    return " ".join(parts)


def _xy(p: Point) -> str:
    # One space between the two numbers, always: rule 9 of the profile does not let a minus
    # sign separate them. A command letter may follow a number directly.
    return f"{_number_text(p[0])} {_number_text(p[1])}"


def _number_text(value: float) -> str:
    """A coordinate as rule 9 asks: on the 0.001 mm grid, with no trailing zeros, no
    exponent and no plus sign, and 0 where it rounds to -0.

    Raises ArtworkError for a coordinate rule 9 cannot hold: one that is not finite, or
    that rounds beyond 999.999 either way. Such artwork reaches far outside the face.
    """
    if not math.isfinite(value):
        raise ArtworkError("The converted artwork has a coordinate that is not a finite number.")
    text = _three_decimals(value)
    if not _GRID_NUMBER.fullmatch(text):
        raise ArtworkError(
            f"The converted artwork reaches {value:.6g} mm, far outside the face; a profile "
            "file holds coordinates from -999.999 to 999.999 mm only."
        )
    return text


def _size_text(value: float) -> str:
    text = _three_decimals(value)
    if float(text) != value:
        raise ValueError("the face size must be writable exactly with three decimals")
    return text
