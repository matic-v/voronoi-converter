"""Direct tests of field parts that the pipeline tests only cover indirectly: the blurred
inner faces, closing thin walls, narrow gaps, kept-edge distances, the beam search on
the grid, flipping bridging edges and the drop rule of self-supporting struts. Small
grids only, so the file runs in seconds."""

from __future__ import annotations

import numpy as np
import pytest
import trimesh
from scipy import ndimage

from voronoi_engine import gap_fill, test_models
from voronoi_engine.body_field import BodyField
from voronoi_engine.edge_members import edge_distance
from voronoi_engine.grid import Grid
from voronoi_engine.meshing import _flip_bridging_edges
from voronoi_engine.strut_field import _nodes_near, make_evaluator, sample_segments, strut_field
from voronoi_engine.supports import _drop
from voronoi_engine.surface import SurfaceIndex
from voronoi_engine.generate import max_thinning
from voronoi_engine.settings import Settings
from voronoi_engine.thin_core import FILL_VOXELS, OPEN_VOXELS, _change, extra_depth, sample_extra


def body_of(mesh: trimesh.Trimesh, h: float, depth: float = 0.0) -> BodyField:
    lo, hi = mesh.bounds
    body = BodyField(np.asarray(mesh.vertices), np.asarray(mesh.faces), Grid.for_bounds(lo, hi, h))
    if depth:
        body.ensure_depth(depth)
    return body


def box(x: float, y: float, z: float) -> trimesh.Trimesh:
    mesh = trimesh.creation.box(extents=(x, y, z))
    mesh.apply_translation((0.0, 0.0, z / 2.0))
    return mesh


def nodes_where(body: BodyField, mask: np.ndarray):
    index = np.nonzero(mask)
    return index, body.grid.points(index)


# --- BodyField.inner ------------------------------------------------------------------

def test_inner_rounds_the_fold_at_a_convex_edge_and_is_exact_on_a_face() -> None:
    body = body_of(box(30, 30, 30), 0.5, depth=5.0)
    p = body.grid.points(tuple(np.indices(body.grid.shape).reshape(3, -1)))
    exact = body.sdf.reshape(-1)
    inner = body.inner.reshape(-1)
    x, y, z = p.T
    middle = np.abs(y) < 5
    # 2.5 mm below both faces of the edge x = 15, z = 30 (on its bisector): the fold.
    fold = middle & (np.abs(x - 12.5) < 0.3) & (np.abs(z - 27.5) < 0.3)
    # 2.5 mm below the top face, far from every edge: flat.
    flat = middle & (np.abs(x) < 5) & (np.abs(z - 27.5) < 0.3)
    assert fold.sum() > 10 and flat.sum() > 10
    assert (inner[fold] - exact[fold]).min() > 0.1  # rounded: counts as less deep
    assert np.abs(inner[flat] - exact[flat]).max() < 1e-3


def test_inner_is_never_deeper_than_the_exact_distance_at_an_inside_corner() -> None:
    """At the bracket's inside corner (x = -42, z = 8) the distance is the distance to the
    corner line, a concave cone whose blur lies below it: the inner face moved outward."""
    mesh = test_models.bracket()
    body = body_of(mesh, 0.5, depth=4.0)
    p = body.grid.points(tuple(np.indices(body.grid.shape).reshape(3, -1)))
    r = np.hypot(p[:, 0] + 42.0, p[:, 2] - 8.0)
    corner = (p[:, 0] < -42.0) & (p[:, 2] < 8.0) & (r > 1.0) & (r < 3.5) & (np.abs(p[:, 1]) < 15)
    assert corner.sum() > 100
    exact = SurfaceIndex(mesh.vertices, mesh.faces, spacing=0.2).signed_distance(p[corner])
    inner = body.inner.reshape(-1)[corner]
    assert inner.min() < -3.0
    assert (inner - exact).min() > -1e-4  # never deeper (it was up to 0.19 mm deeper)
    # Close to the corner line it is the exact distance; further out (r over 3 mm) it
    # nears the fold between the corner and the upright's far face, which is rounded.
    close = r[corner] < 2.5
    assert np.abs(inner - exact)[close].max() < 1e-4


# --- thin_core.extra_depth --------------------------------------------------------------

