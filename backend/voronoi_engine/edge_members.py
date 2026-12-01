"""Kept edges become members of the lattice: a rib or strut that runs along the edge.

A kept edge is drawn by a member as wide as `width` and as deep as `depth`, lying
on the surface on both sides of the edge, like a cell wall of the surface pattern
that runs exactly along the edge: on each face a band half the width wide and
`depth` deep. The cells of the pattern end on it, struts join it, and nothing deeper
inside the part is filled.

For a curved (filleted) edge the "edge" is the fillet itself: the facets of the input
that form it (as edge detection groups them), so the whole fillet plus width / 2 on
each side becomes the member. Its distance is the exact distance to those triangles
(FacetDistance), found with a KD-tree of samples on them and a bound that proves the
nearest triangle is among the candidates.

The same function is used on the voxel grid and by the exact field for smoothing,
so the two always describe the same shape.
"""

from __future__ import annotations

import numpy as np

from scipy.spatial import cKDTree

from .parallel import kd_workers, run_chunks
from .strut_field import CHUNK, StrutEvaluator, make_evaluator, sample_segments, smooth_max, smooth_min
from .surface import closest_point_on_triangle, sample_surface


KEEP_BLEND_VOXELS = 1.0  # blend between the pieces of the kept edges (voxels)
COLLINEAR_MM = 1e-4  # a piece this close to its neighbour's line continues it straight
FACET_SPACING_VOXELS = 0.5  # spacing of the samples on a fillet's facets (voxels)
FIRST_K = 8  # nearest samples tried first for the distance to the facets
MAX_K = 256  # from this many samples on, all samples within range are taken (rare)
SLACK_SPACINGS = 0.75  # no point of a triangle is further from its own samples (0.71 measured)


