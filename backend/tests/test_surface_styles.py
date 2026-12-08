"""Step 5 tests: surface seeds, Worley pattern, styles A, B, C in every combination."""

from __future__ import annotations

import io

import numpy as np
import pytest
import trimesh
from scipy.spatial import cKDTree

import voronoi_engine.generate as pipeline
from voronoi_engine import test_models
from voronoi_engine.body_field import BodyField
from voronoi_engine.generate import generate
from voronoi_engine.grid import Grid
from voronoi_engine.lattice import poisson_seeds
from voronoi_engine.mesh_io import LoadedMesh, load_stl
from voronoi_engine.printability import MIN_FEATURE_NOZZLES
from voronoi_engine.settings import INVALID_COMBINATIONS, Settings
from voronoi_engine.surface import SurfaceIndex
from voronoi_engine.surface_pattern import SurfacePattern, surface_seeds

MODELS = list(test_models.TEST_MODELS)
SURFACES = ["perforated", "rib_lattice", "embossed", "none", "solid"]
INTERIORS = ["struts", "solid", "hollow"]
COMBINATIONS = [(s, i) for s in SURFACES for i in INTERIORS
                if {"surface_style": s, "interior_style": i} not in INVALID_COMBINATIONS]


def load(name: str) -> LoadedMesh:
    return load_stl(test_models.to_binary_stl(test_models.build(name)), f"{name}.stl")


@pytest.fixture(scope="module")
def meshes() -> dict[str, LoadedMesh]:
    return {name: load(name) for name in MODELS}


def as_trimesh(result) -> trimesh.Trimesh:
    return trimesh.Trimesh(vertices=result.vertices, faces=result.faces, process=False)


def solid_bodies(mesh: trimesh.Trimesh) -> int:
    return sum(1 for part in mesh.split(only_watertight=False) if part.volume > 0)


def volume(mesh: LoadedMesh, mode: str = "preview", **settings) -> float:
    return as_trimesh(generate(mesh, Settings(**settings), mode)).volume


# --- seeds ----------------------------------------------------------------------

def test_surface_seeds_lie_on_the_surface_at_the_right_spacing(meshes) -> None:
    mesh = meshes["sphere_60"]
    tri = mesh.vertices[mesh.faces]
    seeds = surface_seeds(tri, 10.0, np.random.default_rng(1))
    surface = SurfaceIndex(mesh.vertices, mesh.faces, 1.0)
    assert np.abs(surface.signed_distance(seeds)).max() < 1e-9
    nearest, _ = cKDTree(seeds).query(seeds, k=2)
    assert nearest[:, 1].min() >= 10.0
    assert nearest[:, 1].max() < 20.0  # no bald patches
    # Random dart throwing saturates at about 1.43 x spacing^2 of area per seed.
    saturated = 4 * np.pi * 30**2 / (1.43 * 10.0**2)
    assert 0.8 * saturated < len(seeds) <= 1.05 * saturated
    assert np.array_equal(seeds, surface_seeds(tri, 10.0, np.random.default_rng(1)))


def test_seeds_do_not_depend_on_the_voxel_size(meshes) -> None:
    """Preview and final must show the same pattern."""
    mesh = meshes["bracket_100"]
    lo, hi = np.asarray(mesh.info.bounds_min), np.asarray(mesh.info.bounds_max)
    sets = []
    for h in (1.0, 0.5):
        body = BodyField(mesh.vertices, mesh.faces, Grid.for_bounds(lo, hi, h))
        sets.append(poisson_seeds(body, lo, hi, 12.0, np.random.default_rng(3)))
    assert np.array_equal(sets[0], sets[1])


# --- pattern --------------------------------------------------------------------

def test_wall_distance_is_the_distance_to_the_cell_wall() -> None:
    seeds = np.array([[0.0, 0, 0], [10, 0, 0], [0, 10, 0], [10, 10, 0], [5, 30, 0], [30, 5, 0]])
    pattern = SurfacePattern(seeds)
    points = np.array([[1.0, 2, 0], [4.5, 1, 0], [5.0, 2, 0], [8.0, 1, 3]])
    # Cell of seed 0 is x < 5, y < 5: distance to the nearer of those two walls.
    np.testing.assert_allclose(pattern.wall_distance(points, 0.0), [3.0, 0.5, 0.0, 3.0], atol=1e-12)
    # Inset 0.4 moves each wall 40 % of the way to the seed (2 mm here).
    np.testing.assert_allclose(pattern.wall_distance(points, 0.0, inset=0.4), [1.0, -1.5, -2.0, 1.0],
                               atol=1e-12)
    # Rounding only acts near corners, and only reduces the value.
    corner = np.array([[4.0, 4.0, 0], [1.0, 4.0, 0]])
    # Two walls at 1.0 give 0.5; the diagonal cell (wall at 1.414) rounds a little more.
    assert pattern.wall_distance(corner, 2.0)[0] == pytest.approx(0.3526, abs=1e-4)
    assert pattern.wall_distance(corner, 2.0)[1] == pytest.approx(1.0)