DEPTH, H = 2.0, 0.5


def extra_for(mesh: trimesh.Trimesh):
    body = body_of(mesh, H, depth=DEPTH + 2 * H + FILL_VOXELS * H)
    return body, extra_depth(body, DEPTH, 2 * H)


def test_extra_depth_closes_a_thin_plate() -> None:
    # 5 mm plate, 2 mm skins: a 1 mm gap in the middle (2 voxels), to be closed.
    body, extra = extra_for(box(40, 40, 5))
    assert extra is not None
    _, p = nodes_where(body, np.ones(body.grid.shape, dtype=bool))
    centre = (np.abs(p[:, 0]) < 10) & (np.abs(p[:, 1]) < 10) & (np.abs(p[:, 2] - 2.5) < 0.6)
    depth = DEPTH + extra.reshape(-1)[centre]
    below = -body.sdf.reshape(-1)[centre]
    assert centre.sum() > 50
    assert (depth >= below).all()  # every node of the middle is in a skin


def test_extra_depth_leaves_a_thick_plate_and_its_convex_edges_alone() -> None:
    # 12 mm plate: 4 mm between the skins; its edges are convex, the depth there is
    # the distance to the other face but the plate is thick.
    _, extra = extra_for(box(30, 30, 12))
    assert extra is None or extra.max() == 0.0


def test_extra_depth_does_not_spread_into_a_wall_whose_skins_already_meet() -> None:
    # A plate 5 mm thick for x > 0 (a 1 mm gap between the 2 mm skins: closed) and 3 mm
    # for x < 0 (the skins overlap). Spreading the closing depth over the step used to make
    # the skin of the 3 mm part up to 3 mm deep, through to its other face: on the user's
    # part (hase) that widened the kept-edge strips into the openings in blocks (torn patches).
    profile = np.array([(-20.0, 0.0), (20.0, 0.0), (20.0, 5.0), (0.0, 5.0), (0.0, 3.0), (-20.0, 3.0)])
    body, extra = extra_for(test_models._place(test_models._extrude_profile_xz(profile, 30.0)))
    assert extra is not None
    _, p = nodes_where(body, np.ones(body.grid.shape, dtype=bool))
    e = extra.reshape(-1)
    inside = body.sdf.reshape(-1) < 0
    x0 = 0.0  # the step (the part is placed centred in x)
    # Away from the plate's side faces (|y| < 10, x within 12 mm of the step): next to a
    # side face the path runs along the plate and finds no far side.
    middle = inside & (np.abs(p[:, 1]) < 10.0)
    thick = middle & (p[:, 0] > x0 + 2.0) & (p[:, 0] < x0 + 12.0)
    thin = middle & (p[:, 0] < x0 - 0.3) & (p[:, 0] > x0 - 12.0)
    assert e[thick].max() > 0.5  # the 5 mm part is still closed
    # In the 3 mm part, at most the depth a closed gap gets: half the wall plus a voxel.
    assert e[thin].max() <= 1.5 + H - DEPTH + 1e-6
    # Also where the field is used, on both faces of the 3 mm part next to the step: the
    # extra depth is interpolated there from nodes inside and outside the part (outside
    # nodes used to keep the spread value: up to 0.41 mm on the top face and 0.64 mm on
    # the bottom). 0.02 mm of slack: the inside nodes next to the step measure a half
    # thickness of about 1.53 mm (their path leans towards the step), cap 0.03 mm.
    x, y = np.meshgrid(np.linspace(-3.0, -0.3, 28), np.linspace(-5.0, 5.0, 11))
    for z in (0.0, 0.05, 2.95, 3.0):
        faces = np.column_stack([x.ravel(), y.ravel(), np.full(x.size, z)])
        assert sample_extra(extra, body.grid, faces).max() <= 1.5 + H - DEPTH + 0.02


