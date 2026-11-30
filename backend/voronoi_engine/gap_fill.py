"""Closing gaps in the material that are too narrow for the voxel grid.

Where two pieces of material nearly touch (an edge strip and the next rib, the narrow
tip of an opening, two struts passing close by) the space between them can be narrower
than about two voxels. The grid cannot draw such a slot: it comes out as a torn, ragged
seam that no smoothing can repair. The slot is closed instead.

On the final grid, a node is in a gap when it is empty but the material one node away
on both opposite sides, along an axis or a face diagonal, is solid (a gap under two
voxels). How deep in a
gap it is follows the field values continuously (see narrow_gaps), is blurred into a
smooth field `g`, and a filler shape where `g` is above THRESHOLD is joined to the
material with a blend of one voxel: it covers the gap and nothing beside it, so the
material next to a gap does not swell. `g` is stored on the grid and interpolated, so
the voxel construction and the exact field (smoothing) use the same values.
"""

from __future__ import annotations

import numpy as np
from scipy import ndimage

from .grid import slabs

BLUR_VOXELS = 1.0  # Gaussian sigma that turns the filled nodes into a smooth field
THRESHOLD = 0.3  # the filler covers the nodes where the blurred gap field exceeds this


# Directions in which a gap is looked for: the axes and the face diagonals.
DIRECTIONS = [(1, 0, 0), (0, 1, 0), (0, 0, 1),
              (1, 1, 0), (1, -1, 0), (1, 0, 1), (1, 0, -1), (0, 1, 1), (0, 1, -1)]


FADE = 0.05  # the filler fades in over g from 0 to this (no step where g starts)


def narrow_gaps(field: np.ndarray, inside: np.ndarray, h: float) -> np.ndarray | None:
    """Smooth gap field `g` on the grid (float32, 0..1), or None if there is no gap.
    `inside`: nodes inside the part (gaps outside it are not filled).

    A node is in a gap when it is empty but the material on both opposite sides of it,
    one node away along one of DIRECTIONS, is solid (a gap under two voxels). How much:
    the node's own value minus the larger of the two values beside it, in voxels (0 next
    to a flat surface, about 1 in the middle of a one-voxel slot). The measure follows
    the field continuously, so the filler has no staircase where a gap runs at a slant
    through the grid (a yes/no gap mask had one, and its blur made the filler ripple).
    Looking two nodes away also caught gaps up to 3 mm, whose filler formed whole
    surfaces and made them lumpy.

    Worked out slab by slab (grid.slabs, one node of overlap): the shifted copies and
    masks are a slab each instead of several full grids."""
    voxel = np.float32(h)
    gapness = np.zeros(field.shape, dtype=np.float32)
    found = False
    n = field.shape[0]
    for s in slabs(field.shape):
        lo, hi = max(s.start - 1, 0), min(s.stop + 1, n)
        # The slab with one node around it; beyond the grid counts as empty.
        block = np.pad(field[lo:hi], ((1 - (s.start - lo), 1 - (hi - s.stop)), (1, 1), (1, 1)),
                       constant_values=np.inf)
        shape = (s.stop - s.start,) + field.shape[1:]
        close = np.full(shape, np.inf, dtype=field.dtype)
        for direction in DIRECTIONS:
            back = tuple(-c for c in direction)
            np.minimum(close, np.maximum(_shifted(block, direction, shape),
                                         _shifted(block, back, shape)), out=close)
        material = block < 0
        # Only nodes that share a face with material: a gap seen only across a diagonal
        # can make a filler speck that touches nothing (a loose fragment).
        touching = _shifted(material, (0, 0, 0), shape).copy()
        for axis in range(3):
            for sign in (-1, 1):
                offset = [0, 0, 0]
                offset[axis] = sign
                touching |= _shifted(material, offset, shape)
        own = field[s]
        candidate = (own >= 0) & inside[s] & touching & (close < 0)
        if candidate.any():
            found = True
            gapness[s][candidate] = np.clip(
                (np.minimum(own[candidate], voxel) - close[candidate]) / voxel, 0.0, 1.0)
    if not found:
        return None
    return ndimage.gaussian_filter(gapness, BLUR_VOXELS, mode="constant", output=gapness)


def _shifted(padded: np.ndarray, offset, shape) -> np.ndarray:
    """The block (padded by one node on every side) shifted by `offset` nodes, cut to `shape`."""
    return padded[tuple(slice(1 + o, 1 + o + n) for o, n in zip(offset, shape))]


def apply(field: np.ndarray, gaps: np.ndarray | None, h: float) -> np.ndarray:
    """The field with the narrow gaps filled, changed in place (on the grid, or at points
    with `gaps` already sampled there).

    Only where g > 0: where g is 0 the filler would be one voxel above zero and still
    lower the field's empty-side values below two voxels (+0.5 voxel became 0.44), which
    shifted surfaces near any gap's zero level slightly. The filler fades in over g from
    0 to FADE, so it starts without a step."""
    if gaps is None:
        return field
    from .strut_field import smooth_min

    for s in (slabs(field.shape) if field.ndim == 3 else (slice(None),)):
        g_all = gaps[s]
        where = g_all > 0
        if not where.any():
            continue
        value, g = field[s][where], g_all[where]
        filler = (np.float32(h / THRESHOLD) * (np.float32(THRESHOLD) - g)).astype(field.dtype)
        filled = smooth_min(value, filler, h)
        fade = np.minimum(g / np.float32(FADE), 1.0).astype(field.dtype)
        field[s][where] = value + fade * (filled - value)
    return field


def sample(gaps: np.ndarray | None, grid, points: np.ndarray):
    if gaps is None:
        return None
    return ndimage.map_coordinates(gaps, grid.to_index(points).T, order=1, mode="nearest")
