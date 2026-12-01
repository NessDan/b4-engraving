"""The filled area of an artwork, built exactly from its rings and fill rules.

How the area is found:

1. The rings of every path are cut wherever they cross or touch, all paths together.
   The cut lines divide the plane into faces (the "planar arrangement").
2. For each face, one point inside it is taken, and each path's rings are counted around
   that point. That count, the winding number, is the same everywhere inside one face.
3. A face is kept when any path fills it by that path's own rule: a winding number that
   is not zero for "nonzero", an odd one for "evenodd". So overlapping paths can neither
   burn an area twice nor cancel each other out.
4. The kept faces are merged. They come from one arrangement, so they meet edge to edge
   and never overlap, and merging them only removes the edges between them. A general
   polygon union is used only where GEOS refuses that because two faces overlap by a
   rounding error: GEOS's union can lose a whole piece when two edges are less than a
   rounding error apart, which is why it is not the normal way.

The cutting, the faces and the merging are done by GEOS through shapely. The winding
numbers are counted here.

Two checks make sure a GEOS failure is never silent. The winding numbers must account for
each path's signed area exactly (the sum over the faces of winding number times area is
the signed area of the rings), and the merged area must equal the sum of the kept faces.
If either fails, or GEOS raises, everything is done once more with the corners rounded to
a 1e-9 mm grid and the cutting snap-rounded to it, which GEOS does robustly. If that also
fails, the artwork is refused with ArtworkError rather than handed on smaller.

The work is bounded. Artwork with too many corners, too many crossings, too many faces or
too much counting is refused with ArtworkError before the time runs away; the limits are
the MAX_ constants below. Real artwork is far inside them: the factory files have at most
5,932 corners, about 2,300 touching edge pairs and 600 faces.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Sequence

import numpy as np
import shapely

from laserstation.errors import ArtworkError
from laserstation.model import Artwork, Bounds, Point

SLIVER_AREA_MM2 = 1e-6
"""Separate pieces and holes smaller than this are removed. A square of this area is
one micrometre on a side, far below anything the laser can mark."""

MAX_EDGES = 100_000
"""The most corners all rings together may have."""

MAX_CANDIDATE_PAIRS = 10_000_000
"""The most pairs of edges whose bounding boxes meet. Counting crossings costs this much."""

MAX_CROSSINGS = 50_000
"""The most pairs of edges that cross or touch, edges next to each other in a ring apart."""

MAX_FACES = 50_000
"""The most faces the arrangement may have."""

MAX_RAY_PAIRS = 10_000_000
"""The most (face, edge) pairs examined while counting winding numbers."""

_FILL_RULES = ("nonzero", "evenodd")

_UNRESOLVED = "The artwork's outlines could not be turned into a clean filled area."
_TOO_MANY_CORNERS = (
    f"The artwork's outlines have more than {MAX_EDGES:,} corners, too many to turn into a "
    "filled area."
)
_TOO_TANGLED = (
    "The artwork's outlines cross or overlap each other too often to be turned into a filled area."
)

_QUERY_PAIRS = 1_000_000
"""Roughly how many pairs one tree query may hand back, to keep memory bounded."""

_AREA_ABSOLUTE_MM2 = 1e-7
_AREA_RELATIVE = 1e-9
"""How far the self-checks allow areas to disagree by rounding. Anything lost beyond
this is refused; anything within it is far below the sliver limit."""

# (face index, group index, winding number) arrays, only where the winding number is not 0.
_Windings = tuple[np.ndarray, np.ndarray, np.ndarray]


class Region:
    """The filled area of an artwork, in FACE millimetres. Immutable."""

    __slots__ = ("_geometry",)

    def __init__(self, geometry: shapely.Geometry) -> None:
        """For this module only: build regions with ``from_artwork`` or ``from_polygons``.

        ``geometry`` must already be a valid Polygon or MultiPolygon without slivers.
        """
        object.__setattr__(self, "_geometry", geometry)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a Region cannot be changed")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a Region cannot be changed")

    @classmethod
    def from_artwork(cls, artwork: Artwork) -> Region:
        """Fill each path by its own fill rule, then merge the paths.

        Raises ValueError for a coordinate that is not finite or an unknown fill rule, and
        ArtworkError if the outlines cannot be resolved into a valid area or are too
        complex to resolve within the limits of this module.
        """
        rings: list[Sequence[Point]] = []
        groups: list[int] = []
        evenodd = []
        for number, path in enumerate(artwork.paths):
            if path.fill_rule not in _FILL_RULES:
                raise ValueError(f"unknown fill rule {path.fill_rule!r}")
            evenodd.append(path.fill_rule == "evenodd")
            rings.extend(path.rings)
            groups.extend([number] * len(path.rings))
        uses_evenodd = np.array(evenodd, dtype=bool)

        def keep(windings: _Windings) -> np.ndarray:
            face, group, winding = windings
            filled = ~uses_evenodd[group] | (np.mod(winding, 2) == 1)
            return np.unique(face[filled])

        return cls(_filled_area(rings, groups, keep))

    @classmethod
    def from_polygons(cls, polygons: Sequence[Sequence[Sequence[Point]]]) -> Region:
        """Merge polygons given as ``[[exterior, hole, ...], ...]``.

        A hole only ever removes area from its own polygon: where it reaches outside the
        exterior it does nothing. The direction of the rings does not matter.

        Raises the same errors as ``from_artwork``.
        """
        rings: list[Sequence[Point]] = []
        polygon_of_ring: list[int] = []
        is_exterior: list[bool] = []
        for number, polygon in enumerate(polygons):
            for position, ring in enumerate(polygon):
                rings.append(ring)
                polygon_of_ring.append(number)
                is_exterior.append(position == 0)
        # Every ring is its own group, filled by itself under the nonzero rule.
        polygon_of_group = np.array(polygon_of_ring, dtype=np.int64)
        exterior_group = np.array(is_exterior, dtype=bool)
        count = max(1, len(polygons))

        def keep(windings: _Windings) -> np.ndarray:
            face, group, _ = windings
            key = face * count + polygon_of_group[group]
            covered_by_exterior = np.unique(key[exterior_group[group]])
            covered_by_hole = np.unique(key[~exterior_group[group]])
            filled = np.setdiff1d(covered_by_exterior, covered_by_hole, assume_unique=True)
            return np.unique(filled // count)

        return cls(_filled_area(rings, list(range(len(rings))), keep))

    @property
    def is_empty(self) -> bool:
        return bool(self._geometry.is_empty)

    @property
    def bounds(self) -> Bounds:
        """(min_x, min_y, max_x, max_y). Raises ValueError for an empty region."""
        if self.is_empty:
            # shapely answers with four NaNs here. A NaN must never reach the laser.
            raise ValueError("an empty region has no bounds")
        min_x, min_y, max_x, max_y = self._geometry.bounds
        return (float(min_x), float(min_y), float(max_x), float(max_y))

    @property
    def area_mm2(self) -> float:
        return float(self._geometry.area)

    def contours(self) -> tuple[tuple[Point, ...], ...]:
        """Every outline of the area, outer edges and holes alike.

        Each is a closed ring given without repeating its first point.
        """
        if self.is_empty:
            return ()
        rings = []
        for polygon in _polygons_in(self._geometry):
            rings.extend(_open_ring(ring) for ring in (polygon.exterior, *polygon.interiors))
        return tuple(rings)

    def hull(self) -> tuple[Point, ...]:
        """The convex hull as a closed ring without a repeated first point.

        Empty for an empty region.
        """
        if self.is_empty:
            return ()
        return _open_ring(self._geometry.convex_hull.exterior)

    def contains(self, p: Point) -> bool:
        """True if the point is inside the area or on its edge."""
        x, y = p
        if not (math.isfinite(x) and math.isfinite(y)):
            return False
        return bool(self._geometry.covers(shapely.Point(x, y)))

    def to_shapely(self) -> shapely.Geometry:
        """The underlying valid Polygon or MultiPolygon, for tests and rendering."""
        return self._geometry


# ------------------------------------------------------------------- the arrangement


class _Edges:
    """Every edge of every usable ring, as numpy arrays, edges of no length left out."""

    def __init__(self, rings: Sequence[Sequence[Point]], groups: Sequence[int]) -> None:
        # Fewer than three points cannot enclose anything.
        usable = [
            (ring, group) for ring, group in zip(rings, groups, strict=True) if len(ring) >= 3
        ]
        lengths = np.array([len(ring) for ring, _ in usable], dtype=np.int64)
        if lengths.sum() > MAX_EDGES:
            raise ArtworkError(_TOO_MANY_CORNERS)
        points = np.array(
            list(itertools.chain.from_iterable(ring for ring, _ in usable)), dtype=float
        ).reshape(-1, 2)
        first = np.cumsum(lengths) - lengths
        ring_of_point = np.repeat(np.arange(len(usable)), lengths)
        following_point = np.arange(len(points)) + 1
        following_point[first + lengths - 1] = first
        ends = points[following_point]

        has_length = np.any(points != ends, axis=1)
        self.starts = points[has_length]
        self.ends = ends[has_length]
        self.ring = ring_of_point[has_length]
        group_of_ring = np.array([group for _, group in usable], dtype=np.int64)
        self.group = group_of_ring[self.ring]
        # The first corner of each ring, which the signed areas are measured from.
        self.origin = points[first][self.ring] if usable else np.zeros((0, 2))
        # True for an edge that runs from its higher end to its lower end, ordering the
        # ends by x and then by y.
        self.backward = (self.starts[:, 0] > self.ends[:, 0]) | (
            (self.starts[:, 0] == self.ends[:, 0]) & (self.starts[:, 1] > self.ends[:, 1])
        )

        # The next edge along the same ring, closing round at the ring's last edge.
        count = len(self.starts)
        self.following = np.arange(count) + 1
        if count:
            starts_ring = np.flatnonzero(np.r_[True, self.ring[1:] != self.ring[:-1]])
            ends_ring = np.r_[starts_ring[1:], count] - 1
            self.following[ends_ring] = starts_ring

    def __len__(self) -> int:
        return len(self.starts)

    def undirected(self) -> np.ndarray:
        """Every edge once, as (2, 2) end points, lower end first, in sorted order."""
        backward = self.backward[:, None]
        low = np.where(backward, self.ends, self.starts)
        high = np.where(backward, self.starts, self.ends)
        return np.unique(np.hstack([low, high]), axis=0).reshape(-1, 2, 2)

    def signed_area_by_group(self, groups: int) -> tuple[np.ndarray, np.ndarray]:
        """For each group: the sum of its rings' signed areas, and of their sizes."""
        sx = self.starts[:, 0] - self.origin[:, 0]
        sy = self.starts[:, 1] - self.origin[:, 1]
        ex = self.ends[:, 0] - self.origin[:, 0]
        ey = self.ends[:, 1] - self.origin[:, 1]
        per_ring = np.bincount(self.ring, weights=(sx * ey - ex * sy) / 2.0)
        group_of_ring = np.zeros(len(per_ring), dtype=np.int64)
        group_of_ring[self.ring] = self.group
        signed = np.bincount(group_of_ring, weights=per_ring, minlength=groups)
        size = np.bincount(group_of_ring, weights=np.abs(per_ring), minlength=groups)
        return signed, size

    def length_by_group(self, groups: int) -> np.ndarray:
        """For each group, the total length of its edges."""
        lengths = np.hypot(*(self.ends - self.starts).T)
        return np.bincount(self.group, weights=lengths, minlength=groups)