# --- every combination ----------------------------------------------------------

@pytest.mark.parametrize("name", MODELS)
@pytest.mark.parametrize("surface,interior", COMBINATIONS)
def test_every_combination_generates(meshes, name: str, surface: str, interior: str) -> None:
    mesh = meshes[name]
    result = generate(mesh, Settings(surface_style=surface, interior_style=interior), "preview")
    out = as_trimesh(result)
    assert result.valid, result.problems
    assert out.is_watertight and out.is_winding_consistent and out.volume > 0
    assert solid_bodies(out) == 1
    assert out.volume <= mesh.info.volume_mm3 * 1.001
    h = result.voxel_mm
    lo, hi = result.vertices.min(axis=0), result.vertices.max(axis=0)
    if surface != "none":  # a skin keeps the outer dimensions
        assert np.abs(lo - mesh.info.bounds_min).max() <= h
        assert np.abs(hi - mesh.info.bounds_max).max() <= h
    index = SurfaceIndex(mesh.vertices, mesh.faces, spacing=0.5)
    assert index.signed_distance(result.vertices, k=12).max() <= 1e-3


@pytest.mark.parametrize("surface", ["perforated", "rib_lattice", "embossed"])
def test_final_quality_of_patterned_skins(meshes, surface: str) -> None:
    mesh = meshes["cube_50"]
    result = generate(mesh, Settings(surface_style=surface, interior_style="struts"), "final")
    out = as_trimesh(result)
    assert result.valid and out.is_watertight and solid_bodies(out) == 1
    assert result.fragments_removed == 0
    np.testing.assert_allclose(result.vertices.min(axis=0), mesh.info.bounds_min, atol=0.3)
    np.testing.assert_allclose(result.vertices.max(axis=0), mesh.info.bounds_max, atol=0.3)


# --- what each style does --------------------------------------------------------

def test_perforated_shell_has_holes_through_it(meshes) -> None:
    mesh = meshes["cube_50"]
    shell = volume(mesh, "final", surface_style="solid", interior_style="hollow")
    holes60 = volume(mesh, "final", surface_style="perforated", interior_style="hollow")
    holes30 = volume(mesh, "final", surface_style="perforated", interior_style="hollow", hole_size=30)
    # Cells scaled to 60 % remove about 0.36 of the shell, 30 % about 0.09
    # (less a little for rounded corners).
    assert holes60 / shell == pytest.approx(1 - 0.36, abs=0.08)
    assert holes30 / shell == pytest.approx(1 - 0.09, abs=0.05)
    # Through holes: the mesh is one closed surface, not an outer skin plus a cavity.
    result = generate(mesh, Settings(surface_style="perforated", interior_style="hollow"), "final")
    assert len(as_trimesh(result).split(only_watertight=False)) == 1


def test_rib_lattice_is_only_ribs_at_the_surface(meshes) -> None:
    mesh = meshes["cube_50"]
    result = generate(mesh, Settings(surface_style="rib_lattice", interior_style="hollow"), "final")
    index = SurfaceIndex(mesh.vertices, mesh.faces, spacing=0.5)
    depth = -index.signed_distance(result.vertices, k=8)
    # Rib depth = rib width; the inner corner along the cube's edges is rounded (blurred
    # inner face), which reaches about a voxel deeper there.
    assert depth.max() <= 2.0 + 1.5 * result.voxel_mm
    ribs2 = as_trimesh(result).volume
    ribs4 = volume(mesh, "final", surface_style="rib_lattice", interior_style="hollow", rib_width=4.0)
    bigger_cells = volume(mesh, "final", surface_style="rib_lattice", interior_style="hollow",
                          surface_cell_size=20.0)
    assert ribs4 > 2.5 * ribs2  # wider and deeper
    assert bigger_cells < 0.75 * ribs2  # fewer ribs


