"""The generation pipeline: input mesh + settings -> output mesh.

Preview and final run the same code at different voxel sizes.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, MutableMapping

import numpy as np
from scipy import ndimage

from .body_field import BodyField
from .grading import Grading, scale_range
from .grid import PREVIEW_MIN_VOXELS_ACROSS, Grid, Mode, Resolution, choose_resolution, slabs
from .lattice import interior_edges
from .mesh_io import LoadedMesh
from .orientation import oriented
from .meshing import extract_mesh, fit_to_envelope, keep_largest_body, signed_volume
from .printability import printability_warnings
from .parallel import kd_workers
from .progress import Job
from .cleanup import STRENGTHS, clean_up, unfold_fins
from .repair import repair, validate, weld_as_exported
from .edge_members import (blend_used, edge_distance, edge_rounding_range, member_depth, member_field, member_in_skin,
                           member_lateral, member_reach, rounding_near_edges)
from .exact_field import ExactField
from .settings import SMOOTHING_LEVELS, Settings
from .smoothing import MAX_TRIANGLES, allowed_levels, max_triangles, smooth
from .skin_attach import ANCHOR_DEPTH, ZONE_FRACTION, attach_edges_to_skin, drop_free_ends
from .supports import make_self_supporting
from . import gap_fill
from .thin_core import FILL_VOXELS, extra_depth, sample_extra
from .printability import MIN_FEATURE_NOZZLES
from .strut_field import make_evaluator, smooth_max, smooth_min, strut_field, strut_margin
from .surface_pattern import (SurfacePattern, pointed_tops, prepare_pointed_tops,
                              surface_seeds)

# Independent random streams, so the surface pattern does not change when the
# interior style does (and the other way round).
INTERIOR_STREAM, SURFACE_STREAM = 1, 2
# Corner rounding of the Voronoi cells, as a fraction of the surface cell size.
HOLE_ROUNDING = 0.3
RECESS_ROUNDING = 0.15


class GenerationError(Exception):
    """Generation cannot produce a result; the message is written for the user."""


@dataclass
class GenerationResult:
    vertices: np.ndarray  # (V, 3) float64
    faces: np.ndarray  # (F, 3) int64
    mode: Mode
    voxel_mm: float
    grid_shape: tuple[int, int, int]
    seconds: float
    fragments_removed: int
    quality_capped: bool
    valid: bool
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def info(self) -> dict[str, Any]:
        lo, hi = self.vertices.min(axis=0), self.vertices.max(axis=0)
        return {
            "mode": self.mode,
            "voxel_mm": self.voxel_mm,
            "grid_shape": list(self.grid_shape),
            "size_mm": [float(v) for v in hi - lo],
            "bounds_min": [float(v) for v in lo],
            "bounds_max": [float(v) for v in hi],
            "triangles": int(len(self.faces)),
            "vertices": int(len(self.vertices)),
            "volume_mm3": signed_volume(self.vertices, self.faces),
            "seconds": round(self.seconds, 3),
            "fragments_removed": self.fragments_removed,
            "quality_capped": self.quality_capped,
            "valid": self.valid,
            "problems": self.problems,
            "warnings": self.warnings,
        }


# Struts were placed but none is left once they are fitted to an open skin (all of them
# lay in or beyond it), or once they are made self-supporting (long flat bridges and
# nodes nothing can hold were removed): the result is the skin alone.
_NO_STRUTS_LEFT = ("No struts are left inside the part: the skin takes up all the room the "
                   "struts had, so the result is the skin only. Use a smaller interior cell "
                   "size or a thinner skin.")
_NO_STRUTS_FREE_ENDS = ("No struts are left inside the part: every strut ended below the "
                        "skin with nothing else holding it, so the result is the skin only. Use "
                        "a smaller interior cell size or a thinner skin.")
FREE_END_ROUNDS = 3  # free ends dropped and the struts held again, at most this often
_NO_STRUTS_SELF_SUPPORTING = ("No struts are left once they are made self-supporting, so the "
                              "result is the skin only. Use a smaller interior cell size, or "
                              "raise Max overhang angle or Max bridge length.")


def generate(mesh: LoadedMesh, settings: Settings, mode: Mode = "preview",
             cache: MutableMapping[float, BodyField] | None = None,
             job: Job | None = None) -> GenerationResult:
    """Build the output mesh. `cache` (field_cache_key -> BodyField) lets repeated calls
    for the same input mesh skip the body distance field."""
    job = job or Job()
    started = time.perf_counter()
    warnings: list[str] = []
    mesh = oriented(mesh, settings.bed_normal)  # print orientation: +Z is up from here on

    surface, interior = settings.surface_style, settings.interior_style
    warnings += printability_warnings(settings)

    resolution = choose_resolution(mesh.info.size_mm, settings, mode)
    h, capped = resolution.voxel_mm, resolution.capped
    warnings += _resolution_warnings(resolution, mode)
    lo, hi = np.asarray(mesh.info.bounds_min), np.asarray(mesh.info.bounds_max)
    grid = Grid.for_bounds(lo, hi, h)
    job.report(0.02, "Measuring the body")
    cache_key = field_cache_key(h, settings)
    body = cache.get(cache_key) if cache is not None else None
    if body is None:
        body = BodyField(mesh.vertices, mesh.faces, grid, job.sub(0.02, 0.35))
        if cache is not None:
            cache[cache_key] = body
    d = body.sdf

    job.report(0.35, "Building the skin")
    # Final: rounding and blend radius at least two voxels (smaller ones come out
    # saw-toothed). The preview shows them as set: on its coarse grid the minimum would
    # turn every joint into a blob.
    min_h = h if mode == "final" else 0.0
    blend = blend_used(settings, min_h)
    grading = Grading(settings, lo, hi, body)
    _, thickest = scale_range(settings, "thickness")
    cell_range = scale_range(settings, "cell_size")
    cell_scale = grading.cell_scale if grading.cells else None

    # Skin. Its depth is the shell thickness (the rib width for B), times the grading.
    skin, pattern, evaluator, skin_depth, band = None, None, None, np.float32(0.0), None
    extra = None  # extra skin depth where the skins of a thin wall nearly meet (thin_core)
    # Edges of a patterned skin (rib edges, hole rims, recess edges) are rounded.
    # At least two voxels (edge_rounding_range): smaller roundings come out saw-toothed.
    rounding = edge_rounding_range(settings, min_h)[0] if surface in ("perforated", "rib_lattice", "embossed") else 0.0
    rounding_wide = rounding
    # Kept edges: distance to them on the grid. With a patterned skin the skin draws them
    # (they are walls of its pattern); otherwise they are added after the interior.
    keep_edges, to_edges, keep_reach = None, None, 0.0
    if settings.keep_edges:
        model_edges = mesh.edges
        if max(settings.keep_edges) >= model_edges.count:
            raise GenerationError(
                f"The kept edges in these settings do not match this model (it has "
                f"{model_edges.count} edges to pick). Clear the kept edges, or load the model "
                "the settings were saved for.")
        segments = model_edges.segments_of(settings.keep_edges)
        keep_reach = member_reach(settings, h, edge_rounding_range(settings, min_h)[1])
        zero = np.zeros(len(segments))
        keep_edges = edge_distance(segments, h, keep_reach)  # blended only where pieces bend
        to_edges = strut_field(grid, d, segments, zero, 0.0, evaluator=keep_edges, margin=keep_reach)

    if surface != "none":
        nominal = settings.rib_width if surface == "rib_lattice" else settings.shell_thickness
        thickness_scale = grading.thickness_scale_on_grid(grid, d)
        skin_depth = np.float32(nominal) * thickness_scale
        if not (surface == "solid" and interior == "solid"):
            body.ensure_depth(nominal * thickest + blend + 2 * h + rounding_wide + FILL_VOXELS * h)
            if interior != "solid":  # close (or open) gaps between the skins of thin walls
                extra = extra_depth(body, skin_depth, rounding_wide + 2 * h,
                                    max_thinning=max_thinning(settings, skin_depth, surface))
                if extra is not None and extra.min() < -THINNED_REPORT_MM:
                    warnings.append(_thinned_skin_warning(extra, skin_depth, grid, body, mode))
            skin, pattern, band = _skin_field(surface, settings, body,
                                              skin_depth if extra is None else skin_depth + extra,
                                              thickness_scale, grading,
                               cell_range, job.sub(0.35, 0.42),
                               to_edges if member_in_skin(surface) else None, keep_reach, min_h)
    if member_in_skin(surface):
        to_edges = None  # drawn by the skin; free the memory

    if interior == "solid":
        if skin is None or surface == "solid":
            solid = d.copy()
        else:  # patterned skin on a solid core that starts below the skin
            inner = body.inner  # faces inside the part: blurred distance (BodyField.inner)
            solid = np.minimum(skin, inner + skin_depth)
            if rounding > 0 and band is not None:  # round the bottoms of the pockets
                core = inner[band] + _part(skin_depth, band, grid.shape)
                solid[band] = smooth_min(skin[band], core, rounding)
    elif interior == "struts":
        job.report(0.42, "Placing struts")
        radius = settings.strut_diameter / 2.0
        rng = np.random.default_rng([settings.random_seed, INTERIOR_STREAM])
        edges = interior_edges(body, lo, hi, settings.interior_cell_size,
                               reach=radius * thickest + h, rng=rng,
                               scale=cell_scale, scale_range=cell_range,
                               stretch=settings.cell_stretch if settings.self_supporting else 1.0)
        if len(edges) == 0:
            if skin is None:
                raise GenerationError(
                    "No struts fall inside the part. Use a smaller interior cell size or add a skin.")
            warnings.append("No struts fall inside the part: the interior cell size is too large.")
        if surface in ("perforated", "rib_lattice") and pattern is not None and len(edges):
            # An open skin has holes: aim every strut that reaches the skin at the
            # nearest wall or rib, so that it ends on material instead of in a hole.
            def depth_at(points: np.ndarray) -> np.ndarray:
                return nominal * grading.thickness_scale(points)

            # Under an opening the skin counts as deeper (ZONE_FRACTION of a strut radius
            # plus the blend radius): a node there would show through the hole as a knob.
            edges, attached = attach_edges_to_skin(
                edges, body, pattern, depth_at, strut_radius=radius * thickest,
                zone=ZONE_FRACTION * (radius * thickest + blend),
                skin_value=lambda points, skin=skin: ndimage.map_coordinates(
                    skin, grid.to_index(points).T, order=1, mode="nearest"))
            if len(edges) == 0:  # every strut lay in or beyond the skin
                warnings.append(_NO_STRUTS_LEFT)
            elif attached == 0:
                warnings.append("No strut reaches the skin: the interior lattice is not "
                                "connected to it. Use a smaller interior cell size.")
        def hold(edges: np.ndarray) -> np.ndarray:
            """Every node held from below, no long flat bridges (print without supports)."""
            edges, support = make_self_supporting(
                edges, body, overhang_deg=settings.overhang_angle, max_bridge=settings.max_bridge,
                reach=settings.interior_cell_size * cell_range[1] * settings.cell_stretch,
                strut_radius=radius * thickest,
                # Deeper where thin walls were closed (thin_core); the skin material itself
                # is checked with skin_value.
                skin_depth=None if surface == "none" else float(
                    nominal * thickest + (0.0 if extra is None else max(float(extra.max()), 0.0))),
                bed_z=lo[2],
                skin_value=None if skin is None else (
                    lambda points, skin=skin: ndimage.map_coordinates(
                        skin, grid.to_index(points).T, order=1, mode="nearest")))
            unsupported[0] = support.unsupported
            return edges

        unsupported = [0]
        if settings.self_supporting and len(edges):
            job.report(0.44, "Making the struts self-supporting")
            edges = hold(edges)
            if len(edges) == 0:
                if skin is None:
                    raise GenerationError(
                        "No struts are left inside the part once they are made self-supporting. "
                        "Use a smaller interior cell size or add a skin.")
                warnings.append(_NO_STRUTS_SELF_SUPPORTING)
        if surface in ("perforated", "rib_lattice") and pattern is not None and len(edges):
            # A strut end hanging below the skin shows as a knob in an opening (entry 177).
            def inner_face(points: np.ndarray) -> np.ndarray:
                return nominal * grading.thickness_scale(points) + sample_extra(extra, grid, points)

            for _ in range(FREE_END_ROUNDS):
                edges, dropped = drop_free_ends(edges, body, inner_face)
                if dropped == 0 or not settings.self_supporting or len(edges) == 0:
                    break
                # A dropped strut may have been the leg a node above stood on: hold the
                # struts again (supports counts an end within a strut radius below the
                # skin's inner face as resting on it; this step does not).
                edges = hold(edges)
            if len(edges) == 0:
                warnings.append(_NO_STRUTS_FREE_ENDS)
        if unsupported[0]:
            warnings.append(
                f"{unsupported[0]} strut node(s) could not be held from below (nothing "
                "under them inside the part) and will need support when printing. A skin, a "
                "solid base or another bed face avoids this.")
        # Radius at both ends of every strut (it tapers linearly when thickness is graded).
        end_radius = radius * grading.thickness_scale(edges.reshape(-1, 3)).reshape(-1, 2)
        evaluator = make_evaluator(edges, end_radius, blend, h)  # None without struts
        solid = strut_field(grid, d, edges, end_radius, blend, job.sub(0.45, 0.72),
                            evaluator=evaluator)
        # Whole-grid arithmetic slab by slab (grid.slabs): same values, a slab of
        # temporaries instead of half a dozen full grids.
        inner = body.inner if surface in ("perforated", "rib_lattice", "embossed") else None
        emboss = np.float32(settings.emboss_depth)
        for s in slabs(grid.shape):
            depth_s = _part(skin_depth, s, grid.shape)
            if surface in ("perforated", "rib_lattice"):
                # An open skin would let strut ends poke out through its holes: stop the
                # struts half-way into the skin, where they still merge with its material.
                # The cut is rounded like a strut joint: a sharp cut shows in the openings.
                solid[s] = smooth_max(solid[s], inner[s] + np.float32(0.5) * depth_s, blend)
            elif surface == "embossed":
                # End the struts half-way between the recess floor and the shell's inner
                # face: inside the floor material, so their blend never shows on the floor.
                solid[s] = smooth_max(solid[s], inner[s] + emboss + np.float32(0.5) * (depth_s - emboss),
                                      blend)
            if skin is not None:  # struts merge into the skin with the same fillet as strut joints
                solid[s] = smooth_min(skin[s], solid[s], blend)
        del inner
    elif skin is not None:
        solid = skin
    else:
        raise GenerationError(
            "Surface style None with interior style Hollow leaves nothing to generate. "
            "Choose a skin or an interior."
        )
    del skin

    if to_edges is not None and not member_in_skin(surface):
        # Kept edges as members of the lattice (a strut along the edge), joined like a strut.
        job.report(0.72, "Adding struts along the kept edges")
        depth_e = member_depth(settings)
        nodes = np.nonzero((to_edges < keep_reach)
                           & (d > -(depth_e + 2 * h + rounding + blend)) & (d < 2 * h))
        members = member_field(d[nodes].astype(np.float64), to_edges[nodes].astype(np.float64),
                               settings.keep_width, depth_e, rounding)
        solid[nodes] = smooth_min(solid[nodes], members, blend)
    del to_edges

    if settings.solid_base_thickness > 0:
        # Flat solid layer at the bottom of the part, for bed adhesion.
        z = grid.origin[2] + np.arange(grid.shape[2]) * h
        base = (z - (lo[2] + settings.solid_base_thickness)).astype(np.float32)
        solid = np.minimum(solid, base.reshape(1, 1, -1))
    # Final: close gaps in the material narrower than the grid can draw (gap_fill), in
    # the skin layer only: inside, between struts, a filler would add overhangs.
    gaps = None
    # A solid skin on a solid interior is the whole body: there is nothing to close.
    if mode == "final" and surface != "none" and not (surface == "solid" and interior == "solid"):
        skin_layer = nominal * thickest + FILL_VOXELS * h + rounding + 2 * h
        gaps = gap_fill.narrow_gaps(solid, (d < 0) & (d > -skin_layer), h)
    # Where there is no gap the filler only moves where marching cubes puts its points
    # (the shape is the same): eased values suit a smoothed final, plain ones an
    # unsmoothed one (gap_fill.apply). The exact field exists only when smoothing.
    smoothed = mode == "final" and SMOOTHING_LEVELS[settings.smoothness] > 0
    solid = gap_fill.apply(solid, gaps, h, everywhere=smoothed)
    solid = np.maximum(solid, d)  # never outside the original envelope

    job.report(0.72, "Removing loose fragments")
    fragments = keep_largest_body(solid, h)
    if not (solid < 0).any():
        raise GenerationError(
            "The result is empty: the features are too thin for the part at this detail level."
        )

    job.report(0.75, "Meshing")
    vertices, faces = extract_mesh(solid, grid)
    del solid
    job.report(0.82, "Fitting to the original surface")
    # The preview only moves stray vertices back; the final also refines concave edges.
    vertices, faces = fit_to_envelope(vertices, faces, body, passes=2 if mode == "final" else 0)
    wanted_levels = SMOOTHING_LEVELS[settings.smoothness] if mode == "final" else 0
    levels = allowed_levels(len(faces), wanted_levels)
    if levels < wanted_levels:
        warnings.append(_smoothness_reduced_warning(settings, len(faces), wanted_levels, levels))
    if levels:
        exact = ExactField(
            settings, body, grading, pattern, evaluator, strut_margin(blend, h),
            lo[2] + settings.solid_base_thickness if settings.solid_base_thickness > 0 else None,
            exact_depth=(nominal * thickest + 2 * h + rounding_wide + FILL_VOXELS * h)
            if surface != "none" else 0.0,
            keep=keep_edges, keep_rounding=rounding, extra=extra, gaps=gaps)
        vertices, faces = smooth(vertices, faces, exact, levels, h, job.sub(0.85, 0.95))
        # Whatever the projection did, nothing may end outside the original envelope.
        vertices, faces = fit_to_envelope(vertices, faces, body, passes=0)
    body.release_inner()  # nothing samples it from here on
    if mode == "final" and settings.cleanup != "off":
        vertices, faces = _clean_up(vertices, faces, body, settings.cleanup,
                                    job.sub(0.95, 0.98), warnings)
    job.report(0.98, "Checking the result")
    vertices, faces, _ = weld_as_exported(vertices, faces)
    problems = validate(vertices, faces)
    if problems:  # repair our own defects; if that fails the result must not be exported
        job.report(0.97, "Repairing the mesh")
        vertices, faces, repairs = repair(vertices, faces)
        remaining = validate(vertices, faces)
        if repairs and not remaining:
            warnings.append("Mesh defects were repaired automatically: " + "; ".join(repairs) + ".")
        problems = remaining
    if fragments:
        warnings.append(f"{fragments} floating fragment{'s' if fragments != 1 else ''} removed.")
    job.report(1.0, "Done")
    return GenerationResult(
        vertices=vertices, faces=faces, mode=mode, voxel_mm=h, grid_shape=grid.shape,
        seconds=time.perf_counter() - started, fragments_removed=fragments,
        quality_capped=capped, valid=not problems, problems=problems, warnings=warnings,
    )


ON_ENVELOPE_MM = 1e-5  # a point this close to the input surface lies on it


def _snap_to_envelope(vertices: np.ndarray, body, before: np.ndarray) -> np.ndarray:
    """Simplifying puts a kept point where it best fits the triangles it replaces, which
    on the part's outer surface can be a few hundredths of a millimetre inside it. Put
    such points back onto the surface, so the part's dimensions stay exact.

    Only points that come from the outer surface are moved: their nearest point before
    clean-up (`before`) was on it. A rounded edge curving away from the surface is also
    a few hundredths inside near the surface; moving those points flattened the start of
    every rounding into a jagged ledge."""
    from scipy.spatial import cKDTree

    reach = min(0.1, 0.25 * body.grid.h)
    near = np.nonzero(body.sample(vertices) > -2 * reach)[0]
    if len(near) == 0:
        return vertices
    distance, closest, _ = body.surface.closest(vertices[near], k=8)
    inside = (distance < 0) & (distance > -reach)
    if not inside.any():
        return vertices
    near, closest = near[inside], closest[inside]
    candidates = np.nonzero(body.sample(before) > -4 * reach)[0]
    if len(candidates) == 0:
        return vertices
    on_surface = body.surface.signed_distance(before[candidates], k=8) > -ON_ENVELOPE_MM
    _, nearest = cKDTree(before[candidates]).query(vertices[near], k=1, workers=kd_workers())
    from_surface = on_surface[nearest]
    vertices = vertices.copy()
    vertices[near[from_surface]] = closest[from_surface]
    return vertices


def _clean_up(vertices, faces, body, strength: str, job: Job, warnings: list[str]):
    """Unfold fins and simplify. The result must pass the same checks as the mesh it
    replaces; if it does not (even after repair, and with less simplification), the fins
    are only unfolded, and if
    even that fails, the mesh is used as it was."""

    def acceptable(v, f):
        v = _snap_to_envelope(v, body, vertices)
        # Simplifying may shift a point outward, or bridge a concave edge of the part with a
        # large triangle: the same fit as after meshing splits such triangles at the edge.
        v, f = fit_to_envelope(v, f, body, passes=2)
        welded_v, welded_f, _ = weld_as_exported(v, f)
        if not validate(welded_v, welded_f):
            return v, f
        fixed_v, fixed_f, repairs = repair(welded_v, welded_f)
        if repairs and not validate(fixed_v, fixed_f):
            warnings.append("Mesh defects were repaired automatically: " + "; ".join(repairs) + ".")
            return fixed_v, fixed_f
        return None

    # A rare collapse leaves a defect (an edge in three triangles); simplifying a little
    # less moves the collapses and almost always avoids it. Still deterministic.
    for attempt, scale in enumerate((1.0, 0.5, 0.25)):
        cleaned_v, cleaned_f = clean_up(vertices, faces, strength,
                                        job.sub(attempt / 3, (attempt + 1) / 3), scale)[:2]
        result = acceptable(cleaned_v, cleaned_f)
        if result is not None:
            return result
    result = acceptable(unfold_fins(vertices, faces, STRENGTHS[strength].fin_angle), faces)
    if result is not None:
        warnings.append("Clean-up could not simplify this mesh safely; only the folded "
                        "triangles were straightened.")
        return result
    warnings.append("Clean-up was skipped: it would have left mesh defects.")
    return vertices, faces


# Thin walls of an open skin (A, B): where the gap between the two sides' skins is too
# narrow for the grid, the skin may be made shallower to open the gap, but stays at
# least this fraction of its depth and at least the printable minimum (3 x nozzle). The
# struts' anchors lie at ANCHOR_DEPTH of the set depth: at this floor exactly on the
# thinned skin's inner face; the struts are cut at half the depth (skin_attach), so they
# still overlap the skin by 0.1 of its depth and stay joined to it.
MIN_THINNED_SKIN = ANCHOR_DEPTH
THINNED_REPORT_MM = 0.05  # thinner than this is not reported


def max_thinning(settings: Settings, skin_depth, surface: str):
    """How much shallower the skin may be made to open a narrow gap in a thin wall (a
    number or a grid, like `skin_depth`), or None: only an open skin shows that gap
    through its openings; a closed one (C, solid) keeps closing it."""
    if surface not in ("perforated", "rib_lattice"):
        return None
    keep = np.maximum(MIN_THINNED_SKIN * skin_depth, MIN_FEATURE_NOZZLES * settings.nozzle_diameter)
    return np.clip(skin_depth - keep, 0.0, None).astype(np.float32)


def _thinned_skin_warning(extra: np.ndarray, skin_depth, grid, body, mode: Mode) -> str:
    """Where and by how much the skin was made thinner than set to open narrow gaps. The
    preview's voxel is coarser than the final's and does not follow Quality, so which
    gaps are narrow differs: the preview says so instead of predicting the final."""
    thinned = (extra < -THINNED_REPORT_MM) & (body.sdf < 0)
    box = tuple(slice(i.min(), i.max() + 1) for i in np.nonzero(thinned))  # label only there
    _, places = ndimage.label(thinned[box], structure=np.ones((3, 3, 3), dtype=bool))
    worst = np.unravel_index(np.argmin(np.where(thinned, extra, 0.0)), extra.shape)
    depth = float(np.broadcast_to(skin_depth, extra.shape)[worst])
    at = grid.points(tuple(np.array([i]) for i in worst))[0]
    where = (f"in {places} thin wall area{'s' if places != 1 else ''}, by up to "
             f"{-float(extra[worst]):.2f} mm ({depth + float(extra[worst]):.2f} mm instead of "
             f"{depth:.2f} mm, near x {at[0]:.0f}, y {at[1]:.0f}, z {at[2]:.0f} mm in print "
             "orientation)")
    if mode != "final":
        return (f"In this preview the skin was made thinner than set {where}: on the "
                "preview's coarser grid the gap between the skins of the two sides was too "
                "narrow to come out clean, so it was opened. The final uses a finer grid and "
                "decides this again; it may thin other places or none.")
    return (f"The skin was made thinner than set {where}: there the gap between the skins "
            "of the two sides was too narrow to come out clean, so it was opened. A thinner "
            "skin or a finer quality avoids this.")


def _smoothness_reduced_warning(settings: Settings, triangles: int, wanted: int, used: int) -> str:
    names = {0: "Off", 1: "Smooth", 2: "Extra smooth"}
    limit = max_triangles()
    reason = ("the limit for this computer's memory" if limit < MAX_TRIANGLES
              else "the limit (larger files are hard for slicers)")
    text = (f"Smoothness was reduced from {names[wanted]} to {names[used]}: {names[wanted]} would "
            f"give {triangles * 4 ** wanted / 1e6:.1f} million triangles, more than {limit / 1e6:.0f} "
            f"million, {reason}. The result has {triangles * 4 ** used / 1e6:.1f} million triangles.")
    if settings.quality != "draft":
        text += (f" With Draft quality there are fewer triangles before smoothing, so "
                 f"{names[wanted]} may fit.")
    return text


def opening_inradius(pattern: SurfacePattern, settings: Settings) -> np.ndarray:
    """Radius of the circle that fits in each seed's opening (hole or gap between ribs)."""
    half_gap = 0.5 * pattern.neighbour
    if settings.surface_style == "perforated":
        return half_gap * settings.hole_size / 100.0
    return np.clip(half_gap - 0.5 * settings.rib_width, 0.0, None)