def _filled_area(
    rings: Sequence[Sequence[Point]],
    groups: Sequence[int],
    keep: Callable[[_Windings], np.ndarray],
) -> shapely.Geometry:
    """The merged faces that ``keep`` chooses, cleaned of slivers.

    ``groups`` gives each ring's group; winding numbers are counted per group. ``keep``
    receives the non-zero winding numbers and returns the indices of the faces to keep.
    """
    for ring in rings:
        for x, y in ring:
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError("every coordinate of a ring must be finite")
    edges = _Edges(rings, groups)
    if len(edges) == 0:
        return shapely.Polygon()
    group_count = max(groups) + 1

    try:
        return _resolved(edges, group_count, keep, grid=0.0)
    except _Unresolved:
        pass
    # Second and last try. Cutting in floating point can lose faces when corners lie a
    # rounding error from other edges (1e-308 beside 0, say). Snap rounding cannot: every
    # corner and crossing is moved to a grid far finer than the laser can resolve.
    scale = _grid_scale(edges)
    on_grid = [np.round(np.asarray(ring, dtype=float) * scale) / scale for ring in rings]
    edges = _Edges(on_grid, groups)
    if len(edges) == 0:
        return shapely.Polygon()
    try:
        return _resolved(edges, group_count, keep, grid=1.0 / scale)
    except _Unresolved as failure:
        raise ArtworkError(_UNRESOLVED) from failure


