# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Sidebar, artist actions and the lifetime of the one result being previewed."""

from collections.abc import Generator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from textwrap import wrap
from time import perf_counter
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from bpy.props import EnumProperty, StringProperty

from .bundle import VerifiedBundle, inspect_bundle_steps, remove_scratch
from .manifest import MANIFEST_FILENAME, ImportIssue, IssueKind
from .scene import find_existing, focus_collection, import_parts

_SLICE_SECONDS = 0.010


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
        """Explain how to continue where this is not the current target, or return None where it is."""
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
    preview_id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self):
        # Blender finds a registered timer by identity, so keep this exact callable.
        self.timer = partial(_advance, self)


@dataclass
class _State:
    preview: Preview | None = None
    notice: ImportIssue | None = None


state = _State()


def _redraw() -> None:
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _release(notice: ImportIssue | None = None) -> None:
    """End the current preview and delete its private files."""
    preview, state.preview, state.notice = state.preview, None, notice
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
        preview.steps, preview.bundle = None, done.value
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
        _release()
        _redraw()
        self._target = Target.capture(context)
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
            return _fail(self, state.notice)
        preview = Preview(target, inspect_bundle_steps(Path(bpy.path.abspath(self.filepath))))
        bpy.app.timers.register(preview.timer)
        state.preview = preview
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_import_saved_parts(bpy.types.Operator):
    """Add every part of the verified result to the target scene in one new collection"""

    bl_idname = "dissect3d.import_saved_parts"
    bl_label = "Import Parts"
    # Without REGISTER, adjusting the last operation would undo this import to repeat an earlier one.
    bl_options = {"REGISTER", "UNDO"}

    preview_id: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    choice: EnumProperty(
        items=(
            ("NEW", "Import Parts", "Import a result that this scene does not contain"),
            ("COPY", "Import Another Copy", "Add a separate copy of a result that this scene contains"),
        ),
        options={"HIDDEN", "SKIP_SAVE"},
    )

    @classmethod
    def poll(cls, context):
        return _confirmable(cls, context)

    def execute(self, context):
        preview = state.preview
        if self.preview_id != preview.preview_id:
            return _outdated(self)
        notice = None
        try:
            if bool(find_existing(context.scene, preview.bundle.part_set)) != (self.choice == "COPY"):
                return _outdated(self)
            collection = import_parts(context, preview.bundle)
        except ImportIssue as issue:
            notice = issue
        _release(notice)
        if notice:
            return _fail(self, notice)
        self.report({"INFO"}, f'Imported {len(collection.objects)} parts into "{collection.name}"')
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_show_existing_collection(bpy.types.Operator):
    """Select the collection that already holds this result. Nothing is imported"""

    bl_idname = "dissect3d.show_existing_collection"
    bl_label = "Show Existing Collection"
    bl_options = set()

    preview_id: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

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
            focus_collection(context, existing[0])
        except ImportIssue as issue:
            state.notice = issue
            return _fail(self, issue)
        self.report({"INFO"}, f'Showing "{existing[0].name}"')
        _redraw()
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
        box.label(text=f"Verified, {len(part_set.parts)} parts", icon="CHECKMARK")
        _draw_text(box, context, f"Result: {part_set.result_id}")
        _draw_text(
            box,
            context,
            "The result does not state its axes, units, scale or handedness. "
            "Coordinates are imported as saved and scene units stay as they are.",
            "INFO",
        )
        if advice := preview.target.advice(context):
            _draw_text(layout, context, advice, "ERROR")
            return
        try:
            existing = find_existing(context.scene, part_set)
        except ImportIssue as issue:
            _draw_text(layout, context, str(issue), "ERROR")
            return
        if existing:
            _draw_text(layout, context, f'This scene already contains this result in "{existing[0].name}".', "INFO")
            show = layout.operator(DISSECT3D_OT_show_existing_collection.bl_idname, icon="OUTLINER_COLLECTION")
            show.preview_id = preview.preview_id
        action = layout.operator(
            DISSECT3D_OT_import_saved_parts.bl_idname,
            text="Import Another Copy" if existing else "Import Parts",
            icon="IMPORT",
        )
        action.preview_id = preview.preview_id
        action.choice = "COPY" if existing else "NEW"


@persistent
def _on_load_pre(*_: object) -> None:
    _release()


_CLASSES = (
    DISSECT3D_OT_open_saved_result,
    DISSECT3D_OT_import_saved_parts,
    DISSECT3D_OT_show_existing_collection,
    DISSECT3D_OT_dismiss_saved_result,
    VIEW3D_PT_dissect3d_saved_result,
)


def register() -> None:
    registered = []
    try:
        for cls in _CLASSES:
            bpy.utils.register_class(cls)
            registered.append(cls)
        bpy.app.handlers.load_pre.append(_on_load_pre)
    except BaseException:
        for cls in reversed(registered):
            bpy.utils.unregister_class(cls)
        raise


def unregister() -> None:
    _release()
    remove_scratch()
    if _on_load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_on_load_pre)
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
