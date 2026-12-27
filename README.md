# Dissect3D Saved Result

A Blender extension that checks a saved Dissect3D result and imports its parts into your scene. It works offline and needs no other Dissect3D software.

The verified configuration is Blender 5.0.1 on Windows 10 22H2 x64.

## Install

1. Get `dissect3d_saved_result-0.1.0.zip`, or [build it](#build). Do not unpack it.
2. In Blender, open **Edit → Preferences → Get Extensions**.
3. Open the menu at the top right, choose **Install from Disk**, and select the ZIP.

Blender does not update extensions installed from disk. Saved results and imported parts stay in place if you uninstall the extension.

## Import a saved result

A saved result is a folder that contains `manifest.json` and the OBJ files it lists. Keep them together on a local drive.

1. In the 3D Viewport, press **N** to show the sidebar and open the **Dissect3D** tab.
2. Choose **Open Saved Result** and select the result's `manifest.json`. The extension checks every required file without changing your scene.
3. Check the target scene and the number of parts, then choose **Import Parts**. The parts appear in one new collection. One Undo removes them all.

If the scene already contains the result, choose **Show Existing Collection** to find it or **Import Another Copy** to add it again.

### What can be imported

- Complete results generated from an image and a number of parts, in the `result_publication.part-set-1.0` format with one OBJ mesh for each part. Results from part masks or segmentation are not supported yet.
- Results that leave their axes, units, scale and handedness undeclared. Coordinates are imported as saved, and your scene units do not change.
- Meshes without materials or textures. UV coordinates, normals and vertex colors are kept.

A result is rejected with a reason if a file is missing, damaged or unsupported. Nothing is imported in that case. OBJ files that use materials, repeated faces or continued lines are not supported.

## Development

### Source layout

- `extension/dissect3d_saved_result/` is the current offline importer baseline (`manifest.py`, `obj.py`, `bundle.py` check results without Blender; `scene.py` mutates the scene; `operators.py` provides the sidebar). Reconciliation into the unified `extension/dissect3d/` package (`client/`, `core/`, `importers/`, `blender/`) is tracked under `FEAT-01` and `FEAT-02`.
- `tests/unit/` tests the pure-Python checks with Python 3.11 and no extra packages.

### Test

Run these commands from the repository root. The lint commands use [uv](https://docs.astral.sh/uv/) to run the pinned Ruff version.

```powershell
python -B -m unittest discover -s tests/unit
uvx ruff@0.17.7 format --check extension tests
uvx ruff@0.17.7 check extension tests
```

### Build

Set `$blender` to your Blender 5.0.1 executable and `$out` to an existing folder outside the repository.

```powershell
$blender = 'C:\Program Files\Blender Foundation\Blender 5.0\blender.exe'
$src = 'extension/dissect3d_saved_result'
$zip = Join-Path $out 'dissect3d_saved_result-0.1.0.zip'
& $blender --command extension validate $src
& $blender --command extension build --source-dir $src --output-filepath $zip
& $blender --command extension validate $zip
```

## License

The extension, its tests and this README are licensed under the [GNU General Public License, version 3 or later](LICENSE). Copyright 2026 Patompongbig.