def test_embossed_keeps_a_closed_shell_and_the_envelope(meshes) -> None:
    mesh = meshes["cube_50"]
    solid = mesh.info.volume_mm3
    embossed = generate(mesh, Settings(surface_style="embossed", interior_style="solid"), "final")
    out = as_trimesh(embossed)
    # One closed surface, slightly lighter than the solid: only shallow recesses removed.
    assert len(out.split(only_watertight=False)) == 1
    removed = solid - out.volume
    max_removed = 6 * 50**2 * 0.8  # every face recessed by the full depth
    assert 0.3 * max_removed < removed < 0.9 * max_removed
    deeper = volume(mesh, "final", surface_style="embossed", interior_style="solid", emboss_depth=1.6)
    assert solid - deeper == pytest.approx(2 * removed, rel=0.2)
    # Hollow version stays closed: recesses do not break through a 2 mm shell.
    hollow = generate(mesh, Settings(surface_style="embossed", interior_style="hollow"), "final")
    assert len(as_trimesh(hollow).split(only_watertight=False)) == 2  # outside + cavity


def test_struts_do_not_poke_out_of_an_open_skin(meshes) -> None:
    mesh = meshes["cube_50"]
    with_struts = generate(mesh, Settings(surface_style="rib_lattice", interior_style="struts"), "final")
    ribs_only = generate(mesh, Settings(surface_style="rib_lattice", interior_style="hollow"), "final")
    assert as_trimesh(with_struts).volume > 1.3 * as_trimesh(ribs_only).volume
    # Material at the surface is the same with and without struts.
    index = SurfaceIndex(mesh.vertices, mesh.faces, spacing=0.5)
    def at_surface(result) -> float:
        tri = as_trimesh(result)
        on_skin = -index.signed_distance(tri.triangles_center, k=8) < 0.05
        return float(tri.area_faces[on_skin].sum())
    assert at_surface(with_struts) == pytest.approx(at_surface(ribs_only), rel=0.02)


def test_surface_pattern_is_independent_of_the_interior_style(meshes) -> None:
    mesh = meshes["cube_50"]
    index = SurfaceIndex(mesh.vertices, mesh.faces, spacing=0.5)
    def skin_area(interior: str) -> float:
        tri = as_trimesh(generate(mesh, Settings(surface_style="perforated", interior_style=interior),
                                  "final"))
        on_skin = -index.signed_distance(tri.triangles_center, k=8) < 0.05
        return float(tri.area_faces[on_skin].sum())
    assert skin_area("hollow") == pytest.approx(skin_area("struts"), rel=0.02)


def test_same_seed_gives_identical_stl_for_patterned_skin(meshes) -> None:
    def stl(seed: int) -> bytes:
        buffer = io.BytesIO()
        as_trimesh(generate(meshes["sphere_60"], Settings(random_seed=seed), "preview")).export(
            buffer, file_type="stl")
        return buffer.getvalue()
    assert stl(7) == stl(7)
    assert stl(7) != stl(8)


def test_surface_cell_size_too_large_is_reported(meshes) -> None:
    from voronoi_engine.generate import GenerationError
    small = load_stl(test_models.to_binary_stl(test_models.cube(6.0)), "tiny.stl")
    with pytest.raises(GenerationError, match="surface cell size is too large"):
        generate(small, Settings(surface_cell_size=50.0, interior_style="hollow"), "preview")


# --- struts are attached to an open skin -------------------------------------------

