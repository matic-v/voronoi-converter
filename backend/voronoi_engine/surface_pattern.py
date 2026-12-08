"""Voronoi pattern on the skin: surface seeds and the Worley-type fields built from them.

For a point x with nearest seed s1 and another seed sj, the distance from x to the
wall between their two cells (the bisector plane) is

    e_j = (|x - sj|^2 - |x - s1|^2) / (2 |s1 - sj|)

Near the middle of a wall this equals (F2 - F1) / 2 of the classic Worley field, but
unlike F2 - F1 it is a true distance, so ribs get a constant width.

In a wall thinner than about a cell but thicker than both skins, the seeds on the far
face are often nearer than those on a point's own face; their cell walls then cut
through the wall and show on this face as extra ribs, plates and tiny cells (a flat
diamond with a pinhole, a rib that fans out, entry 178). There the seeds are lifted off
the surface along their face normal (`face_lift`): the walls between seeds of one face
stay where they were, and the far face's seeds lose, so each face gets its own pattern.
"""

from __future__ import annotations

import numpy as np
from scipy.spatial import cKDTree

from .lattice import dart_throw
from .parallel import kd_workers, run_chunks

CANDIDATES_PER_SEED = 8.0
NEIGHBOURS = 6  # nearest seed + 5 others: enough around any cell corner
FACE_LIFT_CELLS = 0.75  # full lift of a thick wall's seeds, in median seed spacings
FACE_RAMP_MM = 1.5  # lift grows over this much half-wall beyond the skin depth
CHUNK = 400_000


def surface_seeds(tri: np.ndarray, spacing: float, rng: np.random.Generator, scale=None,
                  scale_range: tuple[float, float] = (1.0, 1.0)) -> np.ndarray:
    """Poisson-disk points on the surface (straight-line distance >= local spacing).

    `scale(points)` multiplies the spacing locally (grading); `scale_range` is its (min, max).
    """
    cross = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    area = 0.5 * np.linalg.norm(cross, axis=1)
    cumulative = np.cumsum(area)
    total = float(cumulative[-1])
    smallest = spacing * scale_range[0]
    per_round = int(np.clip(CANDIDATES_PER_SEED * total / smallest**2, 1_000, 2_000_000))

    def candidates() -> np.ndarray:
        face = np.searchsorted(cumulative, rng.random(per_round) * total)
        face = np.minimum(face, len(tri) - 1)
        r1, r2 = np.sqrt(rng.random(per_round)), rng.random(per_round)
        a, b, c = tri[face, 0], tri[face, 1], tri[face, 2]
        points = a * (1 - r1)[:, None] + b * (r1 * (1 - r2))[:, None] + c * (r1 * r2)[:, None]
        if scale is not None:
            # Fewer candidates where cells are larger: density follows 1 / spacing^2.
            points = points[rng.random(per_round) < scale(points) ** -2.0 * scale_range[0] ** 2.0]
        return points

    return dart_throw(candidates, spacing, scale)


def face_lift(seeds: np.ndarray, normal: np.ndarray, body, free_depth: float) -> np.ndarray:
    """How far (mm) to move each seed outwards along its face normal.

    Moving every seed of a flat face by the same amount along its normal leaves every
    wall between them where it was, so the face keeps its pattern; but the seeds move
    that much further from the face on the other side of the wall. In a wall thinner
    than about a cell those far-face seeds were often nearer than the point's own ones.
    Lifted, they lose, and the two patterns meet near the middle of the wall instead.

    Only where that middle lies below the skin (half the wall thicker than free_depth,
    over FACE_RAMP_MM) - where both skins meet, as in thin walls, one shared pattern
    keeps the holes going straight through. And only where the far face is near enough
    to matter (half the wall under half a cell, fading out by a whole cell), so bulky
    parts are left as they were. The wall is measured along the inward normal, to where
    it leaves the part (the sign of the distance grid).
    """
    spacing = float(np.median(cKDTree(seeds).query(seeds, k=2)[0][:, 1]))
    step = 0.5 * body.grid.h
    taus = np.arange(step, 2.0 * spacing + step, step)
    ray = seeds[:, None, :] - normal[:, None, :] * taus[None, :, None]
    inside = body.sample(ray.reshape(-1, 3)).reshape(len(seeds), -1) < 0.0
    inside = np.logical_and.accumulate(inside, axis=1)  # up to where the ray leaves
    half = 0.5 * step * (1 + inside.sum(axis=1))
    up = np.clip((half - free_depth) / FACE_RAMP_MM, 0.0, 1.0)
    down = np.clip((spacing - half) / (0.5 * spacing), 0.0, 1.0)
    return FACE_LIFT_CELLS * spacing * up * down