class _Unresolved(Exception):
    """GEOS failed, or its faces did not pass the checks."""


def _grid_scale(edges: _Edges) -> float:
    """One over the grid for snap rounding: 1e9 (a grid of 1e-9 mm) for anything on a
    face, coarser for coordinates beyond 100 mm so the grid stays within a double's
    precision. Always a power of ten, so coordinates with few decimals stay exact."""
    largest = float(np.max(np.abs(np.concatenate([edges.starts, edges.ends]))))
    digits = max(0, math.ceil(math.log10(largest / 100.0))) if largest > 100.0 else 0
    return 10.0 ** (9 - digits)


def _resolved(
    edges: _Edges, group_count: int, keep: Callable[[_Windings], np.ndarray], grid: float
) -> shapely.Geometry:
    """Steps 1 to 4 for the given edges. ``grid`` is 0 to cut in floating point, or the
    grid to snap-round to. Raises _Unresolved if GEOS fails or a check does."""
    try:
        segments = shapely.linestrings(np.stack([edges.starts, edges.ends], axis=1))
        tree = shapely.STRtree(segments)
        _check_crossings(edges, segments, tree)

        # Step 1: cut the edges where they meet, and collect the faces between them. The
        # edges go in undirected, each once and in a fixed order, so that the faces cannot
        # depend on which way a ring runs, where it starts or which path comes first.
        lines = shapely.linestrings(edges.undirected())
        if grid:
            cut_lines = shapely.unary_union(lines, grid_size=grid)
        else:
            cut_lines = shapely.unary_union(lines)
        faces = shapely.get_parts(shapely.polygonize([cut_lines]))
        faces = faces[~shapely.is_empty(faces)]
        if len(faces) > MAX_FACES:
            raise ArtworkError(_TOO_TANGLED)
        # Snap rounding moves each edge by up to the grid, which changes areas by up to
        # the grid times the length of the edges.
        slack = 2.0 * grid * edges.length_by_group(group_count)
        if len(faces) == 0:
            # No face at all: every ring encloses nothing. Make sure that is the truth.
            _check_windings(edges, group_count, _no_windings(), np.zeros(0), slack)
            return shapely.Polygon()

        # Steps 2 and 3: count winding numbers and keep the faces the fill rules fill.
        areas = shapely.area(faces)
        windings = _winding_numbers(edges, tree, faces, group_count)
        _check_windings(edges, group_count, windings, areas, slack)
        kept = keep(windings)

        # Step 4: merge the kept faces, which share edges but never overlap.
        if len(kept) == 0:
            return shapely.Polygon()
        merged = _merged(faces[kept])
        _check_merged(merged, float(np.sum(areas[kept])))
        return _cleaned(merged)
    except shapely.errors.GEOSException as failure:
        raise _Unresolved from failure


