# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Preview and import saved results from the sidebar, menu, or file drop."""

from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
import platform
from textwrap import wrap
from time import perf_counter
from typing import Any
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from bpy.props import EnumProperty, IntProperty, PointerProperty, StringProperty

from ..core.diagnostics import DiagnosticInput, format_diagnostic_summary
from ..importers.bundle import VerifiedBundle, inspect_bundle_steps, remove_scratch
from ..importers.manifest import (
    MANIFEST_FILENAME,
    PART_SET_FEATURE,
    RP_0_1_FEATURE,
    WHOLE_MESH_FEATURE,
    ImportIssue,
    IssueKind,
    PartSet,
)
from .scene import (
    PROFILE_KEY,
    RESULT_ID_KEY,
    find_existing,
    focus_collection,
    import_parts,
    mark_collection_as_asset,
    replace_eligibility,
    resolve_replace_target,
)

_SLICE_SECONDS = 0.010
_EXTENSION_VERSION = "0.1.0"
_CAPABILITIES = ("offline_saved_result_import", "part-set-1.0", "whole-mesh-1.0", "rp-0.1")


@dataclass(frozen=True)
class Target:
    """The window, scene and view layer chosen by opening a result there.

    Only identities are kept, because Undo and deletion invalidate references to Blender data.
    """

    window: int
    scene_uid: int
    view_layer: str

    @classmethod
    def capture(cls, context: bpy.types.Context) -> "Target":
        return cls(context.window.as_pointer(), context.scene.session_uid, context.view_layer.name)

    def in_window(self, window: bpy.types.Window | None) -> bool:
        return window is not None and window.as_pointer() == self.window

    def is_current(self, context: bpy.types.Context) -> bool:
        return (
            self.in_window(context.window)
            and context.scene.session_uid == self.scene_uid
            and context.view_layer.name == self.view_layer
        )

    def is_live(self) -> bool:
        """Return whether the window still shows the chosen scene and view layer."""
        return any(
            self.in_window(window)
            and window.scene.session_uid == self.scene_uid
            and window.view_layer.name == self.view_layer
            for window in bpy.context.window_manager.windows
        )

    def advice(self, context: bpy.types.Context) -> str | None:
        """Explain how to return to the target, or return None when it is current."""
        if self.is_current(context):
            return None
        if self.in_window(context.window):
            return "Return to the target scene and view layer, or open the saved result again."
        if any(self.in_window(window) for window in context.window_manager.windows):
            return "This result was opened in another window. Continue there."
        return "The original window was closed. Open the saved result again."

    def scene_name(self) -> str | None:
        return next((scene.name for scene in bpy.data.scenes if scene.session_uid == self.scene_uid), None)


@dataclass(eq=False)
class Preview:
    """One opened result, either being checked or verified and waiting for the artist."""

    target: Target
    steps: Generator[None, None, VerifiedBundle] | None
    bundle: VerifiedBundle | None = None
    manifest_path: Path | None = None
    preview_id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self) -> None:
        # Blender finds a registered timer by identity, so keep this exact callable.
        self.timer = partial(_advance, self)


@dataclass
class _LastOutcome:
    stage: str = "idle"
    error_category: str | None = None
    profile: str | None = None
    result_id: str | None = None
    job_id: str | None = None
    attempt_id: str | None = None
    publication_id: str | None = None
    task_id: str = ""
    collection_uid: int | None = None
    manifest_path: Path | None = None


@dataclass
class _State:
    preview: Preview | None = None
    notice: ImportIssue | None = None
    last: _LastOutcome = field(default_factory=_LastOutcome)


state = _State()
# Blender's dynamic EnumProperty does not retain Python references to callback strings.
_enum_items_cache: list[tuple[str, str, str]] = []
_outcome_listeners: list[Callable[[dict[str, Any]], None]] = []


def add_outcome_listener(fn: Callable[[dict[str, Any]], None]) -> None:
    """Subscribe to import outcomes, including failures before scene mutation."""
    if fn not in _outcome_listeners:
        _outcome_listeners.append(fn)


def remove_outcome_listener(fn: Callable[[dict[str, Any]], None]) -> None:
    """Remove a previously registered import outcome listener."""
    if fn in _outcome_listeners:
        _outcome_listeners.remove(fn)


