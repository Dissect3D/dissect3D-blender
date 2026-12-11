# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Import a verified bundle into the live scene as one all-or-nothing change.

Callers run ``import_parts`` inside one undoable operator. The functions here act on the
context they are given, so callers revalidate the artist's chosen target first.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import bpy
from mathutils import Matrix
import numpy as np

from .bundle import VerifiedBundle
from .manifest import ImportIssue, IssueKind, Part, PartSet
from .obj import ObjSummary, positions_digest, topology_digest

RESULT_ID_KEY = "dissect3d_result_id"
MANIFEST_DIGEST_KEY = "dissect3d_manifest_sha256"

# Blender stores object rotation and scale in single precision, so allow a few rounding steps.
_LINEAR_TOLERANCE = 1e-6


def _scene_issue(subject: str, message: str) -> ImportIssue:
    return ImportIssue(IssueKind.SCENE, "import", subject, message)


def _meshes(collection: bpy.types.Collection) -> list[bpy.types.Object]:
    return sorted((item for item in collection.all_objects if item.type == "MESH"), key=lambda item: item.name)


# Repeat imports


def find_existing(scene: bpy.types.Scene, part_set: PartSet) -> tuple[bpy.types.Collection, ...]:
    """Return surviving imports of this exact result, or raise if its identity has other content."""
    # A collection linked in several places is listed once per link.
    imports = {
        collection.session_uid: collection
        for collection in scene.collection.children_recursive
        if collection.get(RESULT_ID_KEY) == part_set.result_id and _meshes(collection)
    }
    for collection in imports.values():
        if collection.get(MANIFEST_DIGEST_KEY) != part_set.manifest_sha256:
            raise ImportIssue(
                IssueKind.CONFLICT,
                "repeat",
                part_set.result_id,
                f'This result has the same ID as "{collection.name}" but different content. '
                "Check which saved result is the original, or import into another scene.",
            )
    return tuple(sorted(imports.values(), key=lambda item: (item.name, item.session_uid)))


# Import transaction


def _data_blocks() -> dict[int, bpy.types.ID]:
    return {
        block.session_uid: block
        for group in bpy.data.bl_rna.properties
        if group.type == "COLLECTION"
        for block in getattr(bpy.data, group.identifier)
    }


def _import_obj(path: Path) -> None:
    """Run Blender's importer on one verified file without conversion or splitting."""
    if not bpy.ops.wm.obj_import.poll():
        raise RuntimeError("Blender's OBJ importer is not available here")
    status = bpy.ops.wm.obj_import(
        filepath=str(path),
        forward_axis="Y",
        up_axis="Z",
        global_scale=1.0,
        clamp_size=0.0,
        use_split_objects=False,
        use_split_groups=False,
        collection_separator="",
        validate_meshes=True,
    )
    if status != {"FINISHED"}:
        raise RuntimeError("Blender's OBJ importer did not finish")


def _layer_paths(root: bpy.types.LayerCollection) -> Iterator[list[bpy.types.LayerCollection]]:
    """Yield every place a collection appears in a view layer, as the path from its root."""
    yield [root]
    for child in root.children:
        for path in _layer_paths(child):
            yield [root, *path]


def _path_key(path: list[bpy.types.LayerCollection]) -> tuple[int, ...]:
    return tuple(layer.collection.session_uid for layer in path)


@contextmanager
def _restoring_on_failure(view_layer: bpy.types.ViewLayer, created: set[int]) -> Iterator[None]:
    """Keep the artist's active collection, and undo everything listed as created on failure.

    Blocks are remembered by session UID. Other add-ons can remove data during an import, and
    Blender crashes when it is given a reference to removed data.
    """
    active_collection = next(
        _path_key(path)
        for path in _layer_paths(view_layer.layer_collection)
        if path[-1] == view_layer.active_layer_collection
    )
    active = view_layer.objects.active
    active_uid = active.session_uid if active else None
    selected = {item.session_uid for item in view_layer.objects.selected}
    succeeded = False
    try:
        yield
        succeeded = True
    finally:
        try:
            if not succeeded:
                bpy.data.batch_remove([block for uid, block in _data_blocks().items() if uid in created])
        finally:
            for path in _layer_paths(view_layer.layer_collection):
                if _path_key(path) == active_collection:
                    view_layer.active_layer_collection = path[-1]
            if not succeeded:
                objects = {item.session_uid: item for item in view_layer.objects}
                _select(view_layer, [objects[uid] for uid in selected & objects.keys()], objects.get(active_uid))


def _select(view_layer: bpy.types.ViewLayer, objects: list[bpy.types.Object], active: bpy.types.Object | None) -> None:
    for item in list(view_layer.objects.selected):
        item.select_set(False, view_layer=view_layer)
    for item in objects:
        item.select_set(True, view_layer=view_layer)
    view_layer.objects.active = active