@pytest.mark.parametrize("surface", ["perforated", "rib_lattice"])
def test_struts_end_on_skin_material(meshes, surface: str) -> None:
    """Every strut that reaches an open skin is re-aimed at a wall or rib."""
    from voronoi_engine.lattice import interior_edges
    from voronoi_engine.skin_attach import attach_edges_to_skin

    mesh = meshes["cube_50"]
    lo, hi = np.asarray(mesh.info.bounds_min), np.asarray(mesh.info.bounds_max)
    body = BodyField(mesh.vertices, mesh.faces, Grid.for_bounds(lo, hi, 0.5))
    body.ensure_depth(4.0)
    pattern = SurfacePattern(surface_seeds(mesh.vertices[mesh.faces], 10.0, np.random.default_rng(1)))
    edges = interior_edges(body, lo, hi, 12.0, reach=1.5, rng=np.random.default_rng(2))
    depth = 2.0
    attached_edges, count = attach_edges_to_skin(edges, body, pattern, lambda p: np.full(len(p), depth))
    assert count > 40
    anchors = attached_edges[-count:, 1]
    inner = attached_edges[-count:, 0]
    # Anchors sit on a cell wall of the surface pattern...
    assert np.abs(pattern.wall_distance(anchors, 0.0)).max() < 0.25
    # ...inside the skin, 60 % of its depth below the surface...
    index = SurfaceIndex(mesh.vertices, mesh.faces, spacing=0.5)
    anchor_depth = -index.signed_distance(anchors)
    assert (anchor_depth > 0.3 * depth).all() and (anchor_depth < 0.9 * depth).all()
    assert np.median(anchor_depth) == pytest.approx(0.6 * depth, abs=0.02)
    # ...and the other end is below the skin. Nothing else comes near the skin.
    assert (-index.signed_distance(inner) > depth - 0.6).all()
    others = attached_edges[:-count].reshape(-1, 3)
    assert (-index.signed_distance(others) > depth - 0.6).all()


def test_struts_from_one_node_are_not_aimed_at_one_spot_twice(meshes) -> None:
    """Two struts leaving a node side by side used to be re-aimed at the same wall point
    and lay on top of each other: a fatter strut with a tent where it met the skin
    (the user's part had 13 such pairs). One is kept; a strut aimed elsewhere stays."""
    from voronoi_engine.skin_attach import attach_edges_to_skin

    mesh = meshes["cube_50"]
    lo, hi = np.asarray(mesh.info.bounds_min), np.asarray(mesh.info.bounds_max)
    body = BodyField(mesh.vertices, mesh.faces, Grid.for_bounds(lo, hi, 0.5))
    body.ensure_depth(4.0)
    pattern = SurfacePattern(surface_seeds(mesh.vertices[mesh.faces], 10.0, np.random.default_rng(1)))
    node = lo + np.array([25.0, 25.0, 10.0])  # 10 mm above the bottom face
    down = node + np.array([0.0, 0.0, -12.0])
    edges = np.array([[node, down], [node, down + np.array([0.05, 0.05, 0.0])],
                      [node, node + np.array([0.0, 30.0, 0.0])]])  # the last one goes elsewhere
    depth = lambda p: np.full(len(p), 2.0)
    both, count = attach_edges_to_skin(edges, body, pattern, depth)
    assert count == 3  # without a strut radius nothing is dropped
    assert np.linalg.norm(both[0, 1] - both[1, 1]) < 1.0  # the two land on one spot
    once, count = attach_edges_to_skin(edges, body, pattern, depth, strut_radius=1.0)
    assert count == 2
    assert np.linalg.norm(once[0, 1] - once[1, 1]) > 10.0


def test_a_node_just_under_an_opening_is_not_kept(meshes) -> None:
    """A lattice node just below the skin under an opening showed through the hole as a
    knob (the user circled three). There the skin counts as deeper by `zone`: the node
    is an outer end, and the struts to it from deeper nodes are re-aimed at walls. The
    same node under a rib, and a node deeper down, stay."""
    from voronoi_engine.skin_attach import attach_edges_to_skin, nearest_wall_points

    mesh = meshes["cube_50"]
    lo, hi = np.asarray(mesh.info.bounds_min), np.asarray(mesh.info.bounds_max)
    body = BodyField(mesh.vertices, mesh.faces, Grid.for_bounds(lo, hi, 0.5))
    body.ensure_depth(8.0)
    pattern = SurfacePattern(surface_seeds(mesh.vertices[mesh.faces], 10.0, np.random.default_rng(1)))
    depth, zone = 2.0, 2.0
    skin_depth = lambda p: np.full(len(p), depth)  # noqa: E731
    skin_value = lambda p: pattern.wall_distance(p, 0.0) - 1.0  # noqa: E731  ribs (B)
    top = pattern.seeds[(pattern.seeds[:, 2] > hi[2] - 0.01)
                        & (np.abs(pattern.seeds[:, :2] - (lo[:2] + hi[:2]) / 2) < 12).all(axis=1)]
    seed = top[np.argmax(pattern.wall_distance(top, 0.0))]
    rib = nearest_wall_points(seed[None], body, pattern)[0][0]
    down = np.array([0.0, 0.0, 1.0])

    def node_with_struts(at, below):
        p = at - down * below
        return [[p, p - 12 * down], [p, p + np.array([6.0, 0.0, -12.0])]]

    shallow = node_with_struts(seed, depth + 1.0)
    deep = node_with_struts(seed, depth + zone + 1.5)
    under_rib = node_with_struts(rib, depth + 1.0)
    edges = np.array(shallow + deep + under_rib)
    out, count = attach_edges_to_skin(edges, body, pattern, skin_depth, strut_radius=0.5,
                                      skin_value=skin_value, zone=zone)
    ends = {tuple(p) for p in np.round(out.reshape(-1, 3), 6)}
    assert tuple(np.round(edges[0, 0], 6)) not in ends  # the shallow node is gone
    assert count == 2 and np.array_equal(out[:4], edges[2:])  # the other two stay as they were
    re_aimed = out[4:]
    assert np.array_equal(re_aimed[:, 0], edges[:2, 1])  # from the deeper ends...
    assert np.abs(pattern.wall_distance(re_aimed[:, 1], 0.0)).max() < 0.25  # ...to walls
    anchor_depth = -body.surface.signed_distance(re_aimed[:, 1])
    assert np.allclose(anchor_depth, 0.6 * depth, atol=0.1)
    again, _ = attach_edges_to_skin(edges, body, pattern, skin_depth, strut_radius=0.5,
                                    skin_value=skin_value, zone=zone)
    assert np.array_equal(again, out)
    # Without the zone (as before) the shallow node stays an inner end.
    plain, _ = attach_edges_to_skin(edges, body, pattern, skin_depth)
    assert tuple(np.round(edges[0, 0], 6)) in {tuple(p) for p in np.round(plain.reshape(-1, 3), 6)}