def _record_outcome(
    *,
    stage: str,
    notice: ImportIssue | None = None,
    part_set: PartSet | None = None,
    collection: bpy.types.Collection | None = None,
    manifest_path: Path | None = None,
) -> None:
    state.last = _LastOutcome(
        stage=notice.stage if notice is not None else stage,
        error_category=str(notice.kind) if notice is not None else None,
        profile=part_set.profile if part_set is not None else None,
        result_id=part_set.result_id if part_set is not None else None,
        job_id=part_set.job_id if part_set is not None else None,
        attempt_id=part_set.attempt_id if part_set is not None else None,
        publication_id=part_set.publication_id if part_set is not None else None,
        task_id=part_set.task_id if part_set is not None else "",
        collection_uid=collection.session_uid if collection is not None else None,
        manifest_path=manifest_path,
    )
    event = {
        "stage": state.last.stage,
        "error_category": state.last.error_category,
        "error_message": str(notice) if notice is not None else None,
        "result_id": state.last.result_id,
        "job_id": state.last.job_id,
        "manifest_path": str(manifest_path) if manifest_path is not None else None,
        "collection_name": collection.name if collection is not None else None,
    }
    for listener in list(_outcome_listeners):
        listener(event)


def _build_diagnostic_text() -> str:
    from . import engine_ui, jobs_ui

    preview = state.preview
    part_set = preview.bundle.part_set if preview and preview.bundle else None
    notice = state.notice
    last = state.last
    eng = engine_ui.diagnostic_context()
    job_ctx = jobs_ui.diagnostic_context()
    build_hash = bpy.app.build_hash
    build_str = build_hash.decode("ascii", "ignore") if isinstance(build_hash, bytes) else str(build_hash)
    if notice is not None:
        stage = notice.stage
        error_category: str | None = str(notice.kind)
    elif preview is not None:
        stage = "preview" if preview.bundle is not None else "check"
        error_category = None
    elif last.stage != "idle" or last.error_category is not None:
        stage = last.stage
        error_category = last.error_category
    else:
        stage = job_ctx.get("stage") or last.stage
        error_category = job_ctx.get("error_category")
    caps = tuple(dict.fromkeys((*_CAPABILITIES, *eng.get("capabilities", ()))))
    info = DiagnosticInput(
        extension_version=_EXTENSION_VERSION,
        blender_version=bpy.app.version_string.split()[0],
        blender_build=build_str or "unknown",
        os_name=platform.system() or "unknown",
        arch=platform.machine() or "unknown",
        capabilities=caps,
        stage=stage,
        error_category=error_category,
        profile=part_set.profile if part_set else last.profile,
        result_id=(part_set.result_id if part_set else last.result_id) or job_ctx.get("result_id"),
        job_id=(part_set.job_id if part_set else last.job_id) or job_ctx.get("job_id"),
        attempt_id=part_set.attempt_id if part_set else last.attempt_id,
        publication_id=part_set.publication_id if part_set else last.publication_id,
        online_access=bool(bpy.app.online_access),
        engine_version=eng.get("engine_version"),
        cli_version=eng.get("cli_version"),
        endpoint_kind=eng.get("endpoint_kind"),
        error_code=job_ctx.get("error_code"),
        correlation_id=job_ctx.get("correlation_id"),
    )
    return format_diagnostic_summary(info)


def _redraw() -> None:
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _reset_ui_selection() -> None:
    wm = getattr(bpy.context, "window_manager", None)
    ui = getattr(wm, "dissect3d_preview_ui", None) if wm is not None else None
    if ui is not None:
        ui.placement = "ORIGIN"
        ui.target_uid = "0"


def _release(notice: ImportIssue | None = None) -> None:
    """End the current preview and delete its private files."""
    _enum_items_cache.clear()
    preview = state.preview
    state.preview = None
    state.notice = notice
    if notice is not None:
        part_set = preview.bundle.part_set if preview and preview.bundle else None
        _record_outcome(
            stage=notice.stage,
            notice=notice,
            part_set=part_set,
            manifest_path=preview.manifest_path if preview else None,
        )
    if preview is None:
        return
    if bpy.app.timers.is_registered(preview.timer):
        bpy.app.timers.unregister(preview.timer)
    if preview.steps is not None:
        preview.steps.close()
    if preview.bundle is not None:
        preview.bundle.close()


