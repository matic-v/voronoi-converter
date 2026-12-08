"""Make interior struts end on skin material when the skin is open (styles A and B).

Surface and interior seeds are independent, so a strut heading for the skin would
often arrive at a hole and end as a loose stub. Here every strut that reaches the
skin is re-aimed: it keeps its inner end and its outer end is moved to the nearest
cell wall of the surface pattern - the middle of a wall between two holes (A) or of
a rib (B) - half-way into the skin.

Several struts leave a node near the skin (a Voronoi node has four edges, and two or
three of them often cross the skin close together). Re-aimed, they can land on the
same wall point, or within a strut diameter of each other: two struts lying on top of
each other along their whole length. The smooth union of the blend radius does not
treat a copy as nothing: each copy lowers the field by up to a quarter of the blend
radius, so such a pair is a fatter strut with a web or tent where it meets the skin.
Of the re-aimed struts that share their inner end, only one per anchor spot is kept:
the shortest (the most direct), and any other whose anchor lies within a strut
diameter of an anchor already kept is dropped.

A node of the lattice itself can also lie just below the skin's inner face, under an
opening: its struts are cut half-way into the skin, but the node and the round backs
of its struts stay in view through the hole as a knob (the user circled four on one
part). So under an opening the skin counts as deeper for the re-aiming: by
a strut radius plus the blend radius (ZONE_FRACTION of it: the depth to which a node
shows). A point there is not an
inner end; a strut from a deeper node into the zone is re-aimed from that node at the
wall nearest where it enters the zone, and a strut wholly in the zone (or beyond) is
dropped. Moving such nodes onto the ribs instead was tried twice and dropped: a node's
struts spread out in all directions, so a moved node traded its knob for bars under
the openings (entry 175).

Each re-aimed strut takes, of the walls round the cell it enters (the nearest and the
walls to its next WALL_CANDIDATES neighbouring cells) and its own line where that runs
into skin material, the one it can reach with the least length running under an
opening near the skin (`visible_length`): the nearest wall is often across an opening.
Anchors of different nodes that land within a strut diameter of an anchor already
placed are joined to it, so struts from several nodes meet at one point of a rib
instead of fanning out next to each other, unless that would bring more of the strut
into view.

What is left can still end in nothing: when the other struts of a node under a rib
were dropped (in the zone) or kept once, the node keeps a single strut to the wall
above it, and the node, a little below the skin's inner face, is a ball seen through
the next opening (a knob on the user's part, entry 177). `drop_free_ends` removes a
strut whose end has no other strut and lies below the skin's inner face (where it is
not inside skin material), repeatedly, after the struts are made self-supporting.
Struts that join skin to skin (across a thin wall) have no such end and stay.
"""

from __future__ import annotations

import numpy as np
from scipy.spatial import cKDTree

from .body_field import BodyField
from .surface_pattern import SurfacePattern
from .parallel import kd_workers

ANCHOR_DEPTH = 0.6  # of the skin depth, measured from the surface
BISECTION_STEPS = 10
WALL_STEPS = 4
WALL_CANDIDATES = 3  # neighbouring cells whose walls are offered to a re-aimed strut
# Re-aimed struts from one node whose anchors are closer than this many strut
# diameters overlap along their whole length: one of them is kept.
SAME_ANCHOR_DIAMETERS = 1.0
# Depth of the zone under an opening where no strut node is kept, as a fraction of a
# strut radius plus the blend radius (the depth to which a node's round shows through
# the hole). Half of it kept more struts but left one of the user's four knobs; the
# whole of it removes about a third of the strut length of his part, the struts that
# ran just under the skin. The user chose the whole (entry 175).
ZONE_FRACTION = 1.0