@pytest.mark.parametrize("surface", ["perforated", "rib_lattice"])
def test_struts_run_no_further_under_the_openings_than_the_raw_lattice(meshes, surface: str) -> None:
    """No strut the re-aiming keeps or makes runs under an opening, less than a strut
    radius below the skin's inner face, more than a strut radius further than the raw
    lattice struts at its inner node, each run on along its own line to where re-aimed
    struts end in the skin (the raw lattice stops at the skin's inner face; every strut
    that reaches the skin is carried on into it). Moving shallow nodes onto the ribs
    instead made bars under the openings (entry 175). Struts the self-supporting fix
    adds afterwards lean to skin material as before and are not re-aimed here."""
    import voronoi_engine.generate as pipeline
    from scipy import ndimage
    from voronoi_engine.skin_attach import ANCHOR_DEPTH, visible_length

    captured = {}
    originals = (pipeline.interior_edges, pipeline.attach_edges_to_skin, pipeline._skin_field,
                 pipeline.make_self_supporting)

    def raw(*args, **kwargs):
        captured["raw"] = originals[0](*args, **kwargs)
        return captured["raw"]

    def attach(edges, body, *args, **kwargs):
        out = originals[1](edges, body, *args, **kwargs)
        captured.update(attached=out[0], body=body)
        return out

    def skin(*args, **kwargs):
        out = originals[2](*args, **kwargs)
        captured["skin"] = out[0]
        return out

    def supports(edges, *args, **kwargs):  # the struts as laid out for the skin
        # The first call only: after free ends are dropped the struts are held again
        # (entry 177, review round 1), and those edges already hold the added struts.
        if not captured.get("held"):
            captured.update(attached=edges, held=True)
        return originals[3](edges, *args, **kwargs)

    (pipeline.interior_edges, pipeline.attach_edges_to_skin, pipeline._skin_field,
     pipeline.make_self_supporting) = raw, attach, skin, supports
    try:
        # Thick struts (as on the user's part) are where moved nodes made bars.
        settings = Settings(surface_style=surface, strut_diameter=4.0)
        result = generate(meshes["cube_50"], settings, "preview")
    finally:
        (pipeline.interior_edges, pipeline.attach_edges_to_skin, pipeline._skin_field,
         pipeline.make_self_supporting) = originals
    assert result.valid
    body, r = captured["body"], settings.strut_diameter / 2
    depth = settings.rib_width if surface == "rib_lattice" else settings.shell_thickness
    skin_depth = lambda p: np.full(len(p), depth)  # noqa: E731
    skin_value = lambda p: ndimage.map_coordinates(  # noqa: E731
        captured["skin"], body.grid.to_index(p).T, order=1, mode="nearest")

    def seen(start, end) -> float:
        return visible_length(start, end, body, skin_depth, skin_value, r)

    def carried_on(node, other):
        """The raw strut from `node`, run on along its line to the anchor depth."""
        step = (other - node) / np.linalg.norm(other - node) * (0.25 * body.grid.h)
        point = other
        for _ in range(int(4 * depth / (0.25 * body.grid.h)) + 1):
            if -body.sample(point[None])[0] <= ANCHOR_DEPTH * depth:
                break
            point = point + step
        return point

    raw_seen: dict[tuple, float] = {}
    for e in captured["raw"]:
        for node, other in ((e[0], e[1]), (e[1], e[0])):
            key = tuple(np.round(node, 4))
            raw_seen[key] = max(raw_seen.get(key, 0.0), seen(node, carried_on(node, other)))
    grew = [seen(*e) - max(raw_seen.get(tuple(p), 0.0) for p in np.round(e, 4))
            for e in captured["attached"]]
    assert max(grew) <= r