def _target_issue() -> ImportIssue:
    return ImportIssue(
        IssueKind.SCENE, "target", "target", "The target scene or view layer changed. Open the saved result again."
    )


def _advance(preview: Preview) -> float | None:
    """Continue checking for a short time, then give control back to Blender."""
    if state.preview is not preview or preview.steps is None:
        return None
    if not preview.target.is_live():
        _release(_target_issue())
        _redraw()
        return None
    deadline = perf_counter() + _SLICE_SECONDS
    try:
        while perf_counter() < deadline:
            next(preview.steps)
        return 0.0
    except StopIteration as done:
        preview.steps = None
        preview.bundle = done.value
        _reset_ui_selection()
    except ImportIssue as issue:
        _release(issue)
    except Exception:
        _release(
            ImportIssue(
                IssueKind.UNSUPPORTED,
                "check",
                MANIFEST_FILENAME,
                "Checking stopped unexpectedly. Open the saved result again.",
            )
        )
        raise
    finally:
        if preview.steps is None or state.preview is not preview:
            _redraw()
    return None


def _confirmable(cls: type[bpy.types.Operator], context: bpy.types.Context) -> bool:
    """Shared poll for the actions that need a verified result and its original target."""
    preview = state.preview
    if preview is None:
        cls.poll_message_set("Open a saved result first")
    elif preview.bundle is None:
        cls.poll_message_set("The saved result is still being checked")
    elif not preview.target.is_current(context):
        cls.poll_message_set("Return to the target scene and view layer, or open the saved result again")
    elif context.mode != "OBJECT":
        cls.poll_message_set("Switch to Object Mode")
    else:
        return True
    return False


def _fail(operator: bpy.types.Operator, issue: ImportIssue) -> set[str]:
    operator.report({"ERROR"}, str(issue))
    _redraw()
    return {"CANCELLED"}


def _outdated(operator: bpy.types.Operator) -> set[str]:
    operator.report({"WARNING"}, "The choices have changed. Choose again in the sidebar.")
    _redraw()
    return {"CANCELLED"}


def _existing_target_items(_self: bpy.types.PropertyGroup, context: bpy.types.Context) -> list[tuple[str, str, str]]:
    items: list[tuple[str, str, str]] = [("0", "Choose a copy…", "Select which existing collection to act on")]
    preview = state.preview
    if preview is not None and preview.bundle is not None and context is not None and context.scene is not None:
        try:
            existing = find_existing(context.scene, preview.bundle.part_set)
        except ImportIssue:
            existing = ()
        for col in existing:
            items.append((str(col.session_uid), col.name, f'Existing collection "{col.name}"'))
    _enum_items_cache[:] = items
    return _enum_items_cache


class DISSECT3D_PG_preview_ui(bpy.types.PropertyGroup):
    placement: EnumProperty(
        name="Placement",
        description="Where to place the imported assembly",
        items=(
            ("ORIGIN", "World Origin", "Place the assembly at World Origin"),
            ("CURSOR", "3D Cursor", "Offset the assembly root to the 3D Cursor"),
        ),
        default="ORIGIN",
        options={"SKIP_SAVE"},
    )
    target_uid: EnumProperty(
        name="Existing Copy",
        description="Choose which existing collection in this scene to show or replace",
        items=_existing_target_items,
        options={"SKIP_SAVE"},
    )