def field_cache_key(h: float, settings: Settings) -> tuple:
    """Key of the body distance field: it depends on the voxel size and the orientation."""
    return (h, tuple(settings.bed_normal))


def _resolution_warnings(resolution: Resolution, mode: Mode) -> list[str]:
    feature, h = resolution.feature_mm, resolution.voxel_mm
    if mode == "preview":
        if resolution.voxels_across_feature < PREVIEW_MIN_VOXELS_ACROSS - 1e-6:
            return [f"The preview ({h:g} mm voxels) is too coarse to show the thinnest feature "
                    f"({feature:.2f} mm) properly; it may look broken. Generate final to see it."]
        return []
    if resolution.limited_by is None:
        return []
    reason = ("the memory budget" if resolution.limited_by == "memory"
              else "the limit of this quality level")
    advice = ("" if resolution.limited_by == "memory"
              else " A higher quality allows more detail.")
    return [f"Detail was limited by {reason}: {h:g} mm voxels instead of {resolution.wanted_mm:.2g} mm, "
            f"about {resolution.voxels_across_feature:.1f} voxels across the thinnest feature "
            f"({feature:.2f} mm). Thin features may be rough or break.{advice}"]


def _part(value, index, shape: tuple[int, int, int]):
    """`value` (a number, or an array that broadcasts against the grid, such as a
    thickness graded along one axis) at grid nodes or a slab `index`."""
    return np.broadcast_to(value, shape)[index] if np.ndim(value) else value


