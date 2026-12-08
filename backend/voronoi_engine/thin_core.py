"""Filling gaps between the skins on the two sides of a thin wall.

The skin is the material between the part's surface and its inward offset by the skin
depth. Where the part is only a little thicker than twice the skin depth, the skins of
the two sides leave a gap in the middle that is narrower than the voxel grid can draw:
marching cubes turns it into a torn, ragged rim (seen through every opening of the
pattern). Gaps narrower than about two voxels are closed instead: the skin there is
made deeper until it meets the skin of the other side.

For each grid node near the skin's inner face, the material is followed inward (against
the gradient of the distance field) until the path leaves the part on the other side:
half that wall thickness is `H`. (The largest depth along the path would not do: next to
a convex edge of the part it is the distance to the other face, which is small although
the part is thick there.) With a gap of
`gap = H - depth` on each side of the middle, gaps up to 2 voxels are closed (the skins
overlap by a voxel), gaps from 2.5 voxels on are left, and in between the gap opens
steeply, so the closed and open parts meet without a step and the thin tip of the
closing gap is as short as possible. The extra depth is stored on the grid and
interpolated, so the voxel construction and the exact field (smoothing) use the same
values.

In an open skin (perforated, rib lattice) the gap shows through the openings, so where
the skin may be made shallower (`max_thinning`) a gap is opened instead: the extra depth
is then negative, just enough to leave OPEN_VOXELS. Walls whose skins overlap (gap <= 0)
stay closed; from there the opening ramps up over half a voxel of gap, like the closing
above. The opening is blurred rather than spread with the maximum filter and fades out
next to closed nodes (see `extra_depth`).
"""

from __future__ import annotations

import numpy as np
from scipy import ndimage

from .parallel import run_chunks

CLOSE_VOXELS = 2.0  # gaps up to this many voxels (on each side of the middle) are closed
OPEN_VOXELS = 2.5  # gaps from this many voxels on are left as they are
FILL_VOXELS = OPEN_VOXELS + 1.0  # the most the skin is made deeper
SPREAD_VOXELS = 2  # the extra depth also applies this many grid nodes around
OPEN_BLUR_VOXELS = 1.0  # Gaussian sigma of the opening depth (smooth inner face in the gap)
OPEN_EASE_VOXELS = 2  # nodes this close to a closed one do not open; blurred, the opening
# then grows over about 4 voxels from a closed node (factor 0.05, 0.30, 0.70, 0.95 at 1-4
# voxels, full from 5)


