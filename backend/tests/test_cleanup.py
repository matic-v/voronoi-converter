"""Clean-up: fins unfolded, mesh simplified within its tolerance, always a valid result."""

from __future__ import annotations

import numpy as np
import pytest

import voronoi_engine.cleanup as cleanup_module
from voronoi_engine import test_models
from voronoi_engine.cleanup import STRENGTHS, clean_up, count_fins, unfold_fins
from voronoi_engine.generate import generate
from voronoi_engine.mesh_io import load_stl
from voronoi_engine.repair import validate
from voronoi_engine.settings import Settings, field_metadata
from voronoi_engine.surface import SurfaceIndex


@pytest.fixture(scope="module")
def bracket():
    return load_stl(test_models.to_binary_stl(test_models.bracket()))


@pytest.fixture(scope="module")
def raw(bracket):
    """A final result without clean-up (perforated shell, smoothed)."""
    result = generate(bracket, Settings(surface_style="perforated", smoothness="smooth",
                                        cleanup="off"), "final")
    assert result.valid
    return result.vertices, result.faces


def test_setting() -> None:
    assert Settings().cleanup == "medium"
    meta = {m["key"]: m for m in field_metadata()}["cleanup"]
    assert meta["group"] == "print" and [o["value"] for o in meta["options"]] == [
        "off", "light", "medium", "strong"]


def test_unfolding_only_straightens(raw) -> None:
    v, f = raw
    before = count_fins(v, f, 120)
    after_v = unfold_fins(v, f, 120)
    assert before > 10  # the raw mesh has fins to remove (fewer since rounded inner faces)
    assert count_fins(after_v, f, 120) < 0.25 * before
    assert count_fins(after_v, f, 150) <= count_fins(v, f, 150)
    assert not validate(after_v, f)


@pytest.mark.parametrize("strength", ["light", "medium", "strong"])
def test_strengths_simplify_within_tolerance(raw, strength: str) -> None:
    v0, f0 = raw
    v, f, report = clean_up(v0, f0, strength, report=True)
    assert not validate(v, f)
    assert report.triangles_after == len(f) < 0.7 * len(f0)
    assert report.fins_after < 0.25 * report.fins_before
    # Typical change (99 % of the points) within the strength's tolerance; the largest
    # changes are the fin tips moving back, a few tenths of a millimetre.
    there = np.abs(SurfaceIndex(v0, f0, 0.5).signed_distance(v))
    back = np.abs(SurfaceIndex(v, f, 0.5).signed_distance(v0))
    assert np.percentile(np.r_[there, back], 99) <= STRENGTHS[strength].tolerance_mm
    assert max(there.max(), back.max()) < 0.5


def test_report_only_on_request(raw) -> None:
    """Counting fins measures every fold twice; the pipeline does not use the counts."""
    v, f, report = clean_up(*raw, "light")
    assert report is None


def test_stronger_means_fewer_triangles(raw) -> None:
    counts = [len(clean_up(*raw, s)[1]) for s in ("light", "medium", "strong")]
    assert counts[0] > counts[1] > counts[2]


def test_deterministic(raw) -> None:
    a = clean_up(*raw, "medium")
    b = clean_up(*raw, "medium")
    assert np.array_equal(a[0], b[0]) and np.array_equal(a[1], b[1])


def test_pipeline_uses_it_for_final_only(bracket) -> None:
    on = generate(bracket, Settings(), "final")
    off = generate(bracket, Settings(cleanup="off"), "final")
    assert on.valid and off.valid and len(on.faces) < len(off.faces)
    assert count_fins(on.vertices, on.faces, 120) < 0.25 * count_fins(off.vertices, off.faces, 120)
    preview_on = generate(bracket, Settings(), "preview")
    preview_off = generate(bracket, Settings(cleanup="off"), "preview")
    assert np.array_equal(preview_on.faces, preview_off.faces)


def test_falls_back_when_simplifying_breaks_the_mesh(bracket, monkeypatch) -> None:
    def broken(vertices, faces, epsilon):
        # A third triangle on an edge, to a new point: the kind of defect repair cannot fix.
        a, b, c = faces[0]
        tip = vertices[[a, b, c]].mean(axis=0) + 0.3
        return np.vstack([vertices, tip]), np.vstack([faces, [b, a, len(vertices)]])

    monkeypatch.setattr(cleanup_module, "simplify", broken)
    result = generate(bracket, Settings(surface_style="rib_lattice"), "final")
    assert result.valid
    assert any("only the folded triangles were straightened" in w for w in result.warnings)


# --- simplifying patch by patch ---------------------------------------------------------

def test_patches_simplify_about_as_much_as_one_piece(raw) -> None:
    v, f = raw
    whole_v, whole_f = cleanup_module.simplify(v, f, 1e-4, patch_faces=10 ** 9)
    cut_v, cut_f = cleanup_module.simplify(v, f, 1e-4, patch_faces=len(f) // 40)
    assert validate(whole_v, whole_f) == [] and validate(cut_v, cut_f) == []
    assert len(cut_f) < 1.15 * len(whole_f)
    # The patch borders are simplified by the shifted second pass, not left dense.
    once_v, once_f = cleanup_module._simplify_patches(v, f, 1e-4, len(f) // 40, 0.0)
    assert len(cut_f) < len(once_f)


def test_a_patch_left_broken_is_put_back(raw, monkeypatch) -> None:
    v, f = raw
    original = cleanup_module._simplify_patch
    calls = []

    def breaks_the_third(vertices, faces, epsilon):
        calls.append(len(faces))
        out_v, out_f = original(vertices, faces, epsilon)
        if len(calls) == 3:  # an edge in three triangles
            out_f = np.vstack([out_f, out_f[:1, [0, 2, 1]]])
        return out_v, out_f

    monkeypatch.setattr(cleanup_module, "_simplify_patch", breaks_the_third)
    out_v, out_f = cleanup_module._simplify_patches(v, f, 1e-4, len(f) // 40, 0.0)
    assert validate(out_v, out_f) == []
    assert len(out_f) < len(f)  # the other patches are still simplified


def test_snapping_moves_only_points_from_the_outer_surface() -> None:
    """A point a little inside the surface goes back onto it only if it came from the
    surface; the start of a rounded edge (just as close, but never on it) stays."""
    from voronoi_engine.body_field import BodyField
    from voronoi_engine.generate import _snap_to_envelope
    from voronoi_engine.grid import Grid

    cube = test_models.cube()  # 50 mm, centred on the origin
    lo, hi = cube.bounds[0] - 3.0, cube.bounds[1] + 3.0
    body = BodyField(np.asarray(cube.vertices), np.asarray(cube.faces), Grid.for_bounds(lo, hi, 1.0))
    top = cube.bounds[1][2]
    pulled_in = np.array([[0.0, 0.0, top - 0.03]])  # simplification moved it inward
    rounding = np.array([[10.0, 0.0, top - 0.03]])  # part of a rounding, never on top
    before = np.array([[0.2, 0.0, top], [10.0, 0.0, top - 0.03]])
    out = _snap_to_envelope(np.vstack([pulled_in, rounding]), body, before)
    np.testing.assert_allclose(out[0], [0.0, 0.0, top], atol=1e-9)
    np.testing.assert_allclose(out[1], rounding[0])
