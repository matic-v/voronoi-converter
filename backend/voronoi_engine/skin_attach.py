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
opening. Its struts are cut half-way into the skin, but the node and the round backs
of its struts stay in view through the hole as a knob (the user circled four on one
part). `snap_shallow_nodes` moves such a node, with all its struts, onto the nearest
wall or rib at the anchor depth, where its struts merge with the skin material like a
re-aimed strut. Only nodes within a strut radius plus the blend radius of the inner
face are moved: deeper ones are not seen as knobs, and moving them would rebuild the
lattice. The edge list changes, so the grid and the exact field still share it.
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
# Re-aimed struts from one node whose anchors are closer than this many strut
# diameters overlap along their whole length: one of them is kept.
SAME_ANCHOR_DIAMETERS = 1.0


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
    wall, normal = nearest_wall_points(points, body, pattern)
    anchor = wall - normal * (ANCHOR_DEPTH * skin_depth(wall))[:, None]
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
                         skin_depth, strut_radius: float = 0.0) -> tuple[np.ndarray, int]:
    """Return (edges, number re-aimed).

    `skin_depth(points)` gives the skin depth at points. Struts wholly below the skin
    are kept; struts that cross into the skin are re-aimed at a wall; pieces that lie
    entirely in or beyond the skin are dropped (they have no inner end to hang on).
    With `strut_radius` > 0, re-aimed struts from one node that would lie on top of
    each other are kept once (`drop_overlapping`).
    """
    if len(edges) == 0:
        return edges, 0
    a, b = edges[:, 0], edges[:, 1]
    below_a = body.sample(a) < -skin_depth(a)
    below_b = body.sample(b) < -skin_depth(b)
    inner_only = below_a & below_b
    crossing = below_a ^ below_b
    inner = np.where(below_a[:, None], a, b)[crossing]
    outer = np.where(below_a[:, None], b, a)[crossing]
    if len(inner) == 0:
        return edges[inner_only], 0

    # Where the strut passes the inner face of the skin (bisection along the strut).
    low, high = np.zeros(len(inner)), np.ones(len(inner))
    for _ in range(BISECTION_STEPS):
        middle = 0.5 * (low + high)
        point = inner + (outer - inner) * middle[:, None]
        below = body.sample(point) < -skin_depth(point)
        low, high = np.where(below, middle, low), np.where(below, high, middle)
    entry = inner + (outer - inner) * low[:, None]

    anchor = anchor_points(entry, body, pattern, skin_depth)
    kept = drop_overlapping(inner, anchor, SAME_ANCHOR_DIAMETERS * 2.0 * strut_radius)
    attached = np.stack([inner[kept], anchor[kept]], axis=1)
    return np.concatenate([edges[inner_only], attached]), len(attached)


