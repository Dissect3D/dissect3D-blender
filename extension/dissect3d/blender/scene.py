# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Import a verified bundle into the live scene as one all-or-nothing change.

Callers run ``import_parts`` inside one undoable operator. The functions here act on the
context they are given, so callers revalidate the artist's chosen target first.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

import bpy
from mathutils import Matrix
import numpy as np

from ..importers.bundle import VerifiedBundle
from ..importers.glb import GlbSummary
from ..importers.manifest import ImportIssue, IssueKind, Part, PartSet
from ..importers.obj import ObjSummary, positions_digest, topology_digest

RESULT_ID_KEY = "dissect3d_result_id"
MANIFEST_DIGEST_KEY = "dissect3d_manifest_sha256"
PROFILE_KEY = "dissect3d_profile"
COMPONENT_ID_KEY = "dissect3d_component_id"

# Blender stores object rotation and scale in single precision, so allow a few rounding steps.
_LINEAR_TOLERANCE = 1e-6


def _scene_issue(subject: str, message: str) -> ImportIssue:
    return ImportIssue(IssueKind.SCENE, "import", subject, message)


def _meshes(collection: bpy.types.Collection) -> list[bpy.types.Object]:
    return sorted((item for item in collection.all_objects if item.type == "MESH"), key=lambda item: item.name)


# Repeat imports and replacement eligibility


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


def _owned_parts(collection: bpy.types.Collection, part_set: PartSet) -> list[bpy.types.Object] | None:
    """Return owned mesh objects matching expected component IDs, or None if ownership is incomplete."""
    expected = {part.component_id for part in part_set.parts}
    by_component: dict[str, list[bpy.types.Object]] = {}
    for obj in collection.objects:
        if obj.type != "MESH" or COMPONENT_ID_KEY not in obj:
            continue
        component_id = obj.get(COMPONENT_ID_KEY)
        if not isinstance(component_id, str) or component_id not in expected:
            return None
        by_component.setdefault(component_id, []).append(obj)
    if set(by_component) != expected or any(len(items) != 1 for items in by_component.values()):
        return None
    return [by_component[part.component_id][0] for part in part_set.parts]


def replace_eligibility(scene: bpy.types.Scene, part_set: PartSet, collection: bpy.types.Collection) -> str | None:
    """Return None if ``collection`` can be replaced safely, or an artist-facing reason why it cannot."""
    existing = find_existing(scene, part_set)
    if all(item.session_uid != collection.session_uid for item in existing):
        return f'"{collection.name}" is no longer a matching import in this scene.'
    if not collection.is_editable:
        return f'"{collection.name}" is linked library data and cannot be replaced. Use Import Another Copy.'
    scenes_using = [other for other in bpy.data.scenes if collection in other.collection.children_recursive]
    if len(scenes_using) != 1 or scenes_using[0] != scene:
        return f'"{collection.name}" is shared across multiple scenes and cannot be replaced. Use Import Another Copy.'
    owned_parts = _owned_parts(collection, part_set)
    if owned_parts is None:
        return (
            f'"{collection.name}" does not have complete component ownership tags (legacy or edited import). '
            "Use Import Another Copy."
        )
    # Blender does not count parenting links as users. Deleting a parent can move a surviving child.
    removed_parts = {obj for obj in owned_parts if obj.users == 1}
    if any(obj.parent in removed_parts for obj in bpy.data.objects if obj not in removed_parts):
        return f'Replacing "{collection.name}" would remove an object used as a parent. Use Import Another Copy.'
    return None


def resolve_replace_target(scene: bpy.types.Scene, part_set: PartSet, session_uid: int) -> bpy.types.Collection:
    """Resolve a previously chosen replacement target by session UID among current scene matches."""
    for collection in find_existing(scene, part_set):
        if collection.session_uid == session_uid:
            return collection
    raise _scene_issue(
        part_set.result_id,
        "The selected collection is no longer available in this scene. Choose again.",
    )


def _unlink_old_part(collection: bpy.types.Collection, obj: bpy.types.Object) -> None:
    """Unlink one previously owned part from the target collection during an atomic swap."""
    collection.objects.unlink(obj)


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


def _import_glb(path: Path) -> None:
    """Run Blender's glTF importer on one verified GLB with scene extras disabled."""
    if not bpy.ops.import_scene.gltf.poll():
        raise RuntimeError("Blender's glTF importer is not available here")
    status = bpy.ops.import_scene.gltf(
        filepath=str(path),
        import_scene_extras=False,
        import_scene_as_collection=False,
        import_pack_images=True,
    )
    if status != {"FINISHED"}:
        raise RuntimeError("Blender's glTF importer did not finish")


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


def _check_glb_geometry(mesh: bpy.types.Mesh, summary: GlbSummary) -> None:
    """Require the glTF importer to produce the expected triangle and vertex counts."""
    if len(mesh.vertices) != summary.vertex_count or len(mesh.polygons) != summary.triangle_count:
        raise RuntimeError("Blender produced different GLB geometry from the verified file")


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