def nearest_wall_points(points: np.ndarray, body: BodyField, pattern: SurfacePattern):
    """For points near the surface: the nearest point of a cell wall on the surface,
    and the outward surface normal there."""
    _, on_surface, normal = body.surface.closest(points, k=8)
    for _ in range(WALL_STEPS):
        distance, index = pattern.tree.query(on_surface, k=2, workers=kd_workers())
        first, second = pattern.seeds[index[:, 0]], pattern.seeds[index[:, 1]]
        across = second - first
        gap = np.linalg.norm(across, axis=1)
        to_wall = (distance[:, 1] ** 2 - distance[:, 0] ** 2) / (2.0 * gap)
        # Step onto the plane half-way between the two nearest seeds, then back onto the surface.
        moved = on_surface + across * (to_wall / gap)[:, None]
        _, on_surface, normal = body.surface.closest(moved, k=8)
    return on_surface, normal


def anchor_points(points: np.ndarray, body: BodyField, pattern: SurfacePattern,
                  skin_depth) -> np.ndarray:
    """Point on the nearest cell wall, ANCHOR_DEPTH of the skin depth below the surface:
    where a strut that reaches the skin ends (in wall or rib material)."""
    return _anchor_on_wall(nearest_wall_points(points, body, pattern)[0], body, pattern,
                           skin_depth)


def _anchor_on_wall(wall: np.ndarray, body: BodyField, pattern: SurfacePattern,
                    skin_depth) -> np.ndarray:
    """The anchor below a point `wall` on a wall of the surface: ANCHOR_DEPTH of the skin
    depth there (under a rib, so the skin's own depth) along the inward normal."""
    _, on_surface, normal = body.surface.closest(wall, k=8)
    anchor = on_surface - normal * (ANCHOR_DEPTH * skin_depth(on_surface))[:, None]
    # Going inwards along the normal can leave the wall plane near edges of the part:
    # put the anchor itself back on the plane between its two nearest seeds.
    distance, index = pattern.tree.query(anchor, k=2, workers=kd_workers())
    across = pattern.seeds[index[:, 1]] - pattern.seeds[index[:, 0]]
    gap = np.linalg.norm(across, axis=1)
    to_wall = (distance[:, 1] ** 2 - distance[:, 0] ** 2) / (2.0 * gap)
    return anchor + across * (to_wall / gap)[:, None]


def drop_overlapping(inner: np.ndarray, anchor: np.ndarray, spacing: float) -> np.ndarray:
    """Indices (ascending) of the re-aimed struts to keep: of those sharing an inner end,
    the shortest first, then each one whose anchor is at least `spacing` from every
    anchor kept so far. Ties go to the lower index, so the result is deterministic."""
    if spacing <= 0 or len(inner) < 2:
        return np.arange(len(inner))
    _, node = np.unique(inner, axis=0, return_inverse=True)
    length = np.linalg.norm(anchor - inner, axis=1)
    order = np.lexsort((np.arange(len(inner)), length, node))  # by node, then length
    keep = np.zeros(len(inner), dtype=bool)
    start = 0
    while start < len(order):
        stop = start
        while stop < len(order) and node[order[stop]] == node[order[start]]:
            stop += 1
        kept: list[int] = []
        for i in order[start:stop].tolist():
            if all(np.linalg.norm(anchor[i] - anchor[j]) >= spacing for j in kept):
                kept.append(i)
        keep[kept] = True
        start = stop
    return np.flatnonzero(keep)