def extra_depth(body, depth, margin: float, max_thinning=None) -> np.ndarray | None:
    """Extra skin depth per grid node (float32 grid), or None where nothing changes.
    `depth` is a number or a grid of skin depths; `margin` is how far beyond the inner
    face the skin is still evaluated (rounding).

    With `max_thinning` (a number or a grid: how much shallower the skin may be made)
    narrow gaps are opened instead of closed where that is enough: the value is then
    negative, the skin is made shallower until the gap is OPEN_VOXELS voxels wide. Gaps
    that would need more, and walls whose skins meet, are closed as before."""
    d, grid, h = body.sdf, body.grid, body.grid.h
    fill = OPEN_VOXELS * h
    depth_grid = np.broadcast_to(np.asarray(depth, dtype=np.float32), d.shape)
    near = (d < -(depth_grid - margin - h)) & (d > -(depth_grid + fill + margin + h))
    index = np.nonzero(near)
    if len(index[0]) == 0:
        return None
    thinning_grid = None if max_thinning is None else np.broadcast_to(
        np.asarray(max_thinning, dtype=np.float32), d.shape)
    half = _half_thickness(body, index, depth_grid[index].astype(np.float64) + fill)
    closing, thinning = _change(half, depth_grid[index], None if thinning_grid is None
                                else thinning_grid[index], h)
    if not ((closing > 0).any() or (thinning > 0).any()):
        return None
    # A point a little closer to a side face than to the wall's faces looks along the wall
    # and misses it, leaving a strip of gap along the wall's side; spreading the change
    # by SPREAD_VOXELS closes (or opens) that strip. Thick parts have nothing to spread.
    # The spread must not deepen the skin more than its own wall allows: a node whose ray
    # finds the far side gets at most what a closed gap there would get (the middle of the
    # wall plus the one-voxel overlap; this never lowers a node's own value). Without this
    # cap, extra depth spread from a thicker wall nearby into a wall whose skins already
    # meet widened the kept-edge member's band (its depth includes the extra depth) into
    # the openings in blocks of the filter's size: torn, stepped patches next to kept-edge
    # strips on the user's part (hase). Every inside node the spread reaches is measured,
    # also those outside the band above. Nodes outside the part matter too, because the
    # extra depth is interpolated (sample_extra) at the surface: each gets the smallest cap
    # of the inside nodes around it.
    # Opening is not spread with the maximum filter (its plateaus showed as terraces on
    # the opened inner face) but only blurred (OPEN_BLUR_VOXELS): the skin's inner
    # face is where it shows, in the opened gap, and the measured wall thickness varies
    # from node to node by a fraction of a voxel (the ray is marched in half voxels); so
    # unblurred it left single nodes of material in the gap and a rough face. It is
    # capped by how much the skin may be made shallower, and to nothing at nodes whose own
    # gap is closed or whose skins meet (the walls entry 172 is about).
    inside = d < 0
    out = None
    for values, kind in ((closing, "close"), (thinning, "open")):
        if not (values > 0).any():
            continue
        grid_values = np.zeros(d.shape, dtype=np.float32)
        grid_values[index] = values
        if kind == "open":
            # Averaged over the measured nodes only (normalised blur): the nodes outside the
            # band were not measured and must not pull the opening towards nothing.
            measured = np.zeros(d.shape, dtype=np.float32)
            measured[index] = 1.0
            weight = ndimage.gaussian_filter(measured, OPEN_BLUR_VOXELS, truncate=2.0)
            spread = ndimage.gaussian_filter(grid_values, OPEN_BLUR_VOXELS, truncate=2.0)
            np.divide(spread, weight, out=spread, where=weight > 1e-3)
            spread[weight <= 1e-3] = 0.0
            del measured, weight
        else:
            spread = ndimage.maximum_filter(grid_values, size=2 * SPREAD_VOXELS + 1)
        del grid_values
        reached = (spread > 0) & inside
        reached[index] = False
        more = np.nonzero(reached)
        del reached
        cap = np.full(d.shape, np.inf, dtype=np.float32)
        shut = np.zeros(d.shape, dtype=bool) if kind == "open" else None
        for idx, hv in ((index, half), (more, None)):
            if len(idx[0]) == 0:
                continue
            if hv is None:
                hv = _half_thickness(body, idx, depth_grid[idx].astype(np.float64) + fill)
            if kind == "close":
                cap[idx] = np.where(np.isfinite(hv), np.clip(hv + h - depth_grid[idx], 0.0, None),
                                    np.inf)
            else:
                _, own_open = _change(hv, depth_grid[idx], thinning_grid[idx], h)
                gap = np.where(np.isfinite(hv), hv - depth_grid[idx], np.inf)
                closed = (own_open == 0) & (gap < OPEN_VOXELS * h)  # closed, or skins meet
                cap[idx] = np.where(closed, 0.0, thinning_grid[idx])
                shut[tuple(i[closed] for i in idx)] = True
        del more
        if kind == "open":  # never more than the skin may be made shallower
            np.minimum(cap, np.where(inside, np.inf, thinning_grid), out=cap)
        outside_cap = ndimage.minimum_filter(np.where(inside, cap, np.float32(np.inf)), size=3)
        cap = np.where(inside, cap, outside_cap)
        del outside_cap
        np.minimum(spread, cap, out=spread)
        if kind == "open":
            # Ease the opening to nothing over a few voxels before a closed wall instead of
            # cutting it off at the last node: the cut left a staircase in the inner face
            # (the exact shape itself, meshed at 0.12 mm, had the steps).
            if out is not None:  # where the closing reaches (spread), nothing opens either
                shut |= out > 0
            near_shut = ndimage.binary_dilation(shut, iterations=OPEN_EASE_VOXELS)
            ease = ndimage.gaussian_filter(near_shut.astype(np.float32), OPEN_BLUR_VOXELS,
                                           truncate=OPEN_EASE_VOXELS / OPEN_BLUR_VOXELS)
            spread *= np.clip(1.0 - ease, 0.0, 1.0)
            del near_shut, ease, shut
            np.negative(spread, out=spread, where=spread > 0)  # (no -0 where nothing opens)
        if out is None:
            out = spread
        else:  # where the two spreads overlap, closing wins: no narrow gap is left between
            out = np.where(out > 0, out, spread)
        del spread, cap
    return out if out is not None and (out != 0).any() else None