def _try_place_direct(item: bpy.types.Object, transform: tuple[float, ...]) -> bool:
    """Try to place an object directly via matrix_basis without baking vertices."""
    matrix = np.array(transform, np.float64).reshape(4, 4).T
    linear = matrix[:3, :3]
    local = _coordinates(item.data).reshape(-1, 3).astype(np.float64)
    expected = local @ linear.T
    tolerance = np.abs(expected).max() * _LINEAR_TOLERANCE

    def matches(effective: np.ndarray) -> bool:
        return bool(np.abs(local @ effective.T - expected).max() <= tolerance)

    default_mode = item.rotation_mode
    for rotation_mode in (default_mode, "QUATERNION"):
        item.rotation_mode = rotation_mode
        item.matrix_basis = Matrix(matrix.tolist())
        if matches(np.array(item.matrix_basis, np.float64)[:3, :3]):
            return True
    item.rotation_mode = default_mode
    return False


def _place(item: bpy.types.Object, transform: tuple[float, ...]) -> bool:
    """Place one object, baking only what an object transform cannot hold. Returns True if unbaked."""
    if _try_place_direct(item, transform):
        return True
    matrix = np.array(transform, np.float64).reshape(4, 4).T
    linear, offset = matrix[:3, :3], matrix[:3, 3]
    local = _coordinates(item.data).reshape(-1, 3).astype(np.float64)
    expected = local @ linear.T
    tolerance = np.abs(expected).max() * _LINEAR_TOLERANCE

    def matches(coordinates: np.ndarray, effective: np.ndarray) -> bool:
        return bool(np.abs(coordinates @ effective.T - expected).max() <= tolerance)

    mirror = Matrix.Diagonal((-1.0 if np.linalg.det(linear) < 0 else 1.0, 1.0, 1.0, 1.0))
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
                cofactors = np.array([np.cross(residual[(i + 1) % 3], residual[(i + 2) % 3]) for i in range(3)])
                normals = normals @ cofactors.T
                lengths = np.linalg.norm(normals, axis=1, keepdims=True)
                normals = np.divide(normals, lengths, out=np.zeros_like(normals), where=lengths > 0)
        _move_vertices(item.data, baked, normals)
        return False
    raise RuntimeError("Blender cannot represent the declared placement")


def _offset_transform(transform: tuple[float, ...], offset: tuple[float, float, float]) -> tuple[float, ...]:
    if offset == (0.0, 0.0, 0.0):
        return transform
    values = list(transform)
    values[12] += offset[0]
    values[13] += offset[1]
    values[14] += offset[2]
    return tuple(values)


def _import_part(
    bundle: VerifiedBundle,
    part: Part,
    collection: bpy.types.Collection,
    created: set[int],
    cursor_offset: tuple[float, float, float],
    placed_parents: dict[str, tuple[bpy.types.Object, bool]],
) -> bpy.types.Object:
    before = _data_blocks().keys()
    summary = bundle.artifact_summary(part)
    try:
        if part.artifact.format == "glb":
            _import_glb(bundle.artifact_path(part))
        else:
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
    if isinstance(summary, GlbSummary):
        # import_scene.gltf with import_scene_as_collection=False may link into the master scene collection.
        for other in tuple(item.users_collection):
            if other != collection:
                other.objects.unlink(item)
        if item.name not in collection.objects:
            collection.objects.link(item)
    if tuple(item.users_collection) != (collection,) or item.parent or item.vertex_groups:
        raise RuntimeError("Blender did not create a plain object in the new collection")

    if isinstance(summary, GlbSummary):
        _check_glb_geometry(item.data, summary)
        if cursor_offset != (0.0, 0.0, 0.0):
            item.matrix_basis = Matrix.Translation(cursor_offset) @ item.matrix_basis
        unbaked = True
    else:
        _check_geometry(item.data, summary)
        _apply_weights(item.data, bundle, part)
        parent_info = placed_parents.get(part.parent_id) if part.parent_id is not None else None
        if parent_info is not None and parent_info[1] and _try_place_direct(item, part.local_transform):
            item.parent = parent_info[0]
            item.matrix_parent_inverse = Matrix.Identity(4)
            unbaked = True
        else:
            unbaked = _place(item, _offset_transform(part.world_transform, cursor_offset))

    placed_parents[part.component_id] = (item, unbaked)
    item.name = item.data.name = part.component_id
    item[COMPONENT_ID_KEY] = part.component_id
    return item


def _require_object_mode(context: bpy.types.Context) -> None:
    if context.mode != "OBJECT":
        raise _scene_issue(context.scene.name, "Switch to Object Mode, then try again.")