def test_an_open_skin_opens_a_narrow_gap_instead_of_closing_it() -> None:
    # 5 mm plate, 2 mm skins: the 0.5 mm half-gap (1 voxel) is too narrow to draw. With
    # the skin allowed to be 0.8 mm shallower it is opened to OPEN_VOXELS instead.
    body = body_of(box(40, 40, 5), H, depth=DEPTH + 2 * H + FILL_VOXELS * H)
    extra = extra_depth(body, DEPTH, 2 * H, max_thinning=0.8)
    _, p = nodes_where(body, np.ones(body.grid.shape, dtype=bool))
    middle = (np.abs(p[:, 0]) < 10) & (np.abs(p[:, 1]) < 10) & (body.sdf.reshape(-1) < 0)
    e = extra.reshape(-1)[middle]
    assert e.min() == pytest.approx(-0.75, abs=1e-6) and e.max() <= 0.0  # 1.25 mm skins
    left = 2.5 - (DEPTH + e.min())  # half of the gap that is left
    assert left >= OPEN_VOXELS * H - 1e-6
    # Where the skins' inner faces now lie (the exact field interpolates it there): the same.
    x, y = np.meshgrid(np.linspace(-5.0, 5.0, 11), np.linspace(-5.0, 5.0, 11))
    for z in (1.25, 3.75):
        faces = np.column_stack([x.ravel(), y.ravel(), np.full(x.size, z)])
        assert sample_extra(extra, body.grid, faces) == pytest.approx(-0.75, abs=1e-6)
    # Too little room to open it (0.2 mm allowed, 0.75 needed): closed as before, and
    # never more than 0.2 mm shallower anywhere (along the plate's edges, where the paths
    # run along the plate and find no far side, the blurred opening may reach a little).
    small = extra_depth(body, DEPTH, 2 * H, max_thinning=0.2)
    closed = extra_depth(body, DEPTH, 2 * H)
    assert np.array_equal(small.reshape(-1)[middle], closed.reshape(-1)[middle])
    assert small.min() >= -0.2 - 1e-6


def test_an_open_skin_keeps_closing_where_the_skins_meet() -> None:
    # The stepped plate of the test above: 5 mm for x > 0 (now opened), 3 mm for x < 0
    # (the skins overlap). The opening must not spread into the 3 mm part: there the skin
    # stays as it is without opening.
    profile = np.array([(-20.0, 0.0), (20.0, 0.0), (20.0, 5.0), (0.0, 5.0), (0.0, 3.0), (-20.0, 3.0)])
    body, closed = extra_for(test_models._place(test_models._extrude_profile_xz(profile, 30.0)))
    opened = extra_depth(body, DEPTH, 2 * H, max_thinning=0.8)
    _, p = nodes_where(body, np.ones(body.grid.shape, dtype=bool))
    middle = (body.sdf.reshape(-1) < 0) & (np.abs(p[:, 1]) < 10.0)
    thick = middle & (p[:, 0] > 2.0) & (p[:, 0] < 12.0)
    thin = middle & (p[:, 0] < -0.3) & (p[:, 0] > -12.0)
    assert opened.reshape(-1)[thick].min() < -0.5
    assert np.array_equal(opened.reshape(-1)[thin], closed.reshape(-1)[thin])
    x, y = np.meshgrid(np.linspace(-3.0, -0.3, 28), np.linspace(-5.0, 5.0, 11))
    for z in (0.0, 0.05, 2.95, 3.0):
        faces = np.column_stack([x.ravel(), y.ravel(), np.full(x.size, z)])
        assert sample_extra(opened, body.grid, faces).min() >= -0.02


def test_an_opened_skin_fades_out_before_a_closed_wall() -> None:
    """The opening was cut off at the last node before a closed wall (and switched to the
    closing next to it): its inner face, where it shows, came out as a staircase (0.36 mm
    from one sample to the next, 0.25 mm apart, on the stepped plate). It now fades out
    over a few voxels, on both faces of the opened part."""
    profile = np.array([(-20.0, 0.0), (20.0, 0.0), (20.0, 5.0), (0.0, 5.0), (0.0, 3.0), (-20.0, 3.0)])
    body, _ = extra_for(test_models._place(test_models._extrude_profile_xz(profile, 30.0)))
    opened = extra_depth(body, DEPTH, 2 * H, max_thinning=0.8)
    x = np.arange(-2.0, 12.0, 0.25)
    for z in (1.25, 3.75):  # the opened skins' inner faces
        for y in (-5.0, 0.0, 5.0):
            p = np.column_stack([x, np.full_like(x, y), np.full_like(x, z)])
            along = sample_extra(opened, body.grid, p)
            assert along[-10:] == pytest.approx(-0.75, abs=1e-6)  # fully opened further on
            assert np.abs(np.diff(along)).max() <= 0.2


