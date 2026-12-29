# Dissect3D for Blender

Dissect3D for Blender turns saved Dissect3D results into editable mesh collections. Preview the parts before adding them to your scene, place the collection at the world origin or 3D cursor, and undo the import in one step. Import from disk works offline with just the extension and a saved result folder.

Connect to a local Dissect3D engine to monitor existing jobs, retry eligible jobs, and download completed results for import. Use the engine to submit new input files.

## Requirements

- The current package targets Windows x64 and requires Blender 5.0.1 or newer.
- For offline import, keep the result folder's `manifest.json` and mesh files together.
- For job management, install the Dissect3D engine separately and start it with its default per-user data folder.

## Install

1. Obtain the extension ZIP, or [build it from source](#development). Leave the ZIP packed.
2. In Blender, open **Edit → Preferences → Get Extensions**.
3. Open the menu in the top right, choose **Install from Disk**, and select the ZIP. Enable the extension if needed.

Disabling, upgrading, or removing the extension leaves saved result folders and imported geometry in your `.blend` file intact.

## Import a saved result

Open the result's `manifest.json` in one of three ways.

- In the 3D Viewport, press **N**, open the **Dissect3D** tab, and choose **Open Saved Result**.
- Choose **File → Import → Dissect3D Saved Result (.json)**.
- Drag `manifest.json` onto the 3D Viewport.

The sidebar preview shows the verified part count, destination scene and view layer, and any warnings. Choose **World Origin** or **3D Cursor**, then select **Import Parts**. Dismissing the preview leaves the scene unchanged.

If the result is already in the scene, you can show its collection, import another copy, or replace the previously imported parts. Blender blocks replacement if it cannot verify which objects belong to the import or if replacement would affect other geometry. In that case, choose **Import Another Copy**. You can also mark the collection as an asset.

### Supported results

| Result profile | Geometry | Limits |
| --- | --- | --- |
| `result_publication.part-set-1.0` | OBJ parts generated from an image and a part count | 256 MiB, 2,500,000 vertices and 5,000,000 faces per mesh |
| `result_publication.whole-mesh-1.0` | One position-only GLB mesh | 1 MiB |
| `result_publication.rp-0.1` | One texture-free triangular OBJ mesh | 1 MiB |

Blender converts glTF's Y-up coordinates to Z-up and preserves scene units. Physical scale is unmeasured. The importer warns about zero-area faces with distinct vertex indices.

The importer rejects missing or damaged files, unsupported materials and textures, and unsupported result profiles before changing the scene. Mask and segmentation results are currently unsupported.

## Connect to a local engine

1. Start the local engine. In Blender, open the **Dissect3D** sidebar and expand **Engine**.
2. If Blender cannot find the installation, set **Installation Folder** in the extension preferences and choose **Recheck**. This selects the engine binaries only.
3. Choose **Connect** to set up a dedicated local profile. Blender checks the engine and client identity on later connections. If the identity changes unexpectedly, verify the installation before setting up a new connection.
4. In **Jobs**, open a job belonging to this profile by ID or from **Recent Jobs**. You can monitor progress, cancel active work, or choose **Linked Retry** to create a separate job when eligible.

**Disconnect** ends the Blender session and leaves the engine and its jobs running. **Stop Engine** requests shutdown and can interrupt work in other applications.

### Save and import a completed job

Choose **Save Result** and select a folder outside the extension's storage. Blender verifies the downloaded files without changing the scene. If a download fails, use **Retry Download** to fetch the result again without rerunning the job.

Choose **Import to Scene** to open the saved-result preview. If you switched files or scenes, confirm the new destination before importing.

### Recover an interrupted submission

If **Unresolved Submission** appears, **Resume Submission** uses the original request to recover the job or start it if it never reached the engine. **Discard Record** removes only the local recovery information. It does not cancel a job.

## Offline use and permissions

Offline import and local engine connections work with **Allow Online Access** disabled. Opening the optional Dissect3D website requires online access.

| Permission | Use |
| --- | --- |
| Files | Read and save results and store the local connection profile. |
| Clipboard | Copy a diagnostic summary on request. |
| Network | Connect to the local engine over HTTPS and open optional website links. |

For troubleshooting, use **Diagnostics (Redacted)** in the sidebar to copy or save a JSON summary. It excludes credentials, personal paths, usernames, images, and scene data.

## Development

The [Blender integration](extension/dissect3d/blender) registers the interface, opens import previews, and applies scene changes. The [importers](extension/dissect3d/importers) validate manifests and mesh files before import. The [core](extension/dissect3d/core) manages local connections, job recovery, and result downloads through the [engine client](extension/dissect3d/client).

Run the offline tests from the repository root using Python 3.11 and its standard library.

```powershell
python -B -m unittest discover -s tests/unit
```

Run the formatting and lint checks with the Ruff version required by [ruff.toml](ruff.toml).

```powershell
uvx ruff@0.17.7 format --check extension tests
uvx ruff@0.17.7 check extension tests
```

To build an installable ZIP, run these commands from the repository root with Blender on your PATH.

```powershell
$zip = Join-Path $PWD 'dissect3d-0.1.0.zip'
blender --command extension validate extension/dissect3d
blender --command extension build --source-dir extension/dissect3d --output-filepath $zip
blender --command extension validate $zip
```

For a static extension repository, place the ZIP in a separate folder and run `blender --command extension server-generate --repo-dir <folder>`.

## License

The extension, tests, and this README are licensed under the [GNU General Public License, version 3 or later](LICENSE). Copyright 2026 Patompongbig. The bundled Dissect3D client includes code under the [MIT License](extension/dissect3d/client/LICENSE), copyright 2026 Dissect3D.