class DISSECT3D_OT_open_saved_result(bpy.types.Operator):
    """Choose the manifest.json file of a saved result and check it. The scene does not change"""

    bl_idname = "dissect3d.open_saved_result"
    bl_label = "Open Saved Result"
    bl_options = set()

    filepath: StringProperty(subtype="FILE_PATH", options={"HIDDEN", "SKIP_SAVE"})
    # Blender matches this against name endings, so it lists nothing without the wildcard.
    filter_glob: StringProperty(default=f"*{MANIFEST_FILENAME}", options={"HIDDEN", "SKIP_SAVE"})

    _target: Target | None = None

    @classmethod
    def poll(cls, context):
        return context.window is not None

    def invoke(self, context, event):
        self._target = Target.capture(context)
        if self.filepath:
            return self.execute(context)
        _release()
        _redraw()
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        if self._target:
            _draw_target(self.layout, self._target)

    def execute(self, context):
        _release()
        target = self._target or Target.capture(context)
        if not target.is_live():
            state.notice = _target_issue()
            _record_outcome(stage="target", notice=state.notice)
            return _fail(self, state.notice)
        chosen = Path(bpy.path.abspath(self.filepath))
        if chosen.name != MANIFEST_FILENAME:
            issue = ImportIssue(
                IssueKind.UNSUPPORTED,
                "files",
                MANIFEST_FILENAME,
                f"Select or drop a {MANIFEST_FILENAME} file of a saved result.",
            )
            state.notice = issue
            _record_outcome(stage="files", notice=issue, manifest_path=chosen)
            return _fail(self, issue)
        resolved_manifest = chosen.resolve()
        preview = Preview(target, inspect_bundle_steps(resolved_manifest), manifest_path=resolved_manifest)
        bpy.app.timers.register(preview.timer)
        state.preview = preview
        _redraw()
        return {"FINISHED"}


class DISSECT3D_FH_saved_result(bpy.types.FileHandler):
    """Route 3D Viewport drag-and-drop of manifest.json into the non-destructive preview."""

    bl_idname = "DISSECT3D_FH_saved_result"
    bl_label = "Dissect3D Saved Result"
    bl_import_operator = "dissect3d.open_saved_result"
    bl_file_extensions = ".json"

    @classmethod
    def poll_drop(cls, context):
        return context.area is not None and context.area.type == "VIEW_3D"