def snap_shallow_nodes(edges: np.ndarray, body: BodyField, pattern: SurfacePattern,
                       skin_depth, skin_value, reach: float,
                       strut_radius: float = 0.0) -> tuple[np.ndarray, int]:
    """Return (edges, number of nodes moved).

    A node with two or more struts that lies less than `reach` (strut radius plus blend
    radius) below the skin's inner face, under an opening, is moved onto the nearest
    wall or rib at the anchor depth (`anchor_points`); all its struts go with it.
    `skin_value(points)` is the skin's field (negative in material): the node is under an
    opening when the skin half-way through its depth straight above it has no material.

    Moved nodes closer than a strut radius (`_merge_distance`) would leave struts too
    short to see but not too short for the joint fillet, which every extra beam makes
    fuller, so: shallow nodes joined by such a short strut move together as one node (to
    the anchor point of the shallowest), a moved node lands on any node already within
    that distance (the nearest), and a strut the move made that short is closed up. A
    move is undone when a strut between two moved nodes would then run further under an
    opening, less than a strut radius below the inner face, than before, where it shows
    in the hole as a bar (`_visible_struts`).
    """
    if len(edges) == 0 or reach <= 0:
        return edges, 0
    nodes, index, count = np.unique(np.round(edges.reshape(-1, 3), 5), axis=0,
                                    return_inverse=True, return_counts=True)
    index = index.reshape(-1)
    pair = index.reshape(-1, 2)
    depth = -body.surface.signed_distance(nodes, k=6)
    face = skin_depth(nodes)
    candidate = np.flatnonzero((count >= 2) & (depth > face) & (depth < face + reach))
    if len(candidate) == 0:
        return edges, 0
    _, on_surface, normal = body.surface.closest(nodes[candidate], k=8)
    above = on_surface - normal * (0.5 * face[candidate])[:, None]
    move = candidate[skin_value(above) > 0.0]
    if len(move) == 0:
        return edges, 0
    merge = _merge_distance(strut_radius)
    groups = _short_strut_groups(nodes, pair, move, merge)
    undone = np.zeros(len(groups), dtype=bool)
    while True:
        target = _join_short(nodes, _place_groups(nodes, depth, groups, undone, body,
                                                  pattern, skin_depth, merge), pair, merge)
        bad = _visible_struts(nodes, depth, target, pair, groups, undone, body, skin_depth,
                              skin_value, strut_radius)
        if not bad.any():
            break
        undone |= bad
    moved = np.flatnonzero(np.any(target != nodes, axis=1))
    rep = _representative(target)
    ends = edges.reshape(-1, 3).copy()
    changed = np.isin(index, moved)
    ends[changed] = target[index[changed]]
    # Nodes merged into one are one node: a strut between them is dropped, and struts
    # that became copies of each other are kept once (the first in the list). Ends that
    # do not move keep their coordinates exactly.
    joined = np.sort(rep[pair], axis=1)
    _, first = np.unique(joined, axis=0, return_index=True)
    first = np.sort(first)
    first = first[joined[first, 0] != joined[first, 1]]
    count_moved = int(sum(len(g) for g, u in zip(groups, undone) if not u))
    return ends.reshape(-1, 2, 3)[first], count_moved


def _merge_distance(strut_radius: float) -> float:
    """Nodes closer than this (one strut radius: closer struts lie mostly inside each
    other) are one node once moved; a micrometre without a strut radius."""
    return max(strut_radius, 1e-3)


def _short_strut_groups(nodes, pair, move, merge: float) -> list[np.ndarray]:
    """The nodes to move, grouped: nodes joined by a strut shorter than `merge` are one
    group (connected components, each sorted; groups ordered by their first node)."""
    parent = {int(i): int(i) for i in move}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    length = np.linalg.norm(nodes[pair[:, 1]] - nodes[pair[:, 0]], axis=1)
    for a, b in pair[length < merge].tolist():
        if a in parent and b in parent:
            ra, rb = root(a), root(b)
            if ra != rb:
                parent[max(ra, rb)] = min(ra, rb)
    members: dict[int, list[int]] = {}
    for i in sorted(parent):
        members.setdefault(root(i), []).append(i)
    return [np.array(members[k]) for k in sorted(members)]


def _place_groups(nodes, depth, groups, undone, body, pattern, skin_depth,
                  merge: float) -> np.ndarray:
    """New position of every node: each group that is not undone moves to the anchor
    point of its shallowest node (the one seen through the opening), or onto the nearest
    node already within `merge` of that point (unmoved nodes and groups placed before
    it); ties go to the lower node."""
    target = nodes.copy()
    live = [g for g, u in zip(groups, undone) if not u]
    if not live:
        return target
    shallowest = np.array([nodes[g[np.argmin(depth[g])]] for g in live])
    goal = anchor_points(shallowest, body, pattern, skin_depth)
    moving = np.zeros(len(nodes), dtype=bool)
    for g in live:
        moving[g] = True
    fixed = np.flatnonzero(~moving)
    tree = cKDTree(nodes[fixed]) if len(fixed) else None
    placed: list[np.ndarray] = []
    for g, p in zip(live, goal):
        best, best_d = p, merge
        if tree is not None:
            for j in sorted(tree.query_ball_point(p, merge)):
                d = float(np.linalg.norm(nodes[fixed[j]] - p))
                if d < best_d:
                    best, best_d = nodes[fixed[j]], d
        for q in placed:
            d = float(np.linalg.norm(q - p))
            if d < best_d:
                best, best_d = q, d
        target[g] = best
        placed.append(np.asarray(best))
    return target