def facet_samples(tri: np.ndarray, spacing: float) -> tuple[np.ndarray, np.ndarray]:
    """Samples of each triangle (points, triangle of each): its inside (sample_surface),
    its edges and its corners. Inside samples alone leave corners of wide triangles up
    to 1.4 spacings from the nearest sample; with edges and corners no point of a
    triangle is further than 0.71 spacing from one of its own samples (measured on
    4,500 random triangles, 500 points each)."""
    inside, face = sample_surface(tri, spacing)
    edges = np.stack([tri, tri[:, [1, 2, 0]]], axis=2).reshape(-1, 2, 3)
    on_edge, edge = sample_segments(edges, spacing)
    return (np.concatenate([inside, on_edge, tri.reshape(-1, 3)]),
            np.concatenate([face, edge // 3, np.repeat(np.arange(len(tri)), 3)]))


class FacetDistance:
    """Exact (unsigned) distance to a set of triangles, up to `reach`.

    The triangles carry samples (facet_samples) held in a KD-tree; the triangles of a
    point's nearest samples are candidates and the exact closest point on each is
    computed. A triangle none of whose samples is among the k nearest cannot be nearer
    than sqrt(D^2 - slack^2), D the distance of the k-th sample: if its closest point q
    to the query point p lies inside it, p - q is perpendicular to the triangle and a
    sample within 0.71 spacing of q is within sqrt(r^2 + (0.71 spacing)^2) of p; if q
    lies on an edge, p - q is perpendicular to that edge and an edge sample is within
    half a spacing of q along it; a corner is itself a sample. When that bound is not
    below the result, the result is exact; otherwise more samples are taken. (The bound
    D - slack, which holds for any sample layout, needed hundreds of samples for points
    a few millimetres from a fillet.) Beyond `reach` values are only known to be at
    least `reach` (callers clip there)."""

    def __init__(self, triangles: np.ndarray, spacing: float, reach: float):
        self.tri = np.asarray(triangles, dtype=np.float64)
        samples, self.sample_face = facet_samples(self.tri, spacing)
        self.tree = cKDTree(samples)
        self.count = len(samples)
        self.slack = SLACK_SPACINGS * spacing
        self.reach = reach

    def near(self, points: np.ndarray) -> np.ndarray:
        distance, _ = self.tree.query(points, k=1, distance_upper_bound=np.hypot(self.reach, self.slack),
                                      workers=kd_workers())
        return np.isfinite(distance)

    def __call__(self, points: np.ndarray, k: int = FIRST_K) -> np.ndarray:
        k = min(k, self.count)
        distance, nearest = self.tree.query(points, k=k, workers=kd_workers())
        distance = distance.reshape(len(points), k)
        result = self._best(points, self.sample_face[nearest.reshape(len(points), k)])
        unsure = distance[:, -1] ** 2 - self.slack ** 2 < np.minimum(result, self.reach) ** 2
        if unsure.any() and k < self.count:
            if k < MAX_K:
                result[unsure] = self(points[unsure], 4 * k)
            else:
                result[unsure] = self._all_within(points[unsure], np.minimum(result[unsure], self.reach))
        return result

    def _best(self, points: np.ndarray, candidates: np.ndarray) -> np.ndarray:
        """Distance to the nearest of each row's candidate triangles (each once)."""
        candidates = np.sort(candidates, axis=1)
        fresh = np.ones(candidates.shape, dtype=bool)
        fresh[:, 1:] = candidates[:, 1:] != candidates[:, :-1]
        row, column = np.nonzero(fresh)
        face = candidates[row, column]
        closest, _ = closest_point_on_triangle(points[row], self.tri[face])
        offset = points[row] - closest
        values = np.full(candidates.shape, np.inf)
        values[row, column] = np.sqrt(np.einsum("ij,ij->i", offset, offset))
        return values.min(axis=1)

    def _all_within(self, points: np.ndarray, bound: np.ndarray) -> np.ndarray:
        """Exact distance by every triangle with a sample within reach of the bound (slow
        path, for points with more than MAX_K samples in reach)."""
        out = bound.copy()
        for i, (p, r) in enumerate(zip(points, bound)):
            near = self.tree.query_ball_point(p, np.hypot(r, self.slack))
            if len(near):
                faces = np.unique(self.sample_face[near])
                closest, _ = closest_point_on_triangle(np.broadcast_to(p, (len(faces), 3)), self.tri[faces])
                out[i] = min(r, float(np.linalg.norm(p - closest, axis=1).min()))
        return out


class KeptEdges:
    """Distance to the kept edges: sharp edges as lines (edge_distance) and curved edges
    (fillets, rounds, hole walls) as the surface they form (FacetDistance). One evaluator
    for the voxel grid and the exact field (smoothing), so both draw the same members.

    A curved edge used to be the band of lines between its facets: the distance to the
    nearest line creases between neighbouring lines, and the one-voxel blend that rounded
    the creases lowered the distance along the whole curve, so the strip came out about
    0.15 mm wider than set, with features near one voxel between the lines. The distance
    to the facets is zero on the whole fillet, measures along the face beside it exactly,
    and has nothing between lines to round. The member is built from it as for a sharp
    edge (member_lateral, member_field), with the fillet in place of the edge line."""

    def __init__(self, segments: np.ndarray, triangles: np.ndarray, h: float, reach: float):
        self.h, self.reach = h, reach
        self.segments = np.asarray(segments, dtype=np.float64).reshape(-1, 2, 3)
        self.triangles = np.asarray(triangles, dtype=np.float64).reshape(-1, 3, 3)
        self.sharp = edge_distance(self.segments, h, reach) if len(self.segments) else None
        self.curved = FacetDistance(self.triangles, FACET_SPACING_VOXELS * h, reach) \
            if len(self.triangles) else None

    def __call__(self, points: np.ndarray):
        """(distance to the sharp edges, distance to the curved edges' facets), clipped
        at `reach`; None for a kind of edge that is not kept. In parallel chunks when
        called from outside a parallel step (the grid)."""
        out = [None if part is None else np.full(len(points), self.reach)
               for part in (self.sharp, self.curved)]

        def work(start: int, stop: int) -> None:
            block = points[start:stop]
            for part, value in zip((self.sharp, self.curved), out):
                if part is not None:
                    close = part.near(block)
                    if close.any():
                        value[start + np.flatnonzero(close)] = np.minimum(part(block[close]), self.reach)

        run_chunks(work, len(points), CHUNK)
        return out[0], out[1]


def kept_lateral(d: np.ndarray, to_edges, width: float, depth, nominal_depth, rounding,
                 h: float) -> np.ndarray:
    """Sideways extent of the kept-edge members as walls of a patterned skin
    (member_lateral), from KeptEdges' distances. `depth` is the skin's depth there,
    `nominal_depth` the same without the extra depth that closes thin walls (thin_core).
    Along a curved edge the band on the other face reaches `nominal_depth` along the
    face: with the extra depth (up to 2.3 mm on Matic's part) its end reached into thin
    walls as loose specks of a few voxels. Sharp and curved members meet with a one-voxel
    blend (at the end of a fillet), as the pieces of a polyline do."""
    sharp, curved = to_edges
    parts = []
    if sharp is not None:
        parts.append(member_lateral(d, sharp, width, depth, rounding))
    if curved is not None:
        parts.append(member_lateral(d, curved, width, nominal_depth, rounding))
    return parts[0] if len(parts) == 1 else smooth_min(parts[0], parts[1], KEEP_BLEND_VOXELS * h)


def kept_member(d: np.ndarray, to_edges, width: float, depth: float, rounding: float,
                h: float) -> np.ndarray:
    """Field of the kept-edge members for skins that do not draw them (styles None and
    Solid, member_field), from KeptEdges' distances."""
    sharp, curved = to_edges
    parts = []
    if sharp is not None:
        parts.append(member_field(d, sharp, width, depth, rounding))
    if curved is not None:
        parts.append(member_field(d, curved, width, depth, rounding))
    return parts[0] if len(parts) == 1 else smooth_min(parts[0], parts[1], KEEP_BLEND_VOXELS * h)


def within_reach(to_edges, reach: float) -> np.ndarray:
    """Points nearer than `reach` to a kept edge, sharp or curved."""
    close = None
    for value in to_edges:
        if value is not None:
            close = value < reach if close is None else close | (value < reach)
    return close


def select(to_edges, index):
    """KeptEdges' distances at `index` (float64)."""
    return tuple(None if value is None else np.asarray(value[index], np.float64) for value in to_edges)


def edge_distance(segments: np.ndarray, h: float, reach: float) -> StrutEvaluator:
    """Distance to sharp kept edges (pieces of polylines), for the grid and the exact
    field alike.

    The plain distance to the nearest piece creases on the inside of every bend; a blend
    of one voxel rounds those creases. But a smooth minimum of two pieces that continue
    each other in a straight line lowers the distance at their joint only: on a straight
    edge in 2 or 5 mm pieces it put a bump of 0.09-0.125 mm on the strip at every joint,
    and with 0.5 mm pieces it widened the whole strip by 0.17-0.2 mm. So straight runs
    are first joined into one piece (merge_collinear); only pieces that meet at an angle
    are blended. (Curved edges are drawn from their facets, see KeptEdges.)"""
    segments = merge_collinear(segments)
    return make_evaluator(segments, np.zeros(len(segments)), KEEP_BLEND_VOXELS * h, h, margin=reach)


def merge_collinear(segments: np.ndarray, tolerance: float = COLLINEAR_MM) -> np.ndarray:
    """The pieces with every straight run (pieces end to end, only two meeting at each
    joint, every end on one line to within `tolerance`) joined into a single piece. The
    union of the pieces, and so the distance to them, does not change (to `tolerance`)."""
    if len(segments) < 2:
        return segments
    ends = segments.reshape(-1, 3)
    _, node = np.unique(np.round(ends / tolerance), axis=0, return_inverse=True)
    node = node.reshape(-1, 2)
    count = np.bincount(node.ravel())
    # Joints where exactly two pieces meet: pair the two pieces at each.
    owner = np.repeat(np.arange(len(segments)), 2)
    order = np.argsort(node.ravel(), kind="stable")
    flat = node.ravel()[order]
    first = np.flatnonzero(np.r_[True, flat[1:] != flat[:-1]])
    joint = first[count[flat[first]] == 2]
    p, q = owner[order][joint], owner[order][joint + 1]
    keep = p != q
    p, q = p[keep], q[keep]
    # Straight: both ends of q lie on p's line (within the tolerance).
    a, b = segments[p, 0], segments[p, 1]
    axis = (b - a) / np.maximum(np.linalg.norm(b - a, axis=1), 1e-300)[:, None]

    def off_line(x: np.ndarray) -> np.ndarray:
        r = x - a
        return np.linalg.norm(r - np.einsum("ij,ij->i", r, axis)[:, None] * axis, axis=1)

    straight = (off_line(segments[q, 0]) < tolerance) & (off_line(segments[q, 1]) < tolerance)
    if not straight.any():
        return segments
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    n = len(segments)
    links = coo_matrix((np.ones(int(straight.sum())), (p[straight], q[straight])), shape=(n, n))
    runs, run = connected_components(links, directed=False)
    # Each run is straight: its two outermost ends along the line make the new piece.
    out = np.empty((runs, 2, 3))
    direction = segments[:, 1] - segments[:, 0]
    reference = np.zeros((runs, 3))
    reference[run] = direction  # any piece's direction stands for the run's
    origin = np.zeros((runs, 3))
    origin[run] = segments[:, 0]
    t = np.einsum("ijk,ik->ij", segments - origin[run][:, None, :], reference[run])
    lo = np.full(runs, np.inf)
    hi = np.full(runs, -np.inf)
    np.minimum.at(lo, run, t.min(axis=1))
    np.maximum.at(hi, run, t.max(axis=1))
    for side, value in ((0, lo), (1, hi)):
        pick = t == value[run][:, None]  # the end(s) furthest along the run
        piece, corner = np.nonzero(pick)
        out[run[piece], side] = segments[piece, corner]
    # Straightness was checked joint by joint: a gently curved chain passes every joint
    # (a 1000 mm radius in 0.3 mm pieces bends by 0.00005 mm per joint) but drifts away
    # from its chord (1.25 mm over 100 mm). A run is merged only if every end of its
    # pieces lies on the merged line; otherwise its pieces stay as they were.
    a, b = out[run, 0], out[run, 1]
    axis = (b - a) / np.maximum(np.linalg.norm(b - a, axis=1), 1e-300)[:, None]
    drift = np.zeros(len(segments))
    for corner in (0, 1):
        r = segments[:, corner] - a
        drift = np.maximum(drift, np.linalg.norm(
            r - np.einsum("ij,ij->i", r, axis)[:, None] * axis, axis=1))
    bent = np.zeros(runs, dtype=bool)
    np.logical_or.at(bent, run, drift >= tolerance)
    return np.concatenate([out[~bent], segments[bent[run]]])


def member_field(d: np.ndarray, to_edge: np.ndarray, width: float, depth: float,
                 rounding: float) -> np.ndarray:
    """Field of the edge members (negative inside).

    `d` is the signed distance to the input surface (negative inside) and `to_edge` the
    distance to the kept edge. Next to a straight edge, a point `below` the nearest face
    lies `along` = sqrt(to_edge^2 - below^2) from the edge, measured in that face. The
    member is a band on each face of the edge, half the width wide and `depth` deep;
    seen from the nearest face, the band on the other face is the part at most half the
    width deep and at most `depth` along. Rib edges are rounded with `rounding`.
    """
    below = np.clip(-d, 0.0, None)
    along = np.sqrt(np.clip(to_edge**2 - below**2, 0.0, None))
    half = 0.5 * width
    on_this_face = smooth_max(below - depth, along - half, rounding)
    on_other_face = smooth_max(below - half, along - depth, rounding)
    return np.minimum(on_this_face, on_other_face)


def member_lateral(d: np.ndarray, to_edge: np.ndarray, width: float, depth,
                   rounding: float) -> np.ndarray:
    """The member as part of a patterned skin (A, B, C): only its sideways extent, as a
    wall of the pattern. The skin's own inner face limits it on the edge's nearest face,
    so the member and the skin share one inner face instead of two coincident ones
    (which the voxel grid turns into shards). The band on the other face is still limited
    by `depth`, measured along this face, as in member_field."""
    below = np.clip(-d, 0.0, None)
    along = np.sqrt(np.clip(to_edge**2 - below**2, 0.0, None))
    half = 0.5 * width
    on_this_face = along - half
    on_other_face = smooth_max(below - half, along - depth, rounding)
    # Where the bands on the two faces meet, the corner is rounded too: a sharp inside
    # corner along the whole edge is a crease the voxel grid turns into a saw-tooth row.
    return smooth_min(on_this_face, on_other_face, rounding)


MIN_ROUNDING_VOXELS = 2.0  # a rounding radius the voxel grid can draw without teeth


def edge_rounding_range(settings, h: float) -> tuple[float, float]:
    """(rounding used everywhere, rounding next to kept edges). With a radius under about
    two voxels the grid draws rounded edges (rib edges, hole rims, the grooves beside kept
    edges) as a saw-tooth row of shards, so the radius used is at least two voxels. A
    rounding of 0 (sharp) is left as set. Both values are the same since the minimum
    applies everywhere; the pair is kept for the callers that size margins."""
    rounding = settings.edge_rounding
    if rounding <= 0:
        return rounding, rounding
    used = max(rounding, MIN_ROUNDING_VOXELS * h)
    return used, used


def blend_used(settings, h: float) -> float:
    """Blend radius (strut joints, struts into the skin, rib joints): at least two voxels
    for the same reason as the rounding (edge_rounding_range). 0 stays 0."""
    blend = settings.blend_radius
    return max(blend, MIN_ROUNDING_VOXELS * h) if blend > 0 else blend


def rounding_near_edges(to_edge: np.ndarray, settings, h: float):
    """Rounding radius next to kept edges: the same as everywhere (edge_rounding_range)."""
    return edge_rounding_range(settings, h)[1]


def member_in_skin(surface_style: str) -> bool:
    """Styles whose skin draws the kept edges itself (see member_lateral)."""
    return surface_style in ("perforated", "rib_lattice", "embossed")


def member_depth(settings) -> float:
    """Patterned and closed skins: as deep as the skin (shell, or ribs for B). Bare struts
    (style None): as deep as wide."""
    if settings.surface_style in ("perforated", "embossed", "solid"):
        return settings.shell_thickness
    if settings.surface_style == "rib_lattice":
        return settings.rib_width
    return settings.keep_width


def member_reach(settings, h: float, rounding: float) -> float:
    """How far from a kept edge a point can be and still be affected (incl. blending)."""
    return 0.5 * settings.keep_width + member_depth(settings) + 2 * h + rounding + blend_used(settings, h)