@pytest.mark.parametrize("name", MODELS)
@pytest.mark.parametrize("surface", ["perforated", "rib_lattice"])
def test_open_skin_with_struts_leaves_no_loose_stubs(meshes, name: str, surface: str) -> None:
    result = generate(meshes[name], Settings(surface_style=surface, interior_style="struts"), "final")
    assert result.valid and solid_bodies(as_trimesh(result)) == 1
    assert result.fragments_removed == 0


def test_attachment_holds_with_large_holes_and_thin_ribs(meshes) -> None:
    mesh = meshes["cube_50"]
    for settings in (Settings(hole_size=85), Settings(surface_style="rib_lattice", rib_width=1.2),
                     Settings(grading_mode="z", grading_strength=100, grading_target="both")):
        result = generate(mesh, settings, "final")
        assert result.valid and result.fragments_removed <= 1


def test_struts_do_not_show_on_the_recess_floors(meshes) -> None:
    """Regression: struts ended exactly at the recess floor and their blend pushed blobs
    up through it. Nothing may stand above the floor inside a recessed cell."""
    import voronoi_engine.generate as pipeline
    mesh = meshes["cube_50"]
    captured = {}
    original = pipeline.ExactField

    def capture(*args, **kwargs):
        captured["field"] = original(*args, **kwargs)
        return captured["field"]

    pipeline.ExactField = capture
    try:
        result = generate(mesh, Settings(surface_style="embossed", smoothness="smooth"), "final")
    finally:
        pipeline.ExactField = original
    index = SurfaceIndex(mesh.vertices, mesh.faces, spacing=0.3)
    depth = -index.signed_distance(result.vertices, k=6)
    wall = captured["field"].pattern.wall_distance(result.vertices, 0.0)
    inside_cell = wall > 0.5 * 2.0 + 0.6 + 0.5  # half rib + edge rounding margin + blend
    assert not (inside_cell & (depth > 0.05) & (depth < 0.8 - 0.1)).any()


def plate(thickness: float) -> LoadedMesh:
    box = test_models._place(trimesh.creation.box((60, 60, thickness)))
    return load_stl(test_models.to_binary_stl(box), "plate.stl")


def test_a_narrow_gap_in_a_thin_wall_is_opened_and_reported(monkeypatch) -> None:
    """A 5 mm plate with 2 mm skins leaves a 1 mm gap between them, too narrow for the
    final grid: an open skin is made shallower there (never under the printable minimum
    of 3 nozzle widths) and says so; a closed skin (embossed) closes the gap as before."""
    extras = []
    original = pipeline.extra_depth

    def capturing(*args, **kwargs):
        extras.append(original(*args, **kwargs))
        return extras[-1]

    monkeypatch.setattr(pipeline, "extra_depth", capturing)
    # 5 mm plate, 2 mm skins: opened to 2.5 voxels (1.25 mm skins). 4.28 mm plate, 1.5 mm
    # skins (0.375 mm voxel): only 0.3 mm may go (3 x 0.4 mm nozzle wins over 0.6 x
    # 1.5 mm), and the ramp below the full opening reaches that floor.
    for surface, shell, thickness, thinnest in (("perforated", 2.0, 5.0, 1.25),
                                                ("rib_lattice", 2.0, 5.0, 1.25),
                                                ("perforated", 1.5, 4.28, 1.2025)):
        extras.clear()
        settings = Settings(surface_style=surface, shell_thickness=shell, rib_width=shell)
        result = generate(plate(thickness), settings, "final")
        skin = shell + extras[0].min()  # the thinnest skin the grid and exact field use
        assert skin == pytest.approx(thinnest, abs=1e-4)
        assert skin >= MIN_FEATURE_NOZZLES * settings.nozzle_diameter - 1e-6
        thinned = [w for w in result.warnings if "skin was made thinner than set" in w]
        assert len(thinned) == 1 and "in 1 thin wall area," in thinned[0]
        assert f"({thinnest:.2f} mm instead of {shell:.2f} mm" in thinned[0]
        assert solid_bodies(as_trimesh(result)) == 1
    closed = generate(plate(5.0), Settings(surface_style="embossed"), "final")
    assert not any("thinner than set" in w for w in closed.warnings)