class SurfacePattern:
    def __init__(self, seeds: np.ndarray, body=None, free_depth: float = 0.0):
        """With `body` (a BodyField) the seeds of thick walls are lifted off the surface
        (see `face_lift`) so that each face of such a wall gets its own pattern; without
        it the seeds are used where they are. `free_depth` (mm) is the skin depth."""
        self.on_surface = seeds
        if body is not None and len(seeds) > NEIGHBOURS:
            normal = body.surface.closest(seeds, k=6)[2]
            seeds = seeds + normal * face_lift(seeds, normal, body, free_depth)[:, None]
        self.seeds = seeds
        self.tree = cKDTree(seeds)
        self.k = min(NEIGHBOURS, len(seeds))

    def wall_distance(self, points: np.ndarray, rounding, inset: float = 0.0) -> np.ndarray:
        """Distance to the nearest cell wall, with cell corners rounded by `rounding`
        (one value, or one per point).

        With `inset` (0..1) every wall is first moved towards the cell's seed by that
        fraction of the way, i.e. the value is measured from the cell scaled about its
        seed by (1 - inset). Positive inside the (scaled) cell, negative outside.
        """
        out = np.empty(len(points))

        def work(start: int, stop: int) -> None:
            block = points[start:stop]
            distance, index = self.tree.query(block, k=self.k, workers=kd_workers())
            own = self.seeds[index[:, 0]]
            walls = np.empty((len(block), self.k - 1))
            for j in range(1, self.k):
                gap = np.linalg.norm(self.seeds[index[:, j]] - own, axis=1)
                wall = (distance[:, j] ** 2 - distance[:, 0] ** 2) / (2.0 * gap)
                walls[:, j - 1] = wall - inset * 0.5 * gap
            walls.sort(axis=1)
            # Smooth minimum folded from the nearest wall: rounds the cell corners.
            value = walls[:, 0].copy()
            r = rounding[start:stop] if np.ndim(rounding) else rounding
            if np.max(r) > 0:
                r = np.maximum(r, 1e-9)
                for j in range(1, self.k - 1):
                    weight = np.clip(r - (walls[:, j] - value), 0.0, None) / r
                    value -= weight * weight * (r / 4.0)
            out[start:stop] = value
        run_chunks(work, len(points), CHUNK)
        return out


STEEP_WALL_NZ = 0.9  # surfaces flatter than this (|normal z| above it) get no pointed tops


def prepare_pointed_tops(pattern: SurfacePattern, surface_normals: np.ndarray) -> None:
    """Store, per seed, the outward normal of the surface there and the distance to the
    nearest other seed (needed by pointed_tops)."""
    pattern.normal = surface_normals
    distance, _ = pattern.tree.query(pattern.seeds, k=2)
    pattern.neighbour = distance[:, 1]


def pointed_tops(pattern: SurfacePattern, points: np.ndarray, opening: np.ndarray,
                 inradius: np.ndarray, overhang_deg: float) -> np.ndarray:
    """Give every opening (hole or gap between ribs) on a steep wall a pointed top.

    `opening` is positive inside the opening. Above each cell's seed, two lines at the
    flattest printable angle (90 - overhang_deg from horizontal) meet in a point; they
    touch the circle of radius `inradius[seed]` round the seed (a teardrop shape), so
    the opening keeps its size but has no flat ceiling. Returns the new opening field.
    """
    _, seed = pattern.tree.query(points, k=1, workers=kd_workers())
    n = pattern.normal[seed]
    up = np.array([0.0, 0.0, 1.0])
    v_dir = up - n[:, 2:3] * n  # "up" within the wall
    v_len = np.linalg.norm(v_dir, axis=1)
    steep = (np.abs(n[:, 2]) <= STEEP_WALL_NZ) & (v_len > 1e-9)
    v_dir = v_dir / np.maximum(v_len, 1e-12)[:, None]
    u_dir = np.cross(n, v_dir)  # horizontal within the wall
    rel = points - pattern.seeds[seed]
    u = np.einsum("ij,ij->i", rel, u_dir)
    v = np.einsum("ij,ij->i", rel, v_dir)
    beta = np.radians(90.0 - overhang_deg)  # roof angle from horizontal
    apex = inradius[seed] / np.cos(beta)
    roof = (apex - v - np.abs(u) * np.tan(beta)) * np.cos(beta)  # positive below the roof
    return np.where(steep, np.minimum(opening, roof), opening)