def test_the_opening_ramp_is_pinned() -> None:
    """thin_core._change with 5 mm skins at a 0.5 mm voxel and 2 mm allowed: walls whose
    skins overlap stay closed; from there the opening ramps over half a voxel of gap
    (passing zero at h/6) and from half a voxel on the gap is opened to OPEN_VOXELS."""
    h, depth = 0.5, 5.0
    gaps = np.array([-0.2, 0.0, 0.05, 0.1, 0.15, 0.2, 0.25, 0.5, 1.0, 1.25, 1.5])
    closing, thinning = _change(depth + gaps, np.full(len(gaps), depth), np.full(len(gaps), 2.0), h)
    change = closing - thinning
    assert change == pytest.approx([0.3, 0.5, 0.2, -0.1, -0.4, -0.7, -1.0, -0.75, -0.25, 0.0, 0.0],
                                   abs=1e-6)
    # Without an allowance (closed skins) the same gaps are all closed (up to 2 voxels).
    closing, thinning = _change(depth + gaps, np.full(len(gaps), depth), None, h)
    assert (thinning == 0).all() and (closing[:8] > 0).all()
    # A small allowance (0.2 mm) opens only gaps that need no more (from 1.05 mm on), with
    # the same half-voxel ramp below; narrower gaps are closed as before.
    gaps = np.array([0.5, 0.8, 0.9, 1.0, 1.05, 1.1, 1.2])
    closing, thinning = _change(depth + gaps, np.full(len(gaps), depth), np.full(len(gaps), 0.2), h)
    assert closing - thinning == pytest.approx([1.0, 1.3, 0.7, 0.1, -0.2, -0.15, -0.05], abs=1e-6)


def test_max_thinning_keeps_the_floor() -> None:
    """At least 0.6 of the depth and at least 3 nozzle widths stay; closed skins get none."""
    assert max_thinning(Settings(shell_thickness=1.5), np.float32(1.5), "perforated") == \
        pytest.approx(0.3)  # 3 x 0.4 mm nozzle wins over 0.9 mm
    assert max_thinning(Settings(), np.float32(5.0), "rib_lattice") == pytest.approx(2.0)
    graded = np.array([1.0, 2.0, 5.0], dtype=np.float32).reshape(1, 3, 1)  # a graded grid
    allowed = max_thinning(Settings(), graded, "perforated")
    assert allowed.shape == graded.shape
    assert allowed.ravel() == pytest.approx([0.0, 0.8, 2.0])  # 1 mm is under the floor
    for closed in ("embossed", "solid", "none"):
        assert max_thinning(Settings(), np.float32(2.0), closed) is None


# --- gap_fill.narrow_gaps ----------------------------------------------------------------

def gap_grid(shift: float):
    x = (np.arange(24) - 12 + shift) * H
    return np.meshgrid(x, x, x, indexing="ij")


@pytest.mark.parametrize("shift", [0.0, 0.25])
def test_a_narrow_slot_is_found(shift: float) -> None:
    x, _, _ = gap_grid(shift)
    slot = (0.6 * H - np.abs(x)).astype(np.float32)  # a 1.2-voxel slot, empty inside
    g = gap_fill.narrow_gaps(slot, np.ones(slot.shape, dtype=bool), H)
    assert g is not None and (g[slot >= 0] > 0).all()
    if shift == 0.0:  # one node in the middle of the slot: closed
        filled = gap_fill.apply(slot.copy(), g, H)
        assert (filled[12, :, :][2:-2, 2:-2] < 0).all()


def test_a_flat_surface_has_no_gap() -> None:
    x, _, _ = gap_grid(0.37)
    flat = x.astype(np.float32)
    assert gap_fill.narrow_gaps(flat, np.ones(flat.shape, dtype=bool), H) is None


