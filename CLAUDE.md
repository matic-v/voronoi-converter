# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Voronoi Body Generator: a local app that loads an STL and generates a printable Voronoi
body (patterned skin + strut lattice) with the same outer envelope, for FDM printing.
`SPEC.md` is the requirement and source of truth: where it is unclear or silent, ask
before building. `DECISIONS.md` is a numbered log of every choice made (newest at the
bottom, with measured numbers and what was tried and dropped): read the relevant entries
before changing behaviour, and add an entry for each new decision. `README.md` documents
every setting for users and must match the behaviour.

## Commands

```bash
./start.sh                 # first run creates .venv, installs, builds the UI, serves http://127.0.0.1:8000
./start.sh --no-browser    # also: --port 8080; start.bat on Windows (both call scripts/start.py)
./start.sh --test          # full pytest suite (slow: ~40 min)
```

From `backend/` (the launcher creates `.venv` in the repository root):

```bash
../.venv/bin/python -m pytest -q tests/test_cleanup.py                       # one file
../.venv/bin/python -m pytest -q tests/test_smoothing.py -k struts_are_round  # one test
../.venv/bin/python -m voronoi_engine.export_schema   # after any change to settings.py
```

UI (`frontend/`): `npm run dev` (Vite on :5173, `/api` proxied to the server on :8000,
started with `./start.sh --no-browser`), `npm run build` (`tsc --noEmit` in strict mode,
then `vite build`). `frontend/dist/` is committed so the app runs without Node.js:
rebuild and commit it with UI changes.

Environment knobs: `VORONOI_THREADS` (limit cores), `VORONOI_MEMORY_MB` (memory budget).

## Architecture

- `backend/voronoi_engine/`: pure geometry (numpy, scipy, scikit-image, trimesh, pyfqmr).
  Must never import web code.
- `backend/voronoi_server/`: thin FastAPI layer. `app.py` holds the REST API (upload and
  validate models, edges and bed-face suggestion, generation jobs, export as STL / 3MF /
  settings JSON) and serves the built UI; `jobs.py` runs generation in background jobs
  with progress and cancel.
- `frontend/src/`: three.js viewport and a settings panel built entirely from the
  generated schema metadata.

**Settings** are defined only in the pydantic model `voronoi_engine/settings.py`; UI
metadata (group, label, unit, step, `show_if` visibility) sits in `json_schema_extra`.
`frontend/src/generated/settings.ts` is generated from it, and a test fails if it is stale.

**Pipeline** (`generate.py`, one function for preview and final; final uses a finer
voxel chosen in `grid.py` from Quality and the thinnest feature): signed distance of the
input on a voxel grid (`body_field.py`, cached per voxel size and bed orientation) →
skin field from the surface Voronoi pattern (`surface_pattern.py`) with kept-edge
members as walls of the pattern (`edge_members.py`) → interior struts (`lattice.py`,
`strut_field.py`, made self-supporting in `supports.py`, aimed at skin walls by
`skin_attach.py`) → thin-wall and narrow-gap closing (`thin_core.py`, `gap_fill.py`) →
`max(field, d)` so nothing leaves the envelope → loose fragments removed, marching cubes,
`fit_to_envelope` (`meshing.py`) → smoothing: subdivide and project each vertex onto the
zero level of `ExactField` (`smoothing.py`, `exact_field.py`) → clean-up: fin unfolding
and quadric simplification in parallel patches (`cleanup.py`) → weld as exported,
validate, repair our own defects only (`repair.py`) → printability warnings.

Invariants that span several files:

- **Grid and exact field must describe the same shape.** Every term built on the grid in
  `generate.py` has to be mirrored in `ExactField.__call__` (same radii, depths, order,
  and final-only steps). Terms computed on the grid (`BodyField.inner`, thin-wall extra
  depth, gap field) are stored on the grid and interpolated by the exact field.
  `test_smoothing.py` checks the agreement.
- **Features under about two voxels come out ragged.** In the final, rounding and blend
  are at least two voxels (`edge_rounding_range`, `blend_used`, through `min_h`); the
  preview uses the settings as set. Inner faces use a blurred distance; the outer surface
  keeps the exact distance, so dimensions do not change.
- **Every result is valid as exported:** watertight, manifold, consistent winding,
  positive volume, one body, checked after `weld_as_exported` (float32 coordinates).
  The input is never repaired: a broken STL is refused with a list of what is wrong.
- **Deterministic:** same input and settings give a byte-identical file on any number of
  cores. Parallel work goes through `parallel.run_chunks` (threads, each chunk writes its
  own slice) and `kd_workers()`; randomness only through seeded generators.
- **Every combination of surface style** (perforated, rib_lattice, embossed, none, solid)
  **and interior style** (struts, hollow, solid) must work, also with kept edges, grading,
  pointed holes, self-supporting struts, a solid base and a tilted bed face.

Tests use only models generated in code (`voronoi_engine/test_models.py`: cube, sphere,
bracket, filleted bracket, broken variants). To debug a visual artefact, measure first:
evaluate the exact field at mesh vertices (points more than 0.1 mm off), take
cross-sections of the field, and mesh the exact field on a much finer grid to tell a
problem of the shape from a problem of the meshing (see `DECISIONS.md` 159–162).

## Project agents

`.claude/agents/` holds `architect` (plans, read-only), `engineer` (implements, tests,
documents, commits), `reviewer` (reviews diffs against the invariants, read-only) and
`creative-solver` (alternative approaches when a fix has failed more than once, read-only).

## Workflow

For every feature or fix:
1. Engineer implements.
2. Reviewer reviews.
3. If VERDICT is NEEDS_WORK, send the issues back to the engineer and repeat.
4. Stop after 3 rounds max; if still failing, stop and summarize for me.

If the reviewer returns NEEDS_WORK on the same issue twice, stop iterating
and consult the creative-solver before the next attempt.

## Repository rules

- Work on a feature branch and commit there; merge to `main` only when the user approves.
- No licence file for now.