def _join_short(nodes, target, pair, merge: float) -> np.ndarray:
    """A strut the move made shorter than `merge` (a moved node landing next to a
    neighbour of the node it merged with) is closed up: its other end goes to the moved
    one, the first such strut in the list first, until none is left."""
    before = np.linalg.norm(nodes[pair[:, 1]] - nodes[pair[:, 0]], axis=1)
    while True:
        after = np.linalg.norm(target[pair[:, 1]] - target[pair[:, 0]], axis=1)
        short = np.flatnonzero((after > 0) & (after < merge) & (after < before - 1e-9))
        if len(short) == 0:
            return target
        a, b = pair[short[0]]
        # The end that moved (or moved more) stays; the other one joins it.
        if np.linalg.norm(target[a] - nodes[a]) >= np.linalg.norm(target[b] - nodes[b]):
            keep, go = a, b
        else:
            keep, go = b, a
        target[_placed_at(target, target[go])] = target[keep]


def _placed_at(target: np.ndarray, point: np.ndarray) -> np.ndarray:
    """Mask of the nodes placed exactly at `point` (they are one node)."""
    return np.all(target == point, axis=1)


def _representative(target: np.ndarray) -> np.ndarray:
    """One id per distinct position (nodes placed on one spot share it)."""
    _, rep = np.unique(target, axis=0, return_inverse=True)
    return rep.reshape(-1)


def _visible_struts(nodes, depth, target, pair, groups, undone, body, skin_depth,
                    skin_value, strut_radius: float) -> np.ndarray:
    """Per group: True if its move is to be undone, because a strut between two moved
    nodes runs further under an opening, less than a strut radius below the skin's inner
    face, than it did before the move (by more than a strut radius): two ends of a
    compact joint going to two different walls make a bar across the hole. Of the two
    groups, the deeper one is marked; the strut is checked again in the next round only
    if both ends still move. A strut from a moved node to an unmoved one leaves the wall
    as a re-aimed strut does."""
    group_of = np.full(len(target), -1)
    for k, (g, u) in enumerate(zip(groups, undone)):
        if not u:
            group_of[g] = k
    both = (group_of[pair[:, 0]] >= 0) & (group_of[pair[:, 1]] >= 0) \
        & (group_of[pair[:, 0]] != group_of[pair[:, 1]])
    bad = np.zeros(len(groups), dtype=bool)
    if not both.any() or strut_radius <= 0:
        return bad

    def seen(p, q):
        return _visible_length(p, q, body, skin_depth, skin_value, strut_radius)

    for a, b in pair[both].tolist():
        ga, gb = group_of[a], group_of[b]
        if bad[ga] or bad[gb]:
            continue  # one of them goes back already; checked again in the next round
        if seen(target[a], target[b]) <= seen(nodes[a], nodes[b]) + strut_radius:
            continue
        # Undo one end only, the deeper one: the shallower knob is the one seen most
        # (the later group on a tie). The strut then leaves a wall like a re-aimed one.
        da, db = depth[groups[ga]].min(), depth[groups[gb]].min()
        bad[gb if (db > da or (db == da and gb > ga)) else ga] = True
    return bad


def _visible_length(start, end, body, skin_depth, skin_value, strut_radius: float) -> float:
    """Length of a strut (away from its ends: within a strut radius of an end it lies in
    whatever it ends on) that runs under an opening less than a strut radius below the
    skin's inner face, sampled every strut radius."""
    length = float(np.linalg.norm(end - start))
    if length <= 2.0 * strut_radius:
        return 0.0
    count = max(3, int(np.ceil(length / strut_radius)) + 1)
    t = np.linspace(strut_radius / length, 1.0 - strut_radius / length, count)
    points = start + (end - start) * t[:, None]
    depth = -body.surface.signed_distance(points, k=6)
    face = skin_depth(points)
    _, on_surface, normal = body.surface.closest(points, k=8)
    above = on_surface - normal * (0.5 * face)[:, None]
    seen = (depth < face + strut_radius) & (skin_value(above) > 0.0)
    return float(seen.sum()) * (length - 2.0 * strut_radius) / (count - 1)