def test_an_inside_corner_is_not_filled() -> None:
    """Material on two sides of a right-angled corner. The node next to the corner's tip
    sees material across a face diagonal, so g is a little above zero there, but stays
    below the filler's threshold: no node becomes material and the field next to the
    surface moves by less than a quarter voxel (a fillet of a few hundredths of a mm)."""
    x, y, _ = gap_grid(0.37)
    corner = np.minimum(x, y).astype(np.float32)
    g = gap_fill.narrow_gaps(corner, np.ones(corner.shape, dtype=bool), H)
    assert g is None or g.max() < gap_fill.THRESHOLD
    filled = gap_fill.apply(corner.copy(), g, H)
    assert not ((filled < 0) & (corner >= 0)).any()
    assert np.abs(filled - corner)[np.abs(corner) < H].max() < 0.25 * H


def test_gap_filler_does_not_change_the_shape_where_there_is_no_gap() -> None:
    """Where g is 0 the filler (one voxel above zero) only eases the empty side's values
    toward one voxel: material stays material, empty stays empty, and the material
    side's values do not change at all. Without smoothing it is not applied there."""
    rng = np.random.default_rng(1)
    field = rng.uniform(-2 * H, 3 * H, size=(12, 10, 8)).astype(np.float32)
    gaps = np.zeros(field.shape, dtype=np.float32)
    gaps[3:5, 3:5, 3:5] = 0.8
    filled = gap_fill.apply(field.copy(), gaps, H)
    free = gaps == 0
    assert np.array_equal(filled[free] < 0, field[free] < 0)
    assert np.array_equal(filled[free & (field < 0)], field[free & (field < 0)])
    assert (filled[free] <= np.maximum(field[free], 0)).all()
    assert (filled[free & (field >= 0)] <= H + 1e-6).all()
    assert (filled[gaps > 0] <= field[gaps > 0]).all()
    # The same at points (the exact field), value for value.
    points = gap_fill.apply(field[:, 0, 0].copy(), gaps[:, 0, 0].copy(), H)
    assert np.array_equal(points, filled[:, 0, 0])
    # For an unsmoothed final the filler acts only where g > 0, fading in from g = 0.
    plain = gap_fill.apply(field.copy(), gaps, H, everywhere=False)
    assert np.array_equal(plain[free], field[free])
    assert np.allclose(plain[gaps > 0], filled[gaps > 0], rtol=0.0, atol=1e-6)
    faint = gap_fill.apply(field[:, 0, 0].copy(), np.full(12, 1e-4, dtype=np.float32), H,
                           everywhere=False)
    assert np.abs(faint - field[:, 0, 0]).max() < 0.01 * H


def test_gap_search_and_filler_do_not_depend_on_the_slabs(monkeypatch) -> None:
    """narrow_gaps and apply work slab by slab (one node of overlap); many small slabs
    must give the same values as one slab. (grid.slabs binds its default size at import,
    so gap_fill.slabs itself is replaced.)"""
    from voronoi_engine import grid as grid_module
    rng = np.random.default_rng(3)
    field = (5 * ndimage.gaussian_filter(rng.normal(size=(23, 31, 17)), 1.2)).astype(np.float32)
    inside = rng.uniform(size=field.shape) < 0.8
    one = lambda shape: grid_module.slabs(shape, nodes=10**9)  # noqa: E731
    results = []
    for slabs in (one, lambda shape: grid_module.slabs(shape, nodes=31 * 17 * 2)):
        monkeypatch.setattr(gap_fill, "slabs", slabs)
        g = gap_fill.narrow_gaps(field, inside, H)
        results.append((g, gap_fill.apply(field.copy(), g, H),
                        gap_fill.apply(field.copy(), g, H, everywhere=False)))
    (g1, f1, p1), (g2, f2, p2) = results
    assert g1 is not None and (g1 > 0).any()
    assert np.array_equal(g1, g2) and np.array_equal(f1, f2) and np.array_equal(p1, p2)


# --- kept edges: distance to a polyline ------------------------------------------------------