def _cleanup_unused_old_parts(old_parts: list[bpy.types.Object]) -> None:
    """Remove old owned objects and their meshes only when nothing else uses them."""
    meshes: dict[int, bpy.types.Mesh] = {}
    for obj in old_parts:
        mesh = obj.data if isinstance(obj.data, bpy.types.Mesh) else None
        if obj.users == 0:
            bpy.data.objects.remove(obj)
            if mesh is not None:
                meshes[mesh.session_uid] = mesh
    for mesh in meshes.values():
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)


def import_parts(
    context: bpy.types.Context,
    bundle: VerifiedBundle,
    *,
    placement: Literal["ORIGIN", "CURSOR"] = "ORIGIN",
    replace_collection: bpy.types.Collection | None = None,
) -> bpy.types.Collection:
    """Add one new collection holding every verified part, or atomically replace an eligible target."""
    _require_object_mode(context)
    if placement not in ("ORIGIN", "CURSOR"):
        raise _scene_issue(bundle.part_set.result_id, f"Unsupported placement mode: {placement}.")
    scene, view_layer, part_set = context.scene, context.view_layer, bundle.part_set
    if not scene.is_editable:
        raise _scene_issue(scene.name, f'The scene "{scene.name}" is linked and cannot be changed.')
    find_existing(scene, part_set)

    old_parts: list[bpy.types.Object] = []
    if replace_collection is not None:
        reason = replace_eligibility(scene, part_set, replace_collection)
        if reason is not None:
            raise _scene_issue(replace_collection.name, reason)
        owned = _owned_parts(replace_collection, part_set)
        if owned is None:
            raise _scene_issue(replace_collection.name, f'"{replace_collection.name}" cannot be replaced.')
        old_parts = owned

    cursor_offset = tuple(float(v) for v in scene.cursor.location) if placement == "CURSOR" else (0.0, 0.0, 0.0)
    unit_before = (scene.unit_settings.system, scene.unit_settings.scale_length)
    created: set[int] = set()
    subject = part_set.result_id
    try:
        with _restoring_on_failure(view_layer, created):
            # Build and verify every part in a temporary collection before touching a replacement.
            staging = bpy.data.collections.new(
                f"Dissect3D {part_set.result_id[4:12]}" if replace_collection is None else "Dissect3D Staging"
            )
            created.add(staging.session_uid)
            scene.collection.children.link(staging)
            view_layer.active_layer_collection = next(
                layer for layer in view_layer.layer_collection.children if layer.collection == staging
            )
            objects: list[bpy.types.Object] = []
            placed_parents: dict[str, tuple[bpy.types.Object, bool]] = {}
            for part in part_set.parts:
                subject = part.component_id
                objects.append(_import_part(bundle, part, staging, created, cursor_offset, placed_parents))
            view_layer.update()
            if (scene.unit_settings.system, scene.unit_settings.scale_length) != unit_before:
                raise RuntimeError("Blender's importer changed the scene unit settings")
            for item in objects:
                if item.parent is None and item.matrix_world != item.matrix_basis:
                    raise RuntimeError("Blender changed the declared placement")

            if replace_collection is None:
                target = staging
                target[RESULT_ID_KEY] = part_set.result_id
                target[MANIFEST_DIGEST_KEY] = part_set.manifest_sha256
                target[PROFILE_KEY] = part_set.profile
                _select(view_layer, objects, objects[0])
            else:
                target = replace_collection
                try:
                    for old_obj in old_parts:
                        _unlink_old_part(target, old_obj)
                    for item in objects:
                        target.objects.link(item)
                        staging.objects.unlink(item)
                    view_layer.update()
                    target[RESULT_ID_KEY] = part_set.result_id
                    target[MANIFEST_DIGEST_KEY] = part_set.manifest_sha256
                    target[PROFILE_KEY] = part_set.profile
                    in_layer = [item for item in objects if item.name in view_layer.objects]
                    if in_layer:
                        _select(view_layer, in_layer, in_layer[0])
                except BaseException:
                    # The transaction cleanup removes new data; restore old links first.
                    for old_obj in old_parts:
                        if old_obj.name not in target.objects:
                            target.objects.link(old_obj)
                    raise
                scene.collection.children.unlink(staging)
                created.discard(staging.session_uid)
                bpy.data.collections.remove(staging)
    except ImportIssue:
        raise
    except Exception as error:
        raise _scene_issue(
            subject, f"Importing {subject} failed and the scene was restored. Open the saved result again to retry."
        ) from error

    if replace_collection is not None:
        _cleanup_unused_old_parts(old_parts)
    return target


# Native Asset Browser handoff


def mark_collection_as_asset(
    collection: bpy.types.Collection,
    *,
    description: str,
    tags: tuple[str, ...],
) -> None:
    """Mark an imported collection as an Asset Browser asset and set its metadata."""
    collection.asset_mark()
    asset_data = collection.asset_data
    if asset_data is not None:
        asset_data.description = description
        existing_tags = {tag.name for tag in asset_data.tags}
        for tag in tags:
            if tag and tag not in existing_tags:
                asset_data.tags.new(tag)
                existing_tags.add(tag)
    collection.asset_generate_preview()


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