def test_the_preview_does_not_predict_the_thinning_of_the_final() -> None:
    """The preview's voxel is about twice the final's and does not follow Quality, so it
    opens other gaps than the final: an 8 mm plate is thinned in the preview only, a
    5 mm plate in the final only. The preview's warning says that it is the preview's."""
    for quality in ("normal", "fine"):
        preview = generate(plate(8.0), Settings(quality=quality), "preview")
        said = [w for w in preview.warnings if "thinner than set" in w]
        assert len(said) == 1 and said[0].startswith("In this preview the skin was made thinner")
        assert "finer quality" not in said[0] and "The final uses a finer grid" in said[0]
        final = generate(plate(8.0), Settings(quality=quality), "final")
        assert not any("thinner than set" in w for w in final.warnings)
    assert not any("thinner than set" in w for w in generate(plate(5.0), Settings(), "preview").warnings)


def test_a_strut_hanging_from_the_skin_alone_is_removed(meshes) -> None:
    """A node a little below the skin left with one strut to the wall above it (its other
    struts dropped in the zone or kept once) is a round knob in the next opening on the
    user's part (entry 177). Such free ends go, back to the nearest joint; struts joining
    skin to skin and struts of a joint stay."""
    from voronoi_engine.skin_attach import FREE_END_VOXELS, drop_free_ends

    mesh = meshes["cube_50"]
    lo, hi = np.asarray(mesh.info.bounds_min), np.asarray(mesh.info.bounds_max)
    body = BodyField(mesh.vertices, mesh.faces, Grid.for_bounds(lo, hi, 0.5))
    body.ensure_depth(12.0)
    depth = 5.0
    skin_depth = lambda p: np.full(len(p), depth)  # noqa: E731
    top = hi[2]
    at = lambda x, below: np.array([x, 0.0, top - below])  # noqa: E731
    stub = [[at(-15, 6.5), at(-16, 3.0)]]  # node 1.5 mm below the skin, anchor in the skin
    chain = [[at(-5, 9.0), at(-5, 6.5)], [at(-5, 6.5), at(-6, 3.0)]]  # two struts, free end
    across = [[at(5, 3.0), at(5, 3.0) + np.array([0.0, 6.0, -0.2])]]  # skin to skin
    joint = [[at(15, 12.0), at(15, 3.0)], [at(15, 12.0), at(18, 3.0)]]  # a node below, two anchors
    edges = np.array(stub + chain + across + joint)
    out, dropped = drop_free_ends(edges, body, skin_depth)
    assert dropped == 3 and np.array_equal(out, edges[3:])
    # Just within FREE_END_VOXELS of the inner face (an anchor on a thinned skin) stays.
    on_face = np.array([[at(-15, depth + 0.9 * FREE_END_VOXELS * 0.5), at(-16, 3.0)]])
    assert drop_free_ends(on_face, body, skin_depth)[1] == 0


