# Dissect3D for Blender

A pure-Python Blender 5.0.1+ extension that verifies saved Dissect3D result bundles and imports them into your scene. Saved Result Import works completely offline (`bpy.app.online_access == False`) with zero background helper processes and needs no Dissect3D engine, CLI, or profile installed.

The primary release candidate targets Blender 5.0.1 on Windows x64; each additional platform is qualified separately before claiming support.

## Install

### Install from Disk (Offline)

1. Get `dissect3d-0.1.0.zip`, or [build it](#build-and-stage-a-local-repository). Do not unpack it.
2. In Blender, open **Edit → Preferences → Get Extensions**.
3. Open the top-right menu, choose **Install from Disk**, and select the ZIP.

### Static Remote Extension Repository

You can stage a static Blender 5.0 Remote Extension Repository index using `blender --command extension server-generate --repo-dir <repo_dir>`. After installing, Saved Result Import continues to work completely offline.

Saved result bundles and imported `.blend` geometry remain intact if you disable, upgrade, or uninstall the extension.

## Import a saved result

A saved result is a folder containing `manifest.json` and the declared mesh files. Keep them together on a local drive.

Open a bundle through any of three native entry points (all route through the same non-destructive verification preview):

- **3D Viewport Sidebar:** Press **N**, open the **Dissect3D** tab, and choose **Open Saved Result**.
- **Top Menu:** Choose **File → Import → Dissect3D Saved Result (.json)**.
- **Drag and Drop:** Drag `manifest.json` directly onto the 3D Viewport.

Before changing your scene, the sidebar displays the verified result identity, target scene and view layer, profile/format, part count, coordinate status, and any non-blocking manifest warnings. Cancelling or dismissing leaves the scene unchanged.

Choose **World Origin** (default) or **3D Cursor** placement, then confirm **Import Parts**. Every part lands in one Job Collection with minimal non-sensitive provenance properties (`dissect3d_result_id`, `dissect3d_manifest_sha256`, `dissect3d_profile`, `dissect3d_component_id`). One Blender **Undo** removes the entire import.

### Repeat imports and replacement

When the target scene already contains the same verified result:

- **Show Existing Collection** focuses the existing collection without mutating the scene.
- **Import Another Copy** adds a second independent collection.
- **Replace Existing Collection** atomically replaces only the owned parts of the chosen collection (bound by collection session UID, preserving unrelated artist objects and other copies) in one Blender **Undo** step. Legacy collections without component tags and collections shared across multiple scenes disable Replace with an explanation while keeping Show and Copy available.

### Asset Browser and Diagnostics

- **Mark Collection as Asset** (opt-in, off by default) marks an imported Job Collection for Blender's Asset Browser with safe non-sensitive tags and preview.
- **Copy / Save Redacted Diagnostic Summary** emits extension version, Blender build, OS/arch, capabilities, stage, error category, and safe profile/correlation IDs while excluding credentials, personal paths, images, and scene data.

### Supported profiles (0.1.0)

- **`result_publication.part-set-1.0` (OBJ):** Complete image/part-count results (`partcrafter.object@1.0`, `ref.image-to-parts-count@1.0`), up to 2,500,000 vertices and 5,000,000 faces per file within 256 MiB, preserving valid distinct-index zero-area faces while surfacing `zero_area_faces_preserved` warnings. Mask and segmentation results are rejected until later releases.
- **`result_publication.whole-mesh-1.0` (GLB):** Position-only GLB 2.0 (`embedded-position-triangles-glb-v1`, <= 1 MiB) imported via Blender's glTF importer (`import_scene_extras=False`), converting glTF `+Y up` to Blender `+Z up` while leaving scene units unchanged and noting unmeasured physical scale.
- **`result_publication.rp-0.1` (OBJ):** Single texture-free triangular OBJ (`positive-index-triangular-obj-v1`, <= 1 MiB).

Any unrecognized `required_features`, damaged/missing/unsafe file, or unsupported material/texture dependency fails closed before touching the scene.

## Development

### Source layout

- `extension/dissect3d/` — Unified pure-Python extension package:
  - `importers/` — Pure-Python offline verification and format registry (`manifest.py`, `obj.py`, `glb.py`, `bundle.py`); zero `bpy` dependency.
  - `core/` — Pure-Python shared utilities (`diagnostics.py`).
  - `blender/` — Thin `bpy` layer (`scene.py`, `saved_result_ui.py`).
- `tests/unit/` — Self-contained pure-Python unit tests (Python 3.11, stdlib only).

### Test

Run from the repository root (Ruff pinned via [uv](https://docs.astral.sh/uv/)):

```powershell
python -B -m unittest discover -s tests/unit
uvx ruff@0.17.7 format --check extension tests
uvx ruff@0.17.7 check extension tests
```

### Build and stage a local repository

Set `$blender` to your Blender 5.0.1 executable and `$repo` to an empty folder outside the repository:

```powershell
$zip = Join-Path $repo 'dissect3d-0.1.0.zip'
& $blender --command extension validate extension/dissect3d
& $blender --command extension build --source-dir extension/dissect3d --output-filepath $zip
& $blender --command extension validate $zip
& $blender --command extension server-generate --repo-dir $repo
```

## License

The extension, its tests, and this README are licensed under the [GNU General Public License, version 3 or later](LICENSE). Copyright 2026 Patompongbig.