def attach_edges_to_skin(edges: np.ndarray, body: BodyField, pattern: SurfacePattern,
                         skin_depth, strut_radius: float = 0.0, skin_value=None,
                         zone: float = 0.0) -> tuple[np.ndarray, int]:
    """Return (edges, number re-aimed).

    `skin_depth(points)` gives the skin depth at points. Struts wholly below the skin
    are kept; struts that cross into the skin are re-aimed at a wall; pieces that lie
    entirely in or beyond the skin are dropped (they have no inner end to hang on).
    With `skin_value(points)` (the skin's field, negative in material) and `zone`, the
    skin counts as `zone` deeper under an opening (where the skin half-way through its
    depth straight above has no material): a node there would show through the hole.
    With `strut_radius` > 0, re-aimed struts from one node that would lie on top of
    each other are kept once (`drop_overlapping`), anchors of different nodes close
    together are joined, and each strut takes the wall it reaches least in view.
    """
    if len(edges) == 0:
        return edges, 0

    def is_inner(points: np.ndarray) -> np.ndarray:
        depth, face = -body.sample(points), skin_depth(points)
        inner = depth > face
        if skin_value is None or zone <= 0:
            return inner
        unsure = np.flatnonzero(inner & (depth <= face + zone))
        if len(unsure):
            inner[unsure] = ~_under_opening(points[unsure], body, skin_depth, skin_value)
        return inner

    a, b = edges[:, 0], edges[:, 1]
    below_a, below_b = is_inner(a), is_inner(b)
    inner_only = below_a & below_b
    crossing = below_a ^ below_b
    inner = np.where(below_a[:, None], a, b)[crossing]
    outer = np.where(below_a[:, None], b, a)[crossing]
    if len(inner) == 0:
        return edges[inner_only], 0
    entry = _entry_points(inner, outer, is_inner, body.grid.h)
    anchor = _best_anchors(inner, entry, outer, body, pattern, skin_depth, skin_value,
                           strut_radius)
    spacing = SAME_ANCHOR_DIAMETERS * 2.0 * strut_radius
    kept = drop_overlapping(inner, anchor, spacing)
    inner, anchor = inner[kept], anchor[kept]
    seen = None
    if skin_value is not None and strut_radius > 0:
        def seen(start, end):
            return visible_lengths(start, end, body, skin_depth, skin_value, strut_radius)
    anchor = _join_anchors(inner, anchor, spacing, seen)
    attached = np.stack([inner, anchor], axis=1)
    # A strut from a node to an anchor it was joined onto twice is kept once.
    _, first = np.unique(np.round(attached.reshape(len(attached), -1), 5), axis=0,
                         return_index=True)
    attached = attached[np.sort(first)]
    return np.concatenate([edges[inner_only], attached]), len(attached)


# A strut end counts as inside the skin down to this far below the skin's inner face, in
# voxels: anchors on a skin thinned to its floor (thin_core) lie on the inner face itself.
FREE_END_VOXELS = 0.1


def drop_free_ends(edges: np.ndarray, body: BodyField, skin_depth) -> tuple[np.ndarray, int]:
    """Return (edges, number dropped): struts at a node that has no other strut and lies
    more than FREE_END_VOXELS below the skin's inner face (`skin_depth(points)`, the local
    depth), repeated until none is left, so a chain hanging from the skin goes back to the
    nearest joint. Such an end has nothing else on it and shows as a round knob in an
    opening. Where it was the leg a node above stood on (the self-supporting pass counts
    an end within a strut radius below the inner face as resting on the skin), the caller
    makes the struts self-supporting again. Depth is measured with the blurred distance
    (BodyField.sample_inner), with which the skin's inner face is drawn."""
    if len(edges) == 0:
        return edges, 0
    nodes, index = np.unique(np.round(edges.reshape(-1, 3), 5), axis=0, return_inverse=True)
    pair = index.reshape(-1, 2)
    # The blurred distance, as the skin's inner face is drawn with it (BodyField.inner):
    # with the exact one, nodes in skin material near convex edges counted as below it.
    free = -body.sample_inner(nodes) > skin_depth(nodes) + FREE_END_VOXELS * body.grid.h
    gone = np.zeros(len(pair), dtype=bool)
    while True:
        valence = np.bincount(pair[~gone].reshape(-1), minlength=len(nodes))
        end = free & (valence == 1)
        cut = ~gone & (end[pair[:, 0]] | end[pair[:, 1]])
        if not cut.any():
            return edges[~gone], int(gone.sum())
        gone |= cut


def _under_opening(points, body, skin_depth, skin_value) -> np.ndarray:
    """True where the skin half-way through its depth straight above has no material."""
    _, on_surface, normal = body.surface.closest(points, k=8)
    return skin_value(on_surface - normal * (0.5 * skin_depth(on_surface))[:, None]) > 0.0