class DISSECT3D_OT_import_saved_parts(bpy.types.Operator):
    """Add every part of the verified result to the target scene, or replace a chosen copy"""

    bl_idname = "dissect3d.import_saved_parts"
    bl_label = "Import Parts"
    # Without REGISTER, adjusting the last operation would undo this import to repeat an earlier one.
    bl_options = {"REGISTER", "UNDO"}

    preview_id: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    choice: EnumProperty(
        items=(
            ("NEW", "Import Parts", "Import a result that this scene does not contain"),
            ("COPY", "Import Another Copy", "Add a separate copy of a result that this scene contains"),
            ("REPLACE", "Replace Existing Collection", "Replace the imported parts in one chosen collection"),
        ),
        options={"HIDDEN", "SKIP_SAVE"},
    )
    placement: EnumProperty(
        items=(
            ("ORIGIN", "World Origin", "Place at World Origin"),
            ("CURSOR", "3D Cursor", "Place at 3D Cursor"),
        ),
        default="ORIGIN",
        options={"HIDDEN", "SKIP_SAVE"},
    )
    target_uid: IntProperty(default=0, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return _confirmable(cls, context)

    def execute(self, context):
        preview = state.preview
        if self.preview_id != preview.preview_id:
            return _outdated(self)
        part_set = preview.bundle.part_set
        notice = None
        collection = None
        try:
            existing = find_existing(context.scene, part_set)
            if self.choice == "NEW" and existing:
                return _outdated(self)
            if self.choice in ("COPY", "REPLACE") and not existing:
                return _outdated(self)
            replace_collection = None
            if self.choice == "REPLACE":
                if self.target_uid == 0:
                    return _outdated(self)
                replace_collection = resolve_replace_target(context.scene, part_set, self.target_uid)
                reason = replace_eligibility(context.scene, part_set, replace_collection)
                if reason is not None:
                    raise ImportIssue(IssueKind.SCENE, "replace", replace_collection.name, reason)
            collection = import_parts(
                context,
                preview.bundle,
                placement=self.placement,
                replace_collection=replace_collection,
            )
        except ImportIssue as issue:
            notice = issue
        _release(notice)
        if notice:
            return _fail(self, notice)
        _record_outcome(
            stage="import",
            part_set=part_set,
            collection=collection,
            manifest_path=preview.manifest_path,
        )
        mesh_count = len([obj for obj in collection.all_objects if obj.type == "MESH"])
        verb = "Replaced" if self.choice == "REPLACE" else "Imported"
        self.report({"INFO"}, f'{verb} {mesh_count} parts in "{collection.name}"')
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_show_existing_collection(bpy.types.Operator):
    """Select the collection that already holds this result. Nothing is imported"""

    bl_idname = "dissect3d.show_existing_collection"
    bl_label = "Show Existing Collection"
    bl_options = set()

    preview_id: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    target_uid: IntProperty(default=0, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return _confirmable(cls, context)

    def execute(self, context):
        preview = state.preview
        if self.preview_id != preview.preview_id:
            return _outdated(self)
        state.notice = None
        try:
            existing = find_existing(context.scene, preview.bundle.part_set)
            if not existing:
                return _outdated(self)
            if self.target_uid:
                target = resolve_replace_target(context.scene, preview.bundle.part_set, self.target_uid)
            else:
                target = existing[0]
            focus_collection(context, target)
        except ImportIssue as issue:
            state.notice = issue
            _record_outcome(stage=issue.stage, notice=issue, part_set=preview.bundle.part_set)
            return _fail(self, issue)
        self.report({"INFO"}, f'Showing "{target.name}"')
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_mark_collection_as_asset(bpy.types.Operator):
    """Mark an imported collection as a Blender Asset Browser asset"""

    bl_idname = "dissect3d.mark_collection_as_asset"
    bl_label = "Mark Collection as Asset"
    bl_options = {"REGISTER", "UNDO"}

    collection_uid: IntProperty(default=0, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def _find_collection(cls, context: bpy.types.Context, uid: int = 0) -> bpy.types.Collection | None:
        wanted = uid or (state.last.collection_uid or 0)
        if wanted:
            for col in context.scene.collection.children_recursive:
                if col.session_uid == wanted and col.get(RESULT_ID_KEY):
                    return col
        active_layer = context.view_layer.active_layer_collection
        if active_layer and active_layer.collection.get(RESULT_ID_KEY):
            return active_layer.collection
        return None

    @classmethod
    def poll(cls, context):
        if context.scene is None or context.mode != "OBJECT":
            return False
        return cls._find_collection(context) is not None

    def execute(self, context):
        collection = self._find_collection(context, self.collection_uid)
        if collection is None:
            self.report({"WARNING"}, "No imported Dissect3D collection is available to mark as an asset.")
            return {"CANCELLED"}
        profile = str(collection.get(PROFILE_KEY, ""))
        profile_tag = profile.removeprefix("result_publication.") if profile else "saved-result"
        task_tag = state.last.task_id if collection.session_uid == state.last.collection_uid else ""
        tags = tuple(tag for tag in ("dissect3d", profile_tag, task_tag) if tag)
        description = f"Dissect3D imported result ({profile_tag})"
        mark_collection_as_asset(collection, description=description, tags=tags)
        self.report({"INFO"}, f'Marked "{collection.name}" as an Asset Browser asset')
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_copy_diagnostic_summary(bpy.types.Operator):
    """Copy a redacted diagnostic summary to the clipboard"""

    bl_idname = "dissect3d.copy_diagnostic_summary"
    bl_label = "Copy Redacted Diagnostic Summary"
    bl_options = set()

    def execute(self, context):
        context.window_manager.clipboard = _build_diagnostic_text()
        self.report({"INFO"}, "Copied redacted diagnostic summary to clipboard")
        return {"FINISHED"}


class DISSECT3D_OT_save_diagnostic_summary(bpy.types.Operator):
    """Save a redacted diagnostic summary as a JSON file"""

    bl_idname = "dissect3d.save_diagnostic_summary"
    bl_label = "Save Redacted Diagnostic Summary"
    bl_options = set()

    filepath: StringProperty(subtype="FILE_PATH", default="dissect3d-diagnostic.json", options={"HIDDEN", "SKIP_SAVE"})
    filter_glob: StringProperty(default="*.json", options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        target = Path(bpy.path.abspath(self.filepath))
        try:
            target.write_text(_build_diagnostic_text(), encoding="utf-8")
        except OSError:
            self.report({"ERROR"}, "Could not save the diagnostic summary. Check the destination path and permissions.")
            return {"CANCELLED"}
        self.report({"INFO"}, "Saved redacted diagnostic summary")
        return {"FINISHED"}


class DISSECT3D_OT_dismiss_saved_result(bpy.types.Operator):
    """Close the opened result and delete its temporary copy. The scene does not change"""

    bl_idname = "dissect3d.dismiss_saved_result"
    bl_label = "Dismiss"
    bl_options = set()

    @classmethod
    def poll(cls, context):
        return state.preview is not None or state.notice is not None

    def execute(self, context):
        _release()
        _redraw()
        return {"FINISHED"}


def _draw_target(layout: bpy.types.UILayout, target: Target) -> None:
    column = layout.column(align=True)
    column.label(text=f"Scene: {target.scene_name() or 'no longer available'}", icon="SCENE_DATA")
    column.label(text=f"View layer: {target.view_layer}", icon="RENDERLAYERS")


def _draw_text(layout: bpy.types.UILayout, context: bpy.types.Context, text: str, icon: str = "NONE") -> None:
    """Draw wrapped text, because Blender cuts labels off at the sidebar edge."""
    characters = int(context.region.width / (7 * context.preferences.system.ui_scale)) - 8
    column = layout.column(align=True)
    for index, line in enumerate(wrap(text, max(characters, 16))):
        column.label(text=line, icon="BLANK1" if index and icon != "NONE" else icon)


def _coordinate_note(part_set: PartSet) -> str:
    if part_set.profile == WHOLE_MESH_FEATURE:
        return (
            "glTF +Y up converts to Blender +Z up while keeping your scene units unchanged. "
            "Physical scale is unmeasured unless verified separately."
        )
    return (
        "The result does not state its axes, units, scale or handedness. "
        "Coordinates are imported as saved and scene units stay as they are."
    )


def _format_label(part_set: PartSet) -> str:
    if part_set.profile == WHOLE_MESH_FEATURE:
        return "whole-mesh-1.0 (GLB)"
    if part_set.profile == RP_0_1_FEATURE:
        return "rp-0.1 (OBJ)"
    if part_set.profile == PART_SET_FEATURE:
        return "part-set-1.0 (OBJ)"
    return f"{part_set.profile} ({part_set.format.upper()})"


class VIEW3D_PT_dissect3d_saved_result(bpy.types.Panel):
    bl_label = "Saved Result"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Dissect3D"

    def draw(self, context):
        layout = self.layout
        layout.operator(DISSECT3D_OT_open_saved_result.bl_idname, icon="FILE_FOLDER")
        preview, notice = state.preview, state.notice
        if notice:
            box = layout.box()
            _draw_text(box, context, f"{notice.kind.capitalize()}: {notice}", "ERROR")
        if preview:
            self._draw_preview(context, preview)
        if preview or notice:
            layout.operator(DISSECT3D_OT_dismiss_saved_result.bl_idname, icon="X")

        asset_col = DISSECT3D_OT_mark_collection_as_asset._find_collection(context)
        if asset_col is not None and asset_col.asset_data is None:
            mark = layout.operator(DISSECT3D_OT_mark_collection_as_asset.bl_idname, icon="ASSET_MANAGER")
            mark.collection_uid = asset_col.session_uid

        diag = layout.box()
        diag.label(text="Diagnostics (Redacted)", icon="INFO")
        row = diag.row(align=True)
        row.operator(DISSECT3D_OT_copy_diagnostic_summary.bl_idname, text="Copy", icon="COPYDOWN")
        row.operator(DISSECT3D_OT_save_diagnostic_summary.bl_idname, text="Save", icon="FILE_TICK")

    def _draw_preview(self, context: bpy.types.Context, preview: Preview) -> None:
        layout = self.layout
        box = layout.box()
        box.label(text="Import into")
        _draw_target(box, preview.target)
        if preview.bundle is None:
            layout.label(text="Checking the saved result…", icon="TIME")
            return

        part_set = preview.bundle.part_set
        box = layout.box()
        part_word = "part" if len(part_set.parts) == 1 else "parts"
        box.label(text=f"Verified, {len(part_set.parts)} {part_word}", icon="CHECKMARK")
        _draw_text(box, context, f"Result: {part_set.result_id}")
        _draw_text(box, context, f"Profile: {_format_label(part_set)}")
        _draw_text(box, context, _coordinate_note(part_set), "INFO")
        for warning in preview.bundle.warnings:
            _draw_text(box, context, f"Warning: {warning}", "ERROR")

        if advice := preview.target.advice(context):
            _draw_text(layout, context, advice, "ERROR")
            return
        try:
            existing = find_existing(context.scene, part_set)
        except ImportIssue as issue:
            _draw_text(layout, context, str(issue), "ERROR")
            return

        ui = context.window_manager.dissect3d_preview_ui
        layout.label(text="Placement")
        layout.prop(ui, "placement", text="")

        if existing:
            selected_uid = existing[0].session_uid if len(existing) == 1 else int(ui.target_uid or "0")
            if len(existing) == 1:
                _draw_text(layout, context, f'This scene already contains this result in "{existing[0].name}".', "INFO")
            else:
                _draw_text(layout, context, f"This scene contains {len(existing)} copies of this result.", "INFO")
                layout.prop(ui, "target_uid", text="Target Copy")

            chosen = next((col for col in existing if col.session_uid == selected_uid), None)
            show = layout.operator(DISSECT3D_OT_show_existing_collection.bl_idname, icon="OUTLINER_COLLECTION")
            show.preview_id = preview.preview_id
            show.target_uid = selected_uid

            replace_row = layout.row()
            if chosen is None:
                reason = "Choose which existing collection to replace above."
            else:
                reason = replace_eligibility(context.scene, part_set, chosen)
            replace_row.enabled = reason is None
            replace = replace_row.operator(
                DISSECT3D_OT_import_saved_parts.bl_idname,
                text="Replace Existing Collection",
                icon="FILE_REFRESH",
            )
            replace.preview_id = preview.preview_id
            replace.choice = "REPLACE"
            replace.placement = ui.placement
            replace.target_uid = selected_uid
            if reason is not None:
                _draw_text(layout, context, reason, "INFO")

        action = layout.operator(
            DISSECT3D_OT_import_saved_parts.bl_idname,
            text="Import Another Copy" if existing else "Import Parts",
            icon="IMPORT",
        )
        action.preview_id = preview.preview_id
        action.choice = "COPY" if existing else "NEW"
        action.placement = ui.placement


def _menu_func_import(self: bpy.types.Menu, _context: bpy.types.Context) -> None:
    self.layout.operator(DISSECT3D_OT_open_saved_result.bl_idname, text="Dissect3D Saved Result (.json)")


@persistent
def _on_load_pre(*_: object) -> None:
    _release()
    state.last = _LastOutcome()


_CLASSES = (
    DISSECT3D_PG_preview_ui,
    DISSECT3D_OT_open_saved_result,
    DISSECT3D_FH_saved_result,
    DISSECT3D_OT_import_saved_parts,
    DISSECT3D_OT_show_existing_collection,
    DISSECT3D_OT_mark_collection_as_asset,
    DISSECT3D_OT_copy_diagnostic_summary,
    DISSECT3D_OT_save_diagnostic_summary,
    DISSECT3D_OT_dismiss_saved_result,
    VIEW3D_PT_dissect3d_saved_result,
)


def register() -> None:
    registered = []
    prop_added = False
    menu_added = False
    try:
        for cls in _CLASSES:
            bpy.utils.register_class(cls)
            registered.append(cls)
        bpy.types.WindowManager.dissect3d_preview_ui = PointerProperty(type=DISSECT3D_PG_preview_ui)
        prop_added = True
        bpy.types.TOPBAR_MT_file_import.append(_menu_func_import)
        menu_added = True
        if _on_load_pre not in bpy.app.handlers.load_pre:
            bpy.app.handlers.load_pre.append(_on_load_pre)
    except BaseException:
        if _on_load_pre in bpy.app.handlers.load_pre:
            bpy.app.handlers.load_pre.remove(_on_load_pre)
        if menu_added:
            bpy.types.TOPBAR_MT_file_import.remove(_menu_func_import)
        if prop_added and hasattr(bpy.types.WindowManager, "dissect3d_preview_ui"):
            del bpy.types.WindowManager.dissect3d_preview_ui
        for cls in reversed(registered):
            bpy.utils.unregister_class(cls)
        raise


def unregister() -> None:
    _release()
    state.last = _LastOutcome()
    remove_scratch()
    if _on_load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_on_load_pre)
    bpy.types.TOPBAR_MT_file_import.remove(_menu_func_import)
    if hasattr(bpy.types.WindowManager, "dissect3d_preview_ui"):
        del bpy.types.WindowManager.dissect3d_preview_ui
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