def _merged(faces: np.ndarray) -> shapely.Geometry:
    """The faces merged into one area. Checked afterwards by ``_check_merged``.

    Only faces that touch need merging. A face that touches no other is taken as it is,
    which keeps artwork of many separate small shapes fast.
    """
    group = _touching_groups(faces)
    sizes = np.bincount(group)
    parts = list(faces[sizes[group] == 1])
    for number in np.flatnonzero(sizes > 1):
        parts.extend(_polygons_in(_merged_group(faces[group == number])))
    return parts[0] if len(parts) == 1 else shapely.MultiPolygon(parts)


def _merged_group(faces: np.ndarray) -> shapely.Geometry:
    """Faces that touch, merged."""
    try:
        merged = shapely.coverage_union_all(faces)
    except shapely.errors.GEOSException:
        # GEOS refuses faces that overlap, even by a rounding error, as slivers between
        # two edges a few 1e-16 mm apart do. A general union copes with that; if it loses
        # anything real, the area check refuses the artwork.
        merged = shapely.union_all(faces)
    if not shapely.is_valid(merged):
        # The merge can leave an outline that touches itself at a corner, which is not a
        # valid polygon. Rebuilding from the same outline, by which side of it each part
        # lies on, fixes that without any union.
        merged = _area_of(shapely.make_valid(merged, method="linework"))
    return merged


