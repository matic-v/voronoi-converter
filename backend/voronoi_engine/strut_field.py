"""Distance field of round beams (capsules) along a set of segments.

Values are (distance to the beam axis - beam radius), combined across beams with a
smooth minimum so that joints are filleted by the blend radius.
"""

from __future__ import annotations

import numpy as np
from scipy import ndimage
from scipy.spatial import cKDTree

from .grid import Grid
from .progress import Job
from .parallel import kd_workers, run_chunks

# Points per evaluation chunk. The evaluator holds about 16 (up to 128) candidates per
# point in float64 and int64 arrays, a few hundred bytes per point; with one chunk per
# core, 250,000 points per chunk made this the largest memory peak of a run.
CHUNK = 20_000
FIRST_K = 16
MAX_K = 128


def smooth_min(a: np.ndarray, b: np.ndarray, k: float) -> np.ndarray:
    """Polynomial smooth minimum; the blend reaches about `k` from a sharp joint.
    `k` is a number, or an array with one radius per point (0 = sharp there)."""
    if np.ndim(k) == 0:
        if k <= 0:
            return np.minimum(a, b)
        weight = np.clip(k - np.abs(a - b), 0.0, None) / k
        return np.minimum(a, b) - weight * weight * (k / 4.0)
    k = np.asarray(k, dtype=np.result_type(a, b))
    safe = np.maximum(k, 1e-12)
    weight = np.clip(k - np.abs(a - b), 0.0, None) / safe
    return np.minimum(a, b) - weight * weight * (k / 4.0)


def smooth_max(a: np.ndarray, b: np.ndarray, k: float) -> np.ndarray:
    """Smooth maximum (rounded intersection). Never below max(a, b), so it only ever
    removes material: an edge rounded with it stays inside the sharp version."""
    return -smooth_min(-a, -b, k)


def sample_segments(segments: np.ndarray, spacing: float):
    """Centres of equal pieces no longer than `spacing`. Returns (points, segment index)."""
    p, d = segments[:, 0], segments[:, 1] - segments[:, 0]
    count = np.maximum(1, np.ceil(np.linalg.norm(d, axis=1) / spacing)).astype(np.int64)
    index = np.repeat(np.arange(len(segments)), count)
    start = np.cumsum(count) - count
    t = (np.arange(len(index)) - np.repeat(start, count) + 0.5) / count[index]
    return p[index] + d[index] * t[:, None], index


def segment_distance(points: np.ndarray, a: np.ndarray, b: np.ndarray):
    """Returns (distance to the segment, position 0..1 of the closest point along it)."""
    ab = b - a
    ap = points - a
    t = np.einsum("ij,ij->i", ap, ab) / np.maximum(np.einsum("ij,ij->i", ab, ab), 1e-300)
    t = np.clip(t, 0.0, 1.0)
    offset = ap - ab * t[:, None]
    return np.sqrt(np.einsum("ij,ij->i", offset, offset)), t


class StrutEvaluator:
    """Evaluates the smooth union of capsules at arbitrary points."""

    def __init__(self, segments: np.ndarray, radius: np.ndarray, blend: float, reach: float,
                 min_spacing: float):
        self.a, self.b = segments[:, 0], segments[:, 1]
        # Radius at the two ends of each beam; it varies linearly in between.
        radius = np.asarray(radius, dtype=np.float64)
        if radius.ndim == 1:
            radius = np.stack([radius, radius], axis=1)
        self.radius_a, self.radius_b = radius[:, 0], radius[:, 1]
        self.radius_max = float(radius.max()) if radius.size else 0.0
        self.blend = blend
        self.reach = reach
        # Blending several beams at a joint lowers the value below what any single beam
        # gives, so a beam can matter a little beyond `reach`: up to one blend radius.
        self.influence = reach + blend
        # Coarse samples are only used to find which beams are near a point.
        self.spacing = max(0.75 * reach, min_spacing)
        points, self.sample_segment = sample_segments(segments, self.spacing)
        self.tree = cKDTree(points)
        self.sample_count = len(points)

    def near(self, points: np.ndarray) -> np.ndarray:
        """True where a beam may be within reach (elsewhere the field is just "far")."""
        limit = float(np.hypot(self.influence, 0.5 * self.spacing))
        distance, _ = self.tree.query(points, k=1, distance_upper_bound=limit, workers=kd_workers())
        return np.isfinite(distance)

    def __call__(self, points: np.ndarray, k: int = FIRST_K) -> np.ndarray:
        k = min(k, self.sample_count)
        distance, nearest = self.tree.query(points, k=k, workers=kd_workers())
        distance = distance.reshape(len(points), k)
        candidates = np.sort(self.sample_segment[nearest.reshape(len(points), k)], axis=1)
        fresh = np.ones(candidates.shape, dtype=bool)  # first occurrence of each beam in a row
        fresh[:, 1:] = candidates[:, 1:] != candidates[:, :-1]
        row, column = np.nonzero(fresh)
        beam = candidates[row, column]
        values = np.full(candidates.shape, np.inf)
        distance_to_axis, along = segment_distance(points[row], self.a[beam], self.b[beam])
        values[row, column] = distance_to_axis - (
            self.radius_a[beam] + (self.radius_b[beam] - self.radius_a[beam]) * along)
        values.sort(axis=1)

        # Folding from the smallest value makes the smooth minimum independent of beam order.
        result = values[:, 0].copy()
        if self.blend > 0:
            for j in range(1, k):
                gap = values[:, j] - result
                if not (gap < self.blend).any():
                    break
                weight = np.clip(self.blend - gap, 0.0, None) / self.blend
                result -= weight * weight * (self.blend / 4.0)

        # If even the furthest of the k samples is within range, beams may have been missed.
        # Only beams whose value is below result + blend can change the result, and such a
        # beam has a sample within (axis distance + half a spacing) of the point. The result
        # from fewer beams is never too small, so this bound is safe. (Without it, points
        # along a long chain of short beams, whose samples are all close, took the slow path.)
        relevant = np.clip(result + self.blend + self.radius_max, 0.0, None) + 0.5 * self.spacing
        limit = np.minimum(np.hypot(self.influence, 0.5 * self.spacing), relevant)
        crowded = distance[:, -1] <= limit
        if crowded.any() and k < min(MAX_K, self.sample_count):
            result[crowded] = self(points[crowded], k * 2)
        return result