def _entry_points(inner, outer, is_inner, h: float) -> np.ndarray:
    """Where each strut first leaves the inner region, going out from its inner end:
    sampled every half voxel first, then bisected between the last inner sample and the
    first one outside, so that a strut passing under a rib on its way (inner again for a
    moment) does not move the crossing past the first opening it meets."""
    length = np.linalg.norm(outer - inner, axis=1)
    steps = np.maximum(np.ceil(length / (0.5 * h)).astype(int), 1)
    low, high = np.zeros(len(inner)), np.ones(len(inner))
    found = np.zeros(len(inner), dtype=bool)
    for k in range(1, int(steps.max()) + 1):
        open_ = np.flatnonzero(~found & (k <= steps))
        if len(open_) == 0:
            break
        t = k / steps[open_]
        out = ~is_inner(inner[open_] + (outer[open_] - inner[open_]) * t[:, None])
        hit = open_[out]
        high[hit] = t[out]
        low[hit] = (k - 1) / steps[hit]
        found[hit] = True
    for _ in range(BISECTION_STEPS):
        middle = 0.5 * (low + high)
        point = inner + (outer - inner) * middle[:, None]
        stay = is_inner(point)
        low, high = np.where(stay, middle, low), np.where(stay, high, middle)
    return inner + (outer - inner) * low[:, None]


def _wall_candidates(points: np.ndarray, body: BodyField, pattern: SurfacePattern):
    """For points near the surface: points on the walls between the nearest cell and
    each of its next WALL_CANDIDATES neighbours (on the surface), as (count, n, 3), with
    a mask of those that really are on a wall (not inside a third cell)."""
    _, on_surface, _ = body.surface.closest(points, k=8)
    _, index = pattern.tree.query(on_surface, k=WALL_CANDIDATES + 1, workers=kd_workers())
    own = pattern.seeds[index[:, 0]]
    walls, valid = [], []
    for j in range(1, WALL_CANDIDATES + 1):
        other = pattern.seeds[index[:, j]]
        across = other - own
        gap = np.linalg.norm(across, axis=1)
        p = on_surface
        for _ in range(WALL_STEPS):
            to_wall = (np.sum((p - own) * across, axis=1) / gap) - 0.5 * gap
            _, p, _ = body.surface.closest(p - across * (to_wall / gap)[:, None], k=8)
        distance, nearest = pattern.tree.query(p, k=2, workers=kd_workers())
        pair = np.sort(nearest, axis=1)
        mine = np.sort(np.stack([index[:, 0], index[:, j]], axis=1), axis=1)
        walls.append(p)
        valid.append(np.all(pair == mine, axis=1) | (j == 1))
    return np.stack(walls), np.stack(valid)


def _straight_anchors(entry, outer, body, skin_depth, skin_value, strut_radius: float):
    """Where each strut, kept on its own line, reaches ANCHOR_DEPTH of the skin depth,
    and whether that point lies at least half a strut radius inside skin material (a
    rib or wall the strut already runs into, with no need to turn)."""
    def depth_left(points):
        return -body.sample(points) - ANCHOR_DEPTH * skin_depth(points)

    low, high = np.zeros(len(entry)), np.ones(len(entry))
    for _ in range(BISECTION_STEPS + 4):
        middle = 0.5 * (low + high)
        deeper = depth_left(entry + (outer - entry) * middle[:, None]) > 0.0
        low, high = np.where(deeper, middle, low), np.where(deeper, high, middle)
    point = entry + (outer - entry) * low[:, None]
    reached = depth_left(entry + (outer - entry) * high[:, None]) <= 0.0
    return point, reached & (skin_value(point) < -0.5 * strut_radius)


def _best_anchors(inner, entry, outer, body, pattern, skin_depth, skin_value,
                  strut_radius: float) -> np.ndarray:
    """Anchor of each re-aimed strut: on the wall nearest to its entry point, or, with
    `skin_value`, the candidate it reaches with the least length in view
    (`visible_length`): the walls of `_wall_candidates`, and its own line where that
    runs into skin material (`_straight_anchors`). The nearest wall wins a tie."""
    if skin_value is None or strut_radius <= 0:
        return anchor_points(entry, body, pattern, skin_depth)
    walls, valid = _wall_candidates(entry, body, pattern)
    candidates = np.stack([_anchor_on_wall(w, body, pattern, skin_depth) for w in walls])
    straight, straight_ok = _straight_anchors(entry, outer, body, skin_depth, skin_value,
                                              strut_radius)
    candidates = np.concatenate([candidates, straight[None]])
    valid = np.concatenate([valid, straight_ok[None]])
    # All (candidate, strut) pairs in one batch; invalid ones never win.
    pair = np.argwhere(valid)
    seen = np.full(valid.shape, np.inf)
    seen[pair[:, 0], pair[:, 1]] = visible_lengths(
        inner[pair[:, 1]], candidates[pair[:, 0], pair[:, 1]], body, skin_depth, skin_value,
        strut_radius)
    choice = np.argmin(seen, axis=0)  # the first (the nearest wall) on a tie
    return candidates[choice, np.arange(len(inner))]