def _touching_groups(faces: np.ndarray) -> np.ndarray:
    """A group number for each face: faces that touch, directly or through others, share
    one."""
    first, second = shapely.STRtree(faces).query(faces, predicate="intersects")
    leader = list(range(len(faces)))

    def lead(index: int) -> int:
        while leader[index] != index:
            leader[index] = leader[leader[index]]
            index = leader[index]
        return index

    for a, b in zip(first.tolist(), second.tolist(), strict=True):
        if a < b:
            la, lb = lead(a), lead(b)
            if la != lb:
                leader[max(la, lb)] = min(la, lb)
    _, group = np.unique([lead(index) for index in range(len(faces))], return_inverse=True)
    return group


def _check_crossings(edges: _Edges, segments: np.ndarray, tree: shapely.STRtree) -> None:
    """Refuse artwork whose edges cross or overlap too often to cut in bounded time.

    Pairs of edges next to each other in a ring always touch and are not counted.
    """
    candidates = 0
    crossings = 0
    chunk = max(1, _QUERY_PAIRS // len(edges))
    for low in range(0, len(edges), chunk):
        mine, other = tree.query(segments[low : low + chunk])
        mine = mine + low
        wanted = (mine < other) & (other != edges.following[mine])
        wanted &= mine != edges.following[other]
        mine, other = mine[wanted], other[wanted]
        candidates += len(mine)
        if candidates > MAX_CANDIDATE_PAIRS:
            raise ArtworkError(_TOO_TANGLED)
        crossings += _count_touching(edges, mine, other)
        if crossings > MAX_CROSSINGS:
            raise ArtworkError(_TOO_TANGLED)


def _count_touching(edges: _Edges, a: np.ndarray, b: np.ndarray) -> int:
    """How many of the pairs of edges (whose boxes meet) cross or touch.

    Only used to bound the work, so rounding at a near miss does not matter.
    """

    def side(p: np.ndarray, q: np.ndarray, r: np.ndarray) -> np.ndarray:
        """-1, 0 or +1: which side of the line from p to q each r lies on."""
        along = q - p
        to_r = r - p
        return np.sign(along[:, 0] * to_r[:, 1] - along[:, 1] * to_r[:, 0])

    a1, a2, b1, b2 = edges.starts[a], edges.ends[a], edges.starts[b], edges.ends[b]
    with np.errstate(all="ignore"):
        a_spans_b = side(b1, b2, a1) * side(b1, b2, a2) <= 0
        b_spans_a = side(a1, a2, b1) * side(a1, a2, b2) <= 0
    return int(np.count_nonzero(a_spans_b & b_spans_a))


def _no_windings() -> _Windings:
    empty = np.zeros(0, dtype=np.int64)
    return (empty, empty, empty)


def _winding_numbers(
    edges: _Edges, tree: shapely.STRtree, faces: np.ndarray, group_count: int
) -> _Windings:
    """For every face and every group, how many times the group's rings go round the face.

    One point inside each face is taken, and a ray is sent from it to whichever side of
    the artwork is nearer. Each edge that crosses the ray counts +1 or -1 by the direction
    it crosses in. An edge end exactly at the ray's height counts as above it, so a ring
    that passes through that height at a corner is counted once and not twice.
    """
    px, py = _points_inside(faces)
    # A face without a point is counted as wound zero times; see _points_inside.
    with_point = np.flatnonzero(np.isfinite(px))
    x1, y1 = edges.starts[:, 0], edges.starts[:, 1]
    x2, y2 = edges.ends[:, 0], edges.ends[:, 1]
    left_end = float(min(x1.min(), x2.min())) - 1.0
    right_end = float(max(x1.max(), x2.max())) + 1.0
    to_the_right = (right_end - px) <= (px - left_end)
    # The ray starts a hair behind the point, so that an edge passing the point at a
    # rounding error's distance is still looked at; the exact test below decides.
    sx, sy = px[with_point], py[with_point]
    hair = 1e-9 * (1.0 + np.abs(sx))
    ray_start = np.where(to_the_right[with_point], sx - hair, left_end)
    ray_end = np.where(to_the_right[with_point], right_end, sx + hair)
    rays = shapely.linestrings(
        np.stack(
            [np.column_stack([ray_start, sy]), np.column_stack([ray_end, sy])],
            axis=1,
        )
    )

    found_face, found_group, found_winding = [], [], []
    examined = 0
    chunk = max(1, _QUERY_PAIRS // len(edges))
    for low in range(0, len(rays), chunk):
        ray, edge = tree.query(rays[low : low + chunk])
        examined += len(ray)
        if examined > MAX_RAY_PAIRS:
            raise ArtworkError(_TOO_TANGLED)
        face = with_point[ray + low]
        x, y = px[face], py[face]
        ex1, ey1, ex2, ey2 = x1[edge], y1[edge], x2[edge], y2[edge]
        # Where the edge meets the ray's height, it is to the right of the point exactly
        # when this has the sign of the edge's direction in y. It is worked out with the
        # edge's lower end first and then turned round for an edge that runs the other
        # way, so that a ring traced backward gives exactly the opposite count even where
        # the products round to zero.
        backward = edges.backward[edge]
        lx, ly = np.where(backward, ex2, ex1), np.where(backward, ey2, ey1)
        hx, hy = np.where(backward, ex1, ex2), np.where(backward, ey1, ey2)
        side = (hx - lx) * (y - ly) - (x - lx) * (hy - ly)
        side = np.where(backward, -side, side)
        going_up = (ey1 <= y) & (y < ey2)
        going_down = (ey2 <= y) & (y < ey1)
        right_count = (going_up & (side > 0)).astype(np.int64) - (going_down & (side < 0))
        # Every ring crosses a whole horizontal line as often upward as downward, so the
        # count on the left is the count on the right with its sign turned round.
        left_count = (going_down & (side > 0)).astype(np.int64) - (going_up & (side < 0))
        count = np.where(to_the_right[face], right_count, left_count)
        counted = count != 0
        if not np.any(counted):
            continue
        key = face[counted] * group_count + edges.group[edge[counted]]
        keys, position = np.unique(key, return_inverse=True)
        winding = np.rint(np.bincount(position, weights=count[counted])).astype(np.int64)
        nonzero = winding != 0
        found_face.append(keys[nonzero] // group_count)
        found_group.append(keys[nonzero] % group_count)
        found_winding.append(winding[nonzero])
    if not found_face:
        return _no_windings()
    return (np.concatenate(found_face), np.concatenate(found_group), np.concatenate(found_winding))


def _points_inside(faces: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """For each face, the x and y of a point strictly inside it; NaN where none is found.

    GEOS's interior point can land on the boundary of a face that nearly pinches itself
    (a corner 1e-38 mm beside an edge does it), and a point on the boundary would be given
    the winding number of a neighbour. Such points are replaced by the centre of the
    face's largest triangle. A face left without a point counts as wound zero times, which
    the area check in ``_check_windings`` refuses unless the face is negligibly small.
    """
    with np.errstate(over="ignore"):
        points = shapely.point_on_surface(faces)
    found = shapely.contains_properly(faces, points)
    for index in np.flatnonzero(~found):
        try:
            triangles = shapely.get_parts(shapely.constrained_delaunay_triangles(faces[index]))
        except shapely.errors.GEOSException:
            # GEOS cannot triangulate some faces that nearly collapse. They stay without a
            # point, and the area check decides whether that matters.
            continue
        if len(triangles):
            candidate = shapely.centroid(triangles[np.argmax(shapely.area(triangles))])
            if shapely.contains_properly(faces[index], candidate):
                points[index] = candidate
                found[index] = True
    x = np.full(len(faces), np.nan)
    y = np.full(len(faces), np.nan)
    x[found] = shapely.get_x(points[found])
    y[found] = shapely.get_y(points[found])
    return x, y


def _check_windings(
    edges: _Edges,
    group_count: int,
    windings: _Windings,
    areas: np.ndarray,
    slack: np.ndarray,
) -> None:
    """The winding numbers must account for every group's signed area.

    Over the whole plane, the integral of a group's winding number is the sum of the
    signed areas of its rings. A face that GEOS lost, or a winding number counted wrong,
    shows up as a difference. ``slack`` is what snap rounding may add, per group.
    """
    face, group, winding = windings
    signed, size = edges.signed_area_by_group(group_count)
    weighted = winding * areas[face]
    from_faces = np.bincount(group, weights=weighted, minlength=group_count)
    covered = np.bincount(group, weights=np.abs(weighted), minlength=group_count)
    allowed = _AREA_ABSOLUTE_MM2 + _AREA_RELATIVE * (size + covered) + slack
    if not np.all(np.abs(from_faces - signed) <= allowed):
        raise _Unresolved("the faces do not account for the rings' area")


def _check_merged(merged: shapely.Geometry, kept_area: float) -> None:
    """The merged faces must be a valid area exactly as large as the faces together."""
    if merged.geom_type not in ("Polygon", "MultiPolygon") or not shapely.is_valid(merged):
        raise _Unresolved("the merged faces are not a valid area")
    allowed = _AREA_ABSOLUTE_MM2 + _AREA_RELATIVE * kept_area
    if not abs(merged.area - kept_area) <= allowed:
        raise _Unresolved("the merged faces lost or gained area")


def _area_of(geometry: shapely.Geometry) -> shapely.Geometry:
    """The polygons of a geometry as one Polygon or MultiPolygon; lines and points dropped."""
    polygons = _polygons_in(geometry)
    if len(polygons) == 1:
        return polygons[0]
    return shapely.MultiPolygon(polygons)


def _cleaned(area: shapely.Geometry) -> shapely.Geometry:
    """The area as one valid Polygon or MultiPolygon without slivers, in canonical order."""
    kept = shapely.get_parts(area)
    kept = kept[~shapely.is_empty(kept)]
    kept = kept[shapely.area(kept) >= SLIVER_AREA_MM2]
    for index in np.flatnonzero(shapely.get_num_interior_rings(kept) > 0):
        polygon = kept[index]
        holes = [
            hole for hole in polygon.interiors if shapely.Polygon(hole).area >= SLIVER_AREA_MM2
        ]
        if len(holes) != len(polygon.interiors):
            kept[index] = shapely.Polygon(polygon.exterior, holes)

    if len(kept) == 0:
        cleaned = shapely.Polygon()
    elif len(kept) == 1:
        cleaned = kept[0]
    else:
        cleaned = shapely.multipolygons(kept)
    # One canonical order of rings and corners, so equal areas give equal contours.
    cleaned = shapely.normalize(cleaned)
    if not shapely.is_valid(cleaned):
        raise _Unresolved("the area without slivers is not valid")
    return cleaned


def _polygons_in(geometry: shapely.Geometry) -> list[shapely.Polygon]:
    """Every Polygon inside a geometry, however deeply it is nested.

    Lines and points are left out: they have no area to engrave.
    """
    if geometry.geom_type == "Polygon":
        return [] if geometry.is_empty else [geometry]
    if geometry.geom_type in ("MultiPolygon", "GeometryCollection"):
        return [polygon for part in geometry.geoms for polygon in _polygons_in(part)]
    return []


def _open_ring(ring: shapely.LinearRing) -> tuple[Point, ...]:
    """A shapely ring's corners without the repeated closing point."""
    return tuple((float(x), float(y)) for x, y in ring.coords[:-1])