def with_kept_edges(wall: np.ndarray, d: np.ndarray, to_edge: np.ndarray, settings: Settings,
                    depth, reach: float, rounding, blend: float) -> np.ndarray:
    """Pattern walls plus the kept-edge members, joined with the blend radius like rib
    joints. `rounding` is a number or one radius per point (rounding_near_edges). Shared
    by the voxel grid and the exact field."""
    close = to_edge < reach
    if not close.any():
        return wall
    wall = wall.copy()
    depth_close = depth[close] if np.ndim(depth) else depth
    rounding_close = rounding[close] if np.ndim(rounding) else rounding
    lateral = member_lateral(np.asarray(d[close], np.float64), np.asarray(to_edge[close], np.float64),
                             settings.keep_width, depth_close, rounding_close)
    wall[close] = smooth_min(wall[close], lateral.astype(wall.dtype), blend)
    return wall


def _skin_field(surface: str, settings: Settings, body: BodyField, depth, thickness_scale,
                grading: Grading, cell_range: tuple[float, float], job: Job,
                to_edges: np.ndarray | None = None, keep_reach: float = 0.0,
                min_h: float = 0.0):
    """Field of the skin (negative in material) for every surface style except None.

    Returns (skin field, surface pattern or None, band): the band holds the grid nodes
    where the pattern was evaluated. `depth` and `thickness_scale` are numbers, or
    arrays over the grid when the thickness is graded. With `to_edges` (distance to the
    kept edges on the grid) the kept edges are drawn as walls of the pattern.
    """
    d, grid, h = body.sdf, body.grid, body.grid.h
    # Between the surface and its inward offset. The offset uses the blurred distance
    # (BodyField.inner), so it has no sharp folds where the nearest face changes.
    inner = body.inner
    shell = np.maximum(d, -(inner + depth))
    if surface == "solid":
        return shell, None, None

    cell = settings.surface_cell_size
    rounding = edge_rounding_range(settings, min_h)[0]
    rng = np.random.default_rng([settings.random_seed, SURFACE_STREAM])
    seeds = surface_seeds(body.surface.tri, cell, rng,
                          scale=grading.cell_scale if grading.cells else None,
                          scale_range=cell_range)
    if len(seeds) < 4:
        raise GenerationError(
            "The surface cell size is too large for this part: fewer than 4 cells fit on it. "
            "Use a smaller surface cell size.")
    pattern = SurfacePattern(seeds)
    job.report(0.3, "Building the skin")

    # The pattern is only needed in the skin band (plus a margin for interpolation and
    # for the edge rounding). Outside it the skin is just the shell.
    widest = edge_rounding_range(settings, min_h)[1] if to_edges is not None else rounding
    band = np.nonzero((d > -(depth + 2 * h + widest)) & (d < 2 * h))
    points = grid.points(band)
    # Cell corners are rounded in proportion to the local cell size.
    local_cell = cell * grading.cell_scale(points, depth=np.clip(-d[band], 0.0, None))
    at = lambda value: value[band] if np.ndim(value) == 3 else value  # noqa: E731
    shell_band = shell[band]
    # Holes only (A): the openings of a rib lattice fill nearly the whole cell, so a pointed
    # top there would fill each cell with a solid gable and hide the ribs.
    pointed = settings.pointed_holes and surface == "perforated"
    if pointed:
        prepare_pointed_tops(pattern, body.surface.closest(pattern.seeds, k=6)[2])
    if surface == "perforated":
        # Holes: each cell scaled about its seed to the hole size, corners rounded.
        fraction = settings.hole_size / 100.0
        wall = pattern.wall_distance(points, HOLE_ROUNDING * fraction * local_cell,
                                     inset=1.0 - fraction)
        if pointed:  # no flat ceilings on steep walls: print without support
            wall = pointed_tops(pattern, points, wall, opening_inradius(pattern, settings),
                                settings.overhang_angle)
    else:
        half_width = 0.5 * settings.rib_width * at(np.broadcast_to(thickness_scale, grid.shape)
                                                   if np.ndim(thickness_scale) else thickness_scale)
        if surface == "rib_lattice":
            # Ribs: within half a rib width of a cell wall; the blend radius fillets rib joints.
            wall = pattern.wall_distance(points, blend_used(settings, min_h)) - half_width
        else:
            # Embossed: closed shell; cell interiors are recessed from the outside, and
            # the corner between recess floor and rib side is filleted.
            wall = pattern.wall_distance(points, RECESS_ROUNDING * local_cell) - half_width
    if to_edges is not None:
        # Next to kept edges the rounding is at least two voxels (edge_rounding_range).
        rounding = rounding_near_edges(to_edges[band], settings, min_h)
        wall = with_kept_edges(wall, inner[band], to_edges[band], settings, at(
            np.broadcast_to(depth, grid.shape) if np.ndim(depth) else depth), keep_reach, rounding,
            blend_used(settings, min_h))
    if surface == "embossed":
        wall = smooth_min(wall, d[band] + np.float32(settings.emboss_depth), rounding)
    # Shell minus holes / cells: the edges where they meet are rounded.
    shell[band] = smooth_max(shell_band, wall, rounding)
    return shell, pattern, band