def test_a_leg_resting_on_the_floor_still_holds_its_node(meshes) -> None:
    """The self-supporting pass counts a strut end within a strut radius below the skin's
    inner face as resting on the skin; the free-end step does not. A leg ending there
    that held a node up is dropped, and the struts are then held again, as in generate:
    the node gets a drop straight down into the floor and nothing is left unheld."""
    from voronoi_engine import supports
    from voronoi_engine.skin_attach import drop_free_ends

    mesh = meshes["cube_50"]
    lo, hi = np.asarray(mesh.info.bounds_min), np.asarray(mesh.info.bounds_max)
    body = BodyField(mesh.vertices, mesh.faces, Grid.for_bounds(lo, hi, 0.5))
    body.ensure_depth(12.0)
    depth, r = 2.0, 0.75
    skin_value = lambda p: np.maximum(body.sample(p), -(body.sample(p) + depth))  # noqa: E731
    leg_end = np.array([0.0, 0.0, lo[2] + depth + 0.5 * r])  # resting by the supports' rule
    node = np.array([0.0, 0.0, lo[2] + 15.0])
    tops = [np.array([x, 0.0, hi[2] - 1.0]) for x in (-5.0, 5.0)]
    edges = np.array([[leg_end, node]] + [[node, t] for t in tops])
    kw = dict(overhang_deg=45.0, max_bridge=10.0, reach=30.0, strut_radius=r,
              skin_depth=depth, bed_z=lo[2], skin_value=skin_value)
    held, _ = supports.make_self_supporting(edges, body, **kw)
    assert len(held) == 3  # the leg rests on the floor: nothing to add
    dropped, n = drop_free_ends(held, body, lambda p: np.full(len(p), depth))
    assert n == 1
    again, report = supports.make_self_supporting(dropped, body, **kw)
    assert report.added_drops == 1
    leg = [e for e in again if np.allclose(e[0], node) or np.allclose(e[1], node)]
    low = min(min(e[0][2], e[1][2]) for e in leg)
    assert low < lo[2] + depth  # down into the floor's skin material
    assert drop_free_ends(again, body, lambda p: np.full(len(p), depth))[1] == 0
    _, check = supports._one_pass(again, body, **kw)
    assert check.added_struts == check.added_drops == check.removed_nodes == 0


def test_a_strut_end_in_skin_material_at_an_edge_is_not_free(meshes) -> None:
    """The skin's inner face is drawn with the blurred distance (BodyField.inner), which at
    a convex edge lies deeper than the exact one. A strut end there in skin material is
    not free, though the exact distance puts it below the inner face."""
    from voronoi_engine.skin_attach import FREE_END_VOXELS, drop_free_ends

    mesh = meshes["cube_50"]
    lo, hi = np.asarray(mesh.info.bounds_min), np.asarray(mesh.info.bounds_max)
    h, depth = 0.5, 2.0
    body = BodyField(mesh.vertices, mesh.faces, Grid.for_bounds(lo, hi, h))
    body.ensure_depth(12.0)
    # Along the bisector of the edge x = lo, z = hi, at mid-y: find a point in skin
    # material by the blurred distance but more than the margin below by the exact one.
    t = np.linspace(0.5, 6.0, 400)
    line = np.column_stack([lo[0] + t, np.zeros_like(t), hi[2] - t])
    exact, blurred = -body.sample(line), -body.sample_inner(line)
    margin = FREE_END_VOXELS * h
    pick = np.flatnonzero((exact > depth + margin) & (blurred < depth))
    assert len(pick)  # the blur moves the inner face there
    end = line[pick[len(pick) // 2]]
    deep = np.array([0.0, 0.0, 25.0])
    edges = np.array([[end, deep]] + [[deep, np.array([x, 0.0, hi[2] - 1.0])] for x in (-5.0, 5.0)])
    out, n = drop_free_ends(edges, body, lambda p: np.full(len(p), depth))
    assert n == 0 and np.array_equal(out, edges)


@pytest.mark.parametrize("surface", ["perforated", "rib_lattice"])
def test_struts_stay_self_supporting_after_free_ends_go(meshes, monkeypatch, surface) -> None:
    """On generated self-supporting parts, the final struts need nothing more from the
    self-supporting pass: dropping free ends never leaves a node unheld."""
    from voronoi_engine import supports

    calls, final = [], {}
    real_hold, real_eval = pipeline.make_self_supporting, pipeline.make_evaluator

    def hold(edges, body, **kw):
        calls.append((body, kw))
        return real_hold(edges, body, **kw)

    def evaluator(edges, *a, **k):
        final["edges"] = edges
        return real_eval(edges, *a, **k)

    monkeypatch.setattr(pipeline, "make_self_supporting", hold)
    monkeypatch.setattr(pipeline, "make_evaluator", evaluator)
    for name in ("cube_50", "bracket_100"):
        calls.clear()
        generate(meshes[name], Settings(surface_style=surface, self_supporting=True,
                                        strut_diameter=4.0), "preview")
        body, kw = calls[-1]
        _, check = supports._one_pass(final["edges"], body, **kw)
        assert check.added_struts == check.added_drops == check.removed_nodes == 0, name