def strut_margin(blend: float, h: float) -> float:
    """Value used where no beam is near. Values are needed up to one voxel above zero
    (for interpolation) and up to the blend radius (for the smooth union with the skin)."""
    return max(blend, h)


def make_evaluator(segments: np.ndarray, radius: np.ndarray, blend: float, h: float,
                   margin: float | None = None) -> StrutEvaluator | None:
    """Evaluator of the beams, or None when there are none (no struts left after fitting
    them to the skin): the field is then "far" everywhere."""
    if len(segments) == 0:
        return None
    reach = float(np.max(radius)) + (strut_margin(blend, h) if margin is None else margin)
    return StrutEvaluator(segments, radius, blend, reach, min_spacing=h)


def strut_field(grid: Grid, body_sdf: np.ndarray, segments: np.ndarray, radius: np.ndarray,
                blend: float, job: Job | None = None,
                evaluator: StrutEvaluator | None = None,
                margin: float | None = None) -> np.ndarray:
    """Field on the grid, negative inside the beams. Only nodes in or next to the body
    and near a beam are evaluated; the rest hold a positive constant."""
    job = job or Job()
    h = grid.h
    # Values are needed up to one voxel above zero (for interpolation) and up to the
    # blend radius (for the smooth union with the skin).
    margin = strut_margin(blend, h) if margin is None else margin
    field = np.full(grid.shape, np.float32(margin), dtype=np.float32)
    if len(segments) == 0:  # no beams (radius is empty too): "far" everywhere
        return field
    reach = float(radius.max()) + margin

    nodes = _nodes_near(grid, body_sdf, segments, reach + blend + h)
    job.report(0.2, "Building struts")

    evaluate = evaluator or StrutEvaluator(segments, radius, blend, reach, min_spacing=h)
    total = len(nodes)
    values = np.empty(total, dtype=np.float32)
    def work(start: int, stop: int) -> None:
        block = np.unravel_index(nodes[start:stop], grid.shape)
        values[start:stop] = evaluate(grid.points(block))

    run_chunks(work, total, CHUNK,
               done=lambda stop: job.report(0.2 + 0.8 * stop / total, "Building struts"))
    field.reshape(-1)[nodes] = np.minimum(values, np.float32(margin))
    return field


COARSE = 2  # grid nodes per coarse cell (each axis) for the first, rough search


def _nodes_near(grid: Grid, body_sdf: np.ndarray, segments: np.ndarray,
                limit: float) -> np.ndarray:
    """Flat indices of the nodes in or next to the body (sdf below one voxel) that lie
    within `limit` of a voxel holding a point of a beam axis.

    The same nodes as a distance transform of those voxels over the whole grid would
    give, with less memory: that transform holds about 30 bytes per grid node (its
    feature transform and float64 distances), more than any other step. Here it runs on
    a grid COARSE times coarser, which finds a superset of the nodes (a node and the
    voxel near it are each at most half a coarse cell's diagonal from their cells'
    centres), and the exact distance to the voxels is then checked for those nodes only."""
    h = grid.h
    shape = np.asarray(grid.shape)
    fine, _ = sample_segments(segments, 0.9 * h)
    index = np.rint(grid.to_index(fine)).astype(np.int64)
    index = np.unique(index[((index >= 0) & (index < shape)).all(axis=1)], axis=0)
    if len(index) == 0:
        return np.zeros(0, dtype=np.int64)
    coarse_shape = tuple(int(v) for v in -(-shape // COARSE))
    occupied = np.zeros(coarse_shape, dtype=bool)
    occupied[tuple((index // COARSE).T)] = True
    # Coarse cell centres are at most sqrt(3)/2 * (COARSE - 1) voxels from their nodes.
    slack = np.sqrt(3.0) * (COARSE - 1) * h
    close = ndimage.distance_transform_edt(~occupied) * (COARSE * h) <= limit + slack
    del occupied
    for axis in range(3):
        close = np.repeat(close, COARSE, axis=axis)
    close = close[:shape[0], :shape[1], :shape[2]]
    candidates = np.flatnonzero(close & (body_sdf < h))
    del close
    # Exact check, as the distance transform measures it: Euclidean distance in voxels
    # between node and voxel indices, times the voxel size.
    tree = cKDTree(index.astype(np.float64))
    keep = np.zeros(len(candidates), dtype=bool)

    def work(start: int, stop: int) -> None:
        at = np.column_stack(np.unravel_index(candidates[start:stop], grid.shape)).astype(np.float64)
        distance, _ = tree.query(at, k=1, workers=kd_workers())
        keep[start:stop] = distance * h <= limit

    run_chunks(work, len(candidates), CHUNK)
    return candidates[keep]
