"""Kept edges become members of the lattice: a rib or strut that runs along the edge.

A kept edge is drawn by a member as wide as `width` and as deep as `depth`, lying
on the surface on both sides of the edge, like a cell wall of the surface pattern
that runs exactly along the edge: on each face a band half the width wide and
`depth` deep. The cells of the pattern end on it, struts join it, and nothing deeper
inside the part is filled.

For a curved (filleted) edge the "edge" is the band of lines along the fillet, so
the whole fillet plus width / 2 on each side becomes the member.

The same function is used on the voxel grid and by the exact field for smoothing,
so the two always describe the same shape.
"""

from __future__ import annotations

import numpy as np

from .strut_field import StrutEvaluator, make_evaluator, smooth_max, smooth_min


import os

# EXPERIMENT (DECISIONS 172): how the exact field gets the kept-edge strip.
#   ""   : per point, the exact distance to the kept edges (as before);
#   "E1" : the grid's distance to the kept edges, interpolated;
#   "E2" : the grid's member field (member_lateral / member_field at the nodes), interpolated.
KEEP_GRID_MODE = os.environ.get("VORONOI_KEEP_GRID", "")
KEEP_BLEND_VOXELS = float(os.environ.get("VORONOI_KEEP_BLEND", "1.0"))  # blend between the pieces of the kept edges (voxels)
COLLINEAR_MM = 1e-4  # a piece this close to its neighbour's line continues it straight


def edge_distance(segments: np.ndarray, h: float, reach: float) -> StrutEvaluator:
    """Distance to the kept edges (pieces of polylines, and for a fillet a band of
    parallel lines), for the grid and the exact field alike.

    The plain distance to the nearest piece creases wherever the nearest piece changes:
    between the parallel lines of a fillet's band and on the inside of every bend. A
    blend of one voxel rounds those creases (without it, Matic's part had 2,150 points
    more than 0.1 mm off its exact shape instead of 1,815). But a smooth minimum of two
    pieces that continue each other in a straight line lowers the distance at their
    joint only: on a straight edge in 2 or 5 mm pieces it put a bump of 0.09-0.125 mm
    on the strip at every joint, and with 0.5 mm pieces it widened the whole strip by
    0.17-0.2 mm. So straight runs are first joined into one piece (merge_collinear);
    only pieces that meet at an angle are blended. Along a curved edge the blend still
    lowers the distance everywhere: the strip there is 0.13-0.17 mm wider than set."""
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
                 rounding: float, along: np.ndarray | None = None) -> np.ndarray:
    """Field of the edge members (negative inside).

    `d` is the signed distance to the input surface (negative inside) and `to_edge` the
    distance to the kept edge. Next to a straight edge, a point `below` the nearest face
    lies `along` = sqrt(to_edge^2 - below^2) from the edge, measured in that face. The
    member is a band on each face of the edge, half the width wide and `depth` deep;
    seen from the nearest face, the band on the other face is the part at most half the
    width deep and at most `depth` along. Rib edges are rounded with `rounding`.
    """
    below = np.clip(-d, 0.0, None)
    if along is None:  # EXPERIMENT 172 (E4): `along` may come interpolated from the grid
        along = edge_along(d, to_edge)
    half = 0.5 * width
    on_this_face = smooth_max(below - depth, along - half, rounding)
    on_other_face = smooth_max(below - half, along - depth, rounding)
    return np.minimum(on_this_face, on_other_face)


def member_lateral(d: np.ndarray, to_edge: np.ndarray, width: float, depth,
                   rounding: float, along: np.ndarray | None = None) -> np.ndarray:
    """The member as part of a patterned skin (A, B, C): only its sideways extent, as a
    wall of the pattern. The skin's own inner face limits it on the edge's nearest face,
    so the member and the skin share one inner face instead of two coincident ones
    (which the voxel grid turns into shards). The band on the other face is still limited
    by `depth`, measured along this face, as in member_field."""
    below = np.clip(-d, 0.0, None)
    if along is None:  # EXPERIMENT 172 (E4): `along` may come interpolated from the grid
        along = edge_along(d, to_edge)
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