@pytest.mark.parametrize("piece", [0.5, 2.0, 5.0])
def test_kept_edge_distance_does_not_ripple_along_a_straight_edge(piece: float) -> None:
    """A straight 20 mm edge in pieces: the distance must be the distance to the line,
    without a bump at the joints (a blend between pieces gave 0.09-0.125 mm ripples with
    2 and 5 mm pieces and a strip 0.17-0.2 mm too wide with 0.5 mm pieces)."""
    x = np.arange(0.0, 20.0 + 1e-9, piece)
    line = np.column_stack([x, np.zeros_like(x), np.zeros_like(x)])
    segments = np.stack([line[:-1], line[1:]], axis=1)
    distance = edge_distance(segments, 0.5, reach=3.0)
    t = np.linspace(4.0, 16.0, 1201)
    for offset in (0.75, 1.0, 1.5):
        probe = np.column_stack([t, np.full_like(t, offset * 0.6), np.full_like(t, offset * 0.8)])
        assert np.abs(distance(probe) - offset).max() < 1e-9
    # The grid built from it (as generate does) has the same values at its nodes.
    grid = Grid((0.13, -3.07, -3.21), 0.5, (42, 13, 13))
    field = strut_field(grid, np.full(grid.shape, -1.0, np.float32), segments,
                        np.zeros(len(segments)), 0.0, evaluator=distance, margin=3.0)
    p = grid.points(tuple(np.indices(grid.shape).reshape(3, -1)))
    along = (p[:, 0] > 1.0) & (p[:, 0] < 19.0)
    exact = np.minimum(np.hypot(p[:, 1], p[:, 2]), 3.0)
    assert np.abs(field.reshape(-1)[along] - exact[along]).max() < 1e-5


def test_straight_runs_are_joined_and_bends_still_blended() -> None:
    from voronoi_engine.edge_members import KEEP_BLEND_VOXELS, merge_collinear
    x = np.arange(0.0, 10.0 + 1e-9, 0.5)
    run = np.column_stack([x, np.zeros_like(x), np.zeros_like(x)])
    up = np.array([[10.0, 0.0, 0.0], [10.0, 4.0, 0.0], [10.0, 8.0, 0.0]])
    pieces = np.concatenate([np.stack([run[:-1], run[1:]], axis=1)[::-1],
                             np.stack([up[:-1], up[1:]], axis=1)])
    merged = merge_collinear(pieces)
    assert len(merged) == 2
    assert sorted(map(tuple, np.round(merged.reshape(-1, 3), 9))) == \
        sorted([(0.0, 0.0, 0.0), (10.0, 0.0, 0.0), (10.0, 0.0, 0.0), (10.0, 8.0, 0.0)])
    # At the right-angled bend the pieces are blended (the crease inside it is rounded).
    h = 0.5
    distance = edge_distance(pieces, h, reach=3.0)
    inside = np.array([[9.25, 0.75, 0.0]])
    assert distance(inside)[0] == pytest.approx(0.75 - KEEP_BLEND_VOXELS * h / 4.0)


def test_a_gently_curved_chain_is_not_merged_into_its_chord() -> None:
    """Radius 1000 mm in 0.3 mm pieces over 100 mm: each joint is straight to within the
    tolerance, but the chain is 1.25 mm off its chord, so it must stay in pieces."""
    from voronoi_engine.edge_members import merge_collinear
    angle = np.linspace(0.0, 0.1, 334)  # 100 mm of a 1000 mm radius, 333 pieces
    arc = np.column_stack([1000.0 * np.sin(angle), 1000.0 * (1.0 - np.cos(angle)),
                           np.zeros_like(angle)])
    pieces = np.stack([arc[:-1], arc[1:]], axis=1)
    merged = merge_collinear(pieces)
    assert len(merged) == len(pieces)
    # A straight run next to it is still joined.
    x = np.linspace(0.0, 10.0, 21)
    run = np.column_stack([x, np.full_like(x, 50.0), np.zeros_like(x)])
    both = merge_collinear(np.concatenate([pieces, np.stack([run[:-1], run[1:]], axis=1)]))
    assert len(both) == len(pieces) + 1


# --- strut_field ------------------------------------------------------------------------------