def _change(half: np.ndarray, depth: np.ndarray, max_thinning, h: float):
    """(closing, thinning) at nodes with half wall thickness `half` (inf: not thin) and
    skin depth `depth`: how much deeper the skin is made to close the gap in the middle,
    or how much shallower to open it (only with `max_thinning`, and never more)."""
    thin = np.isfinite(half)
    gap = np.where(thin, half - depth, 0.0)
    # Half-width of the gap that is left: overlapping by a voxel (closed) up to CLOSE
    # voxels, the full gap from OPEN voxels on, steeply in between so that the narrow tip
    # of a closing gap covers as little of the part as possible.
    close, open_ = CLOSE_VOXELS * h, OPEN_VOXELS * h
    left = np.clip(-h + (gap - close) * (open_ + h) / (open_ - close), -h, gap)
    if max_thinning is not None:
        # Opened instead where the skin may be made shallow enough to leave OPEN voxels:
        # fully from a gap of `opens` on, and below it steeply back to closed over half a
        # voxel of gap, as the closing ramp above (CLOSE to OPEN voxels). With an allowance
        # of 2 voxels or more `opens` is half a voxel: walls whose skins overlap (gap <= 0,
        # entry 172) stay closed (left = -h); a gap between h/7 and 3h/7 is left at
        # 0 to 2 voxels on each side, the narrow state the closing avoids (the change
        # passes zero at h/6; the closing ramp has the same strip, and gap_fill fills its
        # narrowest part in the final); from half a voxel on the gap is fully opened.
        opens = np.maximum(open_ - max_thinning, 0.5 * h)
        ramp = np.clip(-h + (gap - (opens - 0.5 * h)) * (open_ + h) / (0.5 * h), -h, open_)
        use = thin & (max_thinning > 0) & (gap > opens - 0.5 * h) & (gap < open_)
        left = np.where(use, ramp, left)
    change = np.where(thin, gap - left, 0.0)
    if max_thinning is not None:  # the ramp may ask a little more: never past the limit
        change = np.maximum(change, -np.clip(max_thinning, 0.0, None))
    return (np.clip(change, 0.0, None).astype(np.float32),
            np.clip(-change, 0.0, None).astype(np.float32))


def _half_thickness(body, index, limit: np.ndarray) -> np.ndarray:
    """Half the wall thickness at the nodes `index`: the material is followed inward
    (against the gradient of the distance) until the path leaves the part on the other
    side; inf where that is further than 2 * `limit` (no thin wall)."""
    d, grid, h = body.sdf, body.grid, body.grid.h
    half = np.full(len(index[0]), np.inf)
    if len(half) == 0:
        return half
    start = grid.points(index)
    d0 = d[index].astype(np.float64)
    step = 0.5 * h

    def work(lo: int, hi: int) -> None:
        p = start[lo:hi]
        # Inward direction: against the gradient of the distance field.
        gradient = np.stack([body.sample(p + 0.5 * h * e) - body.sample(p - 0.5 * h * e)
                             for e in np.eye(3)], axis=1)
        inward = -gradient / np.maximum(np.linalg.norm(gradient, axis=1), 1e-12)[:, None]
        behind = np.maximum(-d0[lo:hi], 0.0)  # how far the surface behind the point is
        # The ray can stop once the wall would be thicker than 2 * limit.
        travel = np.maximum(2.0 * limit[lo:hi] - behind, 0.0) + step
        out = np.full(hi - lo, np.inf)
        previous = d0[lo:hi].copy()
        active = np.arange(hi - lo)
        t = step
        while len(active):
            value = body.sample(p[active] + inward[active] * t)
            left = value >= 0  # out through the far side: the wall's thickness is known
            if left.any():
                i = active[left]
                was = previous[i]
                fraction = np.clip(-was / np.maximum(value[left] - was, 1e-12), 0.0, 1.0)
                out[i] = behind[i] + t - step + fraction * step
            previous[active] = value
            active = active[~left & (t + step <= travel[active])]
            t += step
        half[lo:hi] = 0.5 * out

    run_chunks(work, len(d0), 100_000)
    return half


def sample_extra(extra: np.ndarray | None, grid, points: np.ndarray) -> np.ndarray | float:
    """The extra depth at world points (trilinear, as the grid is sampled elsewhere)."""
    if extra is None:
        return 0.0
    return ndimage.map_coordinates(extra, grid.to_index(points).T, order=1, mode="nearest")