def edge_along(d: np.ndarray, to_edge: np.ndarray) -> np.ndarray:
    """Distance from the kept edge measured in its nearest face (see member_field)."""
    below = np.clip(-d, 0.0, None)
    return np.sqrt(np.clip(to_edge**2 - below**2, 0.0, None))


def stored_along(to_edges, d, sdf, deepest, h, reach):
    """E4: `along` at the nodes (from the grid's `d`, which is the blurred inner for
    patterned skins and the distance for the other styles), KEEP_FAR elsewhere."""
    nodes = _member_nodes(to_edges, sdf, deepest, h, reach)
    out = np.full(to_edges.shape, np.float32(KEEP_FAR), dtype=np.float32)
    out[nodes] = edge_along(d[nodes].astype(np.float64), np.minimum(to_edges[nodes], reach).astype(np.float64))
    return out


def sample_grid(values: np.ndarray, grid, points: np.ndarray) -> np.ndarray:
    """Trilinear interpolation of a grid field at world points (as BodyField.sample_inner)."""
    from scipy import ndimage
    return ndimage.map_coordinates(values, grid.to_index(points).T, order=1, mode="nearest")


def extend_to_edges(to_edges: np.ndarray, sdf: np.ndarray, grid, evaluator: StrutEvaluator,
                    reach: float) -> None:
    """Fill in the distance to the kept edges at the nodes just outside the body (sdf from
    one to three voxels), which strut_field leaves at `reach`: the exact field
    interpolates the stored grid at the surface, whose cells have corners up to
    sqrt(3) voxels outside. In place; the grid's own construction is already done."""
    from .parallel import run_chunks
    h = grid.h
    nodes = np.flatnonzero((sdf >= h) & (sdf < 3 * h))
    if len(nodes) == 0:
        return
    values = np.full(len(nodes), np.float32(reach), dtype=np.float32)

    def work(start: int, stop: int) -> None:
        p = grid.points(np.unravel_index(nodes[start:stop], grid.shape))
        close = evaluator.near(p)
        out = np.full(len(p), reach)
        if close.any():
            out[close] = np.minimum(evaluator(p[close]), reach)
        values[start:stop] = out

    run_chunks(work, len(nodes), 20_000)
    to_edges.reshape(-1)[nodes] = values


KEEP_FAR = 1e3  # stored member value where no kept edge is near (mm, far outside)


def _member_nodes(to_edges: np.ndarray, sdf: np.ndarray, deepest: float, h: float, reach: float):
    """Nodes where the stored member field is needed: near a kept edge (one node of
    dilation, so every cell the exact field interpolates in has all its corners), from
    `deepest` below the surface to three voxels outside."""
    from scipy import ndimage
    close = ndimage.binary_dilation(to_edges < reach, iterations=1)
    close &= (sdf > -(deepest + h)) & (sdf < 3 * h)
    return np.nonzero(close)


def stored_lateral(to_edges, inner, sdf, depth, settings, reach, rounding, deepest, h):
    """E2, patterned skins: member_lateral at the nodes (the grid's own values), KEEP_FAR
    elsewhere. `depth` is a number or a grid-shaped (broadcastable) array."""
    nodes = _member_nodes(to_edges, sdf, deepest, h, reach)
    out = np.full(to_edges.shape, np.float32(KEEP_FAR), dtype=np.float32)
    depth_n = np.broadcast_to(depth, to_edges.shape)[nodes] if np.ndim(depth) else depth
    out[nodes] = member_lateral(inner[nodes].astype(np.float64),
                                np.minimum(to_edges[nodes], reach).astype(np.float64),
                                settings.keep_width, depth_n, rounding)
    return out


def stored_members(to_edges, sdf, settings, reach, rounding, deepest, h):
    """E2, other styles: member_field at the nodes, KEEP_FAR elsewhere."""
    nodes = _member_nodes(to_edges, sdf, deepest, h, reach)
    out = np.full(to_edges.shape, np.float32(KEEP_FAR), dtype=np.float32)
    out[nodes] = member_field(sdf[nodes].astype(np.float64),
                              np.minimum(to_edges[nodes], reach).astype(np.float64),
                              settings.keep_width, member_depth(settings), rounding)
    return out