def test_nodes_near_beams_match_a_full_distance_transform() -> None:
    """The coarse search plus exact check finds the same nodes as the distance transform
    over the whole grid that it replaced (to save memory)."""
    rng = np.random.default_rng(2)
    for trial, h in enumerate((0.3, 0.5, 0.37)):
        grid = Grid((0.0, 0.0, 0.0), h, (37 + trial, 41, 29 + 2 * trial))
        segments = rng.uniform(-1, 15, size=(12, 2, 3))
        sdf = rng.uniform(-1, 1, size=grid.shape).astype(np.float32)
        limit = float(rng.uniform(1, 3))
        fine, _ = sample_segments(segments, 0.9 * h)
        index = np.rint(grid.to_index(fine)).astype(np.int64)
        index = index[((index >= 0) & (index < np.asarray(grid.shape))).all(axis=1)]
        occupied = np.zeros(grid.shape, dtype=bool)
        occupied[tuple(index.T)] = True
        near = ndimage.distance_transform_edt(~occupied) * h <= limit
        expected = np.flatnonzero(near & (sdf < h))
        assert np.array_equal(_nodes_near(grid, sdf, segments, limit), expected)


def test_no_beams_give_a_far_field_and_no_evaluator() -> None:
    grid = Grid((0.0, 0.0, 0.0), 0.5, (6, 5, 4))
    empty = np.zeros((0, 2, 3))
    assert make_evaluator(empty, np.zeros((0, 2)), 0.5, 0.5) is None
    field = strut_field(grid, np.zeros(grid.shape, np.float32), empty, np.zeros((0, 2)), 0.5)
    assert (field == np.float32(0.5)).all()


# --- meshing._flip_bridging_edges -----------------------------------------------------------

def test_an_edge_bridging_an_inside_corner_is_flipped() -> None:
    """Two triangles across the bracket's inside corner (x = -42, z = 8, along Y): their
    shared edge runs from the wall to the floor through the air; the other diagonal
    lies on the corner line, so the edge is flipped onto it."""
    mesh = test_models.bracket()
    surface = SurfaceIndex(mesh.vertices, mesh.faces, spacing=0.5)
    a, b = [-42.0, 0.5, 9.0], [-41.0, 0.5, 8.0]  # on the wall and on the floor
    c, d = [-42.0, 0.0, 8.0], [-42.0, 1.0, 8.0]  # on the corner line
    vertices = np.array([a, b, c, d])
    faces = np.array([[0, 1, 2], [1, 0, 3]])
    near = np.ones(4, dtype=bool)
    assert surface.signed_distance(0.5 * (vertices[[0]] + vertices[[1]]))[0] > 0.3
    flipped = _flip_bridging_edges(vertices, faces, near, surface, tolerance=0.05)
    edges = {tuple(sorted(e)) for f in flipped for e in ((f[0], f[1]), (f[1], f[2]), (f[2], f[0]))}
    assert (2, 3) in edges and (0, 1) not in edges
    # Same winding: both triangles still face the same way as before.
    from voronoi_engine.smoothing import face_normals
    before = face_normals(vertices, faces).sum(axis=0)
    assert (face_normals(vertices, flipped) @ before > 0).all()
    # With the other diagonal outside too (lifted off the corner) nothing is flipped.
    lifted = vertices.copy()
    lifted[2:, 0] += 0.6
    lifted[2:, 2] += 0.6
    assert np.array_equal(_flip_bridging_edges(lifted, faces, near, surface, tolerance=0.05), faces)


# --- supports: a drop must leave the ceiling skin it starts in ------------------------------------

def test_a_drop_from_a_ceiling_skin_ends_on_the_floor_skin() -> None:
    """A strut node inside the skin of a ceiling (z 47-50 of a 50 mm cube) is not held
    by it; its vertical strut must leave that skin before skin material below can carry
    it, so it ends on the floor skin (z under 3), not 0.5 mm below the node."""
    body = body_of(test_models.cube(), 1.0)

    def skin_value(points: np.ndarray) -> np.ndarray:
        z = points[:, 2]
        return np.minimum(np.maximum(47.0 - z, z - 50.0), z - 3.0)

    end = _drop(np.array([0.0, 0.0, 48.5]), body, 3.0, 0.5, 0.0, skin_value)
    assert end is not None and end[2] < 3.0
    # From a node between the skins the drop ends at the first floor material.
    end = _drop(np.array([0.0, 0.0, 30.0]), body, 3.0, 0.5, 0.0, skin_value)
    assert end is not None and 2.0 < end[2] < 3.0