def _coordinates(mesh: bpy.types.Mesh) -> np.ndarray:
    values = np.empty(len(mesh.vertices) * 3, np.float32)
    mesh.vertices.foreach_get("co", values)
    return values


def _check_geometry(mesh: bpy.types.Mesh, summary: ObjSummary) -> None:
    """Require the importer's result to be the mesh that the preflight decoded."""
    sizes = np.empty(len(mesh.polygons), np.int32)
    corners = np.empty(len(mesh.loops), np.int32)
    mesh.polygons.foreach_get("loop_total", sizes)
    mesh.loops.foreach_get("vertex_index", corners)
    if (
        (len(mesh.vertices), len(sizes), len(corners))
        != (summary.vertex_count, summary.face_count, summary.corner_count)
        or topology_digest(sizes, corners) != summary.topology_sha256
        or positions_digest(_coordinates(mesh)) != summary.raw_sha256
    ):
        raise RuntimeError("Blender produced different geometry from the verified file")


def _corner_normals(mesh: bpy.types.Mesh) -> np.ndarray | None:
    """Return declared normals, which Blender stores relative to the current vertex positions."""
    if not mesh.has_custom_normals:
        return None
    normals = np.empty(len(mesh.loops) * 3, np.float32)
    mesh.corner_normals.foreach_get("vector", normals)
    return normals.reshape(-1, 3)


def _move_vertices(mesh: bpy.types.Mesh, coordinates: np.ndarray, normals: np.ndarray | None) -> None:
    mesh.vertices.foreach_set("co", coordinates.astype(np.float32).ravel())
    mesh.update()
    if normals is not None:
        mesh.normals_split_custom_set(normals.tolist())


def _apply_weights(mesh: bpy.types.Mesh, bundle: VerifiedBundle, part: Part) -> None:
    """Divide homogeneous vertices by W, which Blender's importer ignores."""
    summary = bundle.obj_summary(part)
    if not summary.weighted_count:
        return
    normals = _corner_normals(mesh)
    coordinates = _coordinates(mesh).reshape(-1, 3)
    for index, position in bundle.weighted_vertices(part):
        coordinates[index] = position
    _move_vertices(mesh, coordinates, normals)
    if positions_digest(_coordinates(mesh)) != summary.positions_sha256:
        raise RuntimeError("The weighted vertices could not be corrected")


def _place(item: bpy.types.Object, transform: tuple[float, ...]) -> None:
    """Place one unparented object, baking only what an object transform cannot hold."""
    matrix = np.array(transform, np.float64).reshape(4, 4).T
    linear, offset = matrix[:3, :3], matrix[:3, 3]
    local = _coordinates(item.data).reshape(-1, 3).astype(np.float64)
    expected = local @ linear.T
    tolerance = np.abs(expected).max() * _LINEAR_TOLERANCE

    def matches(coordinates: np.ndarray, effective: np.ndarray) -> bool:
        # An error that is not a number fails this comparison.
        return bool(np.abs(coordinates @ effective.T - expected).max() <= tolerance)

    # A mirror stays in the object so that Blender keeps the faces pointing outwards.
    mirror = Matrix.Diagonal((-1.0 if np.linalg.det(linear) < 0 else 1.0, 1.0, 1.0, 1.0))
    # Euler angles lose precision close to 90 degrees, where a quaternion still holds the rotation.
    default_mode = item.rotation_mode
    for rotation_mode in (default_mode, "QUATERNION"):
        item.rotation_mode = rotation_mode
        item.matrix_basis = Matrix(matrix.tolist())
        if matches(local, np.array(item.matrix_basis, np.float64)[:3, :3]):
            return
    item.rotation_mode = default_mode

    for candidate in (Matrix(matrix.tolist()), Matrix.Translation(offset.tolist()) @ mirror):
        item.matrix_basis = candidate
        effective = np.array(item.matrix_basis, np.float64)[:3, :3]
        with np.errstate(all="ignore"):
            try:
                residual = np.linalg.solve(effective, linear)
            except np.linalg.LinAlgError:
                continue
            baked = (local @ residual.T).astype(np.float32)
            if not matches(baked.astype(np.float64), effective):
                continue
            normals = _corner_normals(item.data)
            if normals is not None:
                # Cofactors are the inverse transpose without its scale, and exist for a flat result.
                cofactors = np.array([np.cross(residual[(i + 1) % 3], residual[(i + 2) % 3]) for i in range(3)])
                normals = normals @ cofactors.T
                lengths = np.linalg.norm(normals, axis=1, keepdims=True)
                normals = np.divide(normals, lengths, out=np.zeros_like(normals), where=lengths > 0)
        _move_vertices(item.data, baked, normals)
        return
    raise RuntimeError("Blender cannot represent the declared placement")


