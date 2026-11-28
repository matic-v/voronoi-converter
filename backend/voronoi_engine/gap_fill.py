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

BLUR_VOXELS = 1.0  # Gaussian sigma that turns the filled nodes into a smooth field
THRESHOLD = 0.3  # the filler covers the nodes where the blurred gap field exceeds this


# Directions in which a gap is looked for: the axes and the face diagonals.
DIRECTIONS = [(1, 0, 0), (0, 1, 0), (0, 0, 1),
              (1, 1, 0), (1, -1, 0), (1, 0, 1), (1, 0, -1), (0, 1, 1), (0, 1, -1)]


def _shifted(padded: np.ndarray, offset, pad: int, shape) -> np.ndarray:
    """The padded grid shifted by `offset` nodes, cut back to `shape`."""
    return padded[tuple(slice(pad + o, pad + o + n) for o, n in zip(offset, shape))]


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
    surfaces and made them lumpy."""
    material = field < 0
    pad = 1
    padded = np.pad(field, pad, constant_values=np.inf)
    close = np.full(field.shape, np.inf, dtype=field.dtype)
    for direction in DIRECTIONS:
        for k in (1,):
            step = tuple(k * c for c in direction)
            back = tuple(-k * c for c in direction)
            close = np.minimum(close, np.maximum(_shifted(padded, step, pad, field.shape),
                                                 _shifted(padded, back, pad, field.shape)))
    del padded
    # Only nodes that share a face with material: a gap seen only across a diagonal can
    # make a filler speck that touches nothing (a loose fragment).
    candidate = ~material & inside & ndimage.binary_dilation(material) & (close < 0)
    if not candidate.any():
        return None
    voxel = np.float32(h)
    gapness = np.zeros(field.shape, dtype=np.float32)
    gapness[candidate] = np.clip((np.minimum(field[candidate], voxel) - close[candidate]) / voxel,
                                 0.0, 1.0)
    return ndimage.gaussian_filter(gapness, BLUR_VOXELS, mode="constant")


def apply(field: np.ndarray, gaps: np.ndarray | None, h: float) -> np.ndarray:
    """The field with the narrow gaps filled (on the grid, or at points with `gaps`
    already sampled there)."""
    if gaps is None:
        return field
    from .strut_field import smooth_min

    filler = (np.float32(h / THRESHOLD) * (np.float32(THRESHOLD) - gaps)).astype(field.dtype)
    return smooth_min(field, filler, h)


def sample(gaps: np.ndarray | None, grid, points: np.ndarray):
    if gaps is None:
        return None
    return ndimage.map_coordinates(gaps, grid.to_index(points).T, order=1, mode="nearest")