def _join_anchors(inner: np.ndarray, anchor: np.ndarray, spacing: float,
                  seen=None) -> np.ndarray:
    """Each anchor within `spacing` of an anchor before it in the list that kept its own
    place is moved onto the nearest of those (the earlier one on a tie): struts of
    different nodes then meet at one point of the wall instead of side by side. With
    `seen(starts, ends)` (the lengths in view), a move that would bring more of the strut
    into view is not made: joining must not undo the choice of the wall."""
    if spacing <= 0 or len(anchor) < 2:
        return anchor
    out = anchor.copy()
    stays = np.ones(len(anchor), dtype=bool)
    tree = cKDTree(anchor)
    close = [sorted(j for j in tree.query_ball_point(anchor[i], spacing) if j < i)
             for i in range(len(anchor))]
    if seen is not None:  # every possible move measured at once, with the struts as they are
        pairs = [(i, j) for i in range(len(anchor)) for j in close[i]]
        own = seen(inner, anchor)
        moved = dict(zip(pairs, seen(inner[[i for i, _ in pairs]], anchor[[j for _, j in pairs]])
                         if pairs else []))
    for i in range(len(anchor)):
        near = [j for j in close[i] if stays[j]]
        if near:
            j = min(near, key=lambda j: (float(np.linalg.norm(anchor[j] - anchor[i])), j))
            if seen is not None and moved[(i, j)] > own[i]:
                continue
            out[i], stays[i] = anchor[j], False
    return out


def visible_length(start, end, body, skin_depth, skin_value, strut_radius: float) -> float:
    """Length of a strut (away from its ends: within a strut radius of an end it lies in
    whatever it ends on) that runs under an opening less than a strut radius below the
    skin's inner face, sampled every strut radius: the part seen through the holes."""
    return float(visible_lengths(np.asarray(start)[None], np.asarray(end)[None], body,
                                 skin_depth, skin_value, strut_radius)[0])


def visible_lengths(starts, ends, body, skin_depth, skin_value, strut_radius: float) -> np.ndarray:
    """`visible_length` of many struts at once: their samples go through the surface
    queries in one batch (a query per strut took most of a preview's time). Each strut's
    samples and sum are formed exactly as for one strut, so the values do not change."""
    out = np.zeros(len(starts))
    ids, pieces, owner, counts, lengths = [], [], [], [], []
    for i in range(len(starts)):
        length = float(np.linalg.norm(ends[i] - starts[i]))
        if length <= 2.0 * strut_radius:
            continue
        count = max(3, int(np.ceil(length / strut_radius)) + 1)
        t = np.linspace(strut_radius / length, 1.0 - strut_radius / length, count)
        pieces.append(starts[i] + (ends[i] - starts[i]) * t[:, None])
        owner.append(np.full(count, i))
        ids.append(i)
        counts.append(count)
        lengths.append(length)
    if not pieces:
        return out
    points, owner = np.concatenate(pieces), np.concatenate(owner)
    depth = -body.surface.signed_distance(points, k=6)
    shallow = depth < skin_depth(points) + strut_radius
    seen = np.zeros(len(points), dtype=bool)
    if shallow.any():
        seen[shallow] = _under_opening(points[shallow], body, skin_depth, skin_value)
    number = np.bincount(owner[seen], minlength=len(starts))
    for i, count, length in zip(ids, counts, lengths):
        out[i] = float(number[i]) * (length - 2.0 * strut_radius) / (count - 1)
    return out