def _import_part(
    bundle: VerifiedBundle, part: Part, collection: bpy.types.Collection, created: set[int]
) -> bpy.types.Object:
    before = _data_blocks().keys()
    try:
        _import_obj(bundle.obj_path(part))
    finally:
        # A failed call can still leave partial data behind.
        new = {uid: block for uid, block in _data_blocks().items() if uid not in before}
        created.update(new)
    blocks = list(new.values())
    objects = [block for block in blocks if isinstance(block, bpy.types.Object)]
    if len(blocks) != 2 or len(objects) != 1 or objects[0].type != "MESH" or objects[0].data not in blocks:
        raise RuntimeError("Blender did not create exactly one mesh object")
    item = objects[0]
    if tuple(item.users_collection) != (collection,) or item.parent or item.vertex_groups:
        raise RuntimeError("Blender did not create a plain object in the new collection")
    _check_geometry(item.data, bundle.obj_summary(part))
    _apply_weights(item.data, bundle, part)
    _place(item, part.world_transform)
    item.name = item.data.name = part.component_id
    return item


def _require_object_mode(context: bpy.types.Context) -> None:
    if context.mode != "OBJECT":
        raise _scene_issue(context.scene.name, "Switch to Object Mode, then try again.")


def import_parts(context: bpy.types.Context, bundle: VerifiedBundle) -> bpy.types.Collection:
    """Add one new collection holding every verified part, or leave the scene as it was."""
    _require_object_mode(context)
    scene, view_layer, part_set = context.scene, context.view_layer, bundle.part_set
    if not scene.is_editable:
        raise _scene_issue(scene.name, f'The scene "{scene.name}" is linked and cannot be changed.')
    find_existing(scene, part_set)

    created: set[int] = set()
    subject = part_set.result_id
    try:
        with _restoring_on_failure(view_layer, created):
            collection = bpy.data.collections.new(f"Dissect3D {part_set.result_id[4:12]}")
            created.add(collection.session_uid)
            scene.collection.children.link(collection)
            view_layer.active_layer_collection = next(
                layer for layer in view_layer.layer_collection.children if layer.collection == collection
            )
            objects = []
            for part in part_set.parts:
                subject = part.component_id
                objects.append(_import_part(bundle, part, collection, created))
            view_layer.update()
            if any(item.matrix_world != item.matrix_basis for item in objects):
                raise RuntimeError("Blender changed the declared placement")
            collection[RESULT_ID_KEY] = part_set.result_id
            collection[MANIFEST_DIGEST_KEY] = part_set.manifest_sha256
            _select(view_layer, objects, objects[0])
    except ImportIssue:
        raise
    except Exception as error:
        raise _scene_issue(
            subject, f"Importing {subject} failed and the scene was restored. Open the saved result again to retry."
        ) from error
    return collection


# Focus


def _reveal(context: bpy.types.Context) -> None:
    """Show the active object in the Outliner, or frame it in a viewport without one."""
    window = context.window
    areas = window.screen.areas if window else ()
    for area_type, operator in (
        ("OUTLINER", bpy.ops.outliner.show_active),
        ("VIEW_3D", bpy.ops.view3d.view_selected),
    ):
        for area in areas:
            region = next((region for region in area.regions if region.type == "WINDOW"), None)
            if area.type != area_type or region is None:
                continue
            with context.temp_override(window=window, area=area, region=region):
                try:
                    if operator.poll() and operator() == {"FINISHED"}:
                        return
                except RuntimeError:
                    # The selection already identifies the import. Try the next way to reveal it.
                    continue


def focus_collection(context: bpy.types.Context, collection: bpy.types.Collection) -> None:
    """Make an import active and visible in the interface without changing scene contents."""
    _require_object_mode(context)
    view_layer, name = context.view_layer, collection.name
    paths = [path for path in _layer_paths(view_layer.layer_collection) if path[-1].collection == collection]
    paths = [path for path in paths if not any(layer.exclude for layer in path)]
    if not paths:
        raise _scene_issue(name, f'"{name}" is excluded from this view layer. Enable its checkbox in the Outliner.')
    path = next((path for path in paths if path[-1].visible_get()), paths[0])
    meshes = _meshes(collection)
    visible = [item for item in meshes if item.visible_get(view_layer=view_layer)]
    if not visible:
        if any(layer.collection.hide_viewport for layer in path) or all(item.hide_viewport for item in meshes):
            control = "Turn off Disable in Viewports for it, its parent collection or its objects in the Outliner"
        else:
            control = "Show it, its parent collection or its objects with the eye icon in the Outliner"
        raise _scene_issue(name, f'"{name}" is hidden. {control}.')
    view_layer.active_layer_collection = path[-1]
    _select(view_layer, [visible[0]], visible[0])
    _reveal(context)
