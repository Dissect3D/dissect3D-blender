# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Engine installation discovery, connection controls, and Blender preferences."""

from dataclasses import dataclass
from pathlib import Path
from textwrap import wrap
from typing import Any

import bpy
from bpy.props import BoolProperty, StringProperty

from ..client.bootstrap import (
    InstallDiscoveryError,
    InvalidInstallOverrideError,
    MissingInstallError,
    read_install_metadata,
    resolve_install,
)
from ..core.connection import should_auto_start
from ..core.diagnostics import should_show_update_hint
from . import bridge as bridge_mod

ROOT_PACKAGE = __package__.rsplit(".", 1)[0]
_ENGINE_SITE_URL = "https://dissect3d.com"


@dataclass
class _EngineState:
    """Local discovery and connection status shown by the engine panel."""

    discovery_checked: bool = False
    discovery_status: str = "unchecked"
    discovered_root: Path | None = None
    install_metadata: dict[str, Any] | None = None
    discovery_error: str | None = None
    connection_state: str = "disconnected"
    session_info: dict[str, Any] | None = None
    last_error: str | None = None
    last_error_category: str | None = None
    online_access_hint: bool = False
    initial_check_scheduled: bool = False
    engine_status: str = "unknown"
    stop_state: str | None = None
    stop_message: str | None = None
    pending_stop_instance_id: str | None = None
    pending_stop_reason: str | None = None

    def reset(self) -> None:
        self.discovery_checked = False
        self.discovery_status = "unchecked"
        self.discovered_root = None
        self.install_metadata = None
        self.discovery_error = None
        self.connection_state = "disconnected"
        self.session_info = None
        self.last_error = None
        self.last_error_category = None
        self.online_access_hint = False
        self.initial_check_scheduled = False
        self.engine_status = "unknown"
        self.stop_state = None
        self.stop_message = None
        self.pending_stop_instance_id = None
        self.pending_stop_reason = None


_state = _EngineState()


def _redraw() -> None:
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _get_prefs(context: bpy.types.Context | None = None) -> bpy.types.AddonPreferences | None:
    ctx = context or bpy.context
    prefs = getattr(ctx, "preferences", None)
    if prefs is None:
        return None
    addon = prefs.addons.get(ROOT_PACKAGE)
    return addon.preferences if addon is not None else None


def _get_override_raw(context: bpy.types.Context | None = None) -> str:
    prefs = _get_prefs(context)
    raw = getattr(prefs, "install_override", "") if prefs is not None else ""
    return raw.strip() if isinstance(raw, str) else ""


def recheck_local_discovery(context: bpy.types.Context | None = None) -> None:
    """Perform bounded local installation discovery without spawning processes or network."""
    override_raw = _get_override_raw(context)
    override: Path | None = None
    if override_raw:
        override = Path(bpy.path.abspath(override_raw))
    try:
        cli, _ = resolve_install(override)
        root = cli.parent.parent
        _state.discovered_root = root
        _state.install_metadata = read_install_metadata(root)
        _state.discovery_status = "ready"
        _state.discovery_error = None
    except InvalidInstallOverrideError as exc:
        _state.discovered_root = None
        _state.install_metadata = None
        _state.discovery_status = "invalid_override"
        _state.discovery_error = str(exc)
    except (MissingInstallError, InstallDiscoveryError) as exc:
        _state.discovered_root = None
        _state.install_metadata = None
        _state.discovery_status = "missing"
        _state.discovery_error = str(exc)
    _state.discovery_checked = True


def _initial_discovery_timer() -> None:
    _state.initial_check_scheduled = False
    recheck_local_discovery()
    _redraw()
    return None


def _schedule_initial_discovery() -> None:
    if _state.initial_check_scheduled:
        return
    _state.initial_check_scheduled = True
    if not bpy.app.timers.is_registered(_initial_discovery_timer):
        bpy.app.timers.register(_initial_discovery_timer, first_interval=0.0)


def _request_setup(op: str, *, connecting: bool = True) -> bool:
    """Use one local-only setup path for Connect, Start and new profiles."""
    _state.last_error = None
    _state.last_error_category = None
    try:
        storage = bpy.utils.extension_path_user(ROOT_PACKAGE, create=True)
        bridge_mod.bridge.request(op, root=str(_state.discovered_root), storage=str(storage), online=False)
    except (OSError, bridge_mod.BridgeError) as exc:
        _state.last_error = f"Could not start local setup. {exc}"
        _redraw()
        return False
    if connecting:
        _state.connection_state = "connecting"
    _redraw()
    return True


def _on_bridge_response(_req_id: int, op: str, ok: bool, payload: dict[str, Any]) -> None:
    if op == "start_engine":
        if ok:
            _state.engine_status = "running"
            if _state.connection_state == "connecting":
                if not _request_setup("connect"):
                    bridge_mod.bridge.close()
            else:
                bridge_mod.bridge.close()
        else:
            _state.connection_state = "disconnected"
            _state.last_error = str(payload.get("message") or "Failed to start local engine")
            cat = payload.get("category")
            _state.last_error_category = cat if isinstance(cat, str) else None
            bridge_mod.bridge.close()
        _redraw()
        return

    if op == "recheck_engine":
        if _state.stop_state in ("stop_requested", "stop_unconfirmed"):
            if ok:
                _state.stop_message = "The engine is still responding. Shutdown may be in progress."
            else:
                _state.stop_state = "stop_unconfirmed"
                _state.stop_message = "Cannot verify the original engine. Its exit is unconfirmed."
            _redraw()
        return

    if op == "stop_engine":
        if ok:
            status = payload.get("status")
            if status == "needs_confirmation":
                _state.stop_state = "needs_confirmation"
                _state.pending_stop_instance_id = payload.get("instance_id")
                _state.pending_stop_reason = payload.get("reason")
                _state.stop_message = "Other applications' work may be interrupted."
            elif status == "stop_requested":
                _state.stop_state = "stop_requested"
                _state.pending_stop_instance_id = None
                _state.pending_stop_reason = None
                _state.stop_message = "Stop requested"
            elif status == "stop_unconfirmed":
                _state.stop_state = "stop_unconfirmed"
                _state.pending_stop_instance_id = None
                _state.pending_stop_reason = None
                _state.stop_message = str(payload.get("message") or "Stop unconfirmed. Use Recheck.")
            elif status == "failed":
                _state.stop_state = None
                _state.pending_stop_instance_id = None
                _state.pending_stop_reason = None
                _state.last_error = str(payload.get("message") or "Stop failed")
                if payload.get("offer_reconnect"):
                    _state.last_error_category = "incompatible"
        else:
            _state.stop_state = None
            _state.pending_stop_instance_id = None
            _state.pending_stop_reason = None
            _state.last_error = str(payload.get("message") or "Stop failed")
        _redraw()
        return

    if op not in ("connect", "authorize", "new_connection"):
        return
    if ok:
        _state.connection_state = "connected"
        _state.session_info = payload
        _state.last_error = None
        _state.last_error_category = None
        _state.engine_status = "running"
        _state.stop_state = None
        _state.stop_message = None
        _state.pending_stop_instance_id = None
        _state.pending_stop_reason = None
    else:
        _state.last_error = str(payload.get("message") or "Connection failed")
        cat = payload.get("category")
        _state.last_error_category = cat if isinstance(cat, str) else None
        if not (op == "authorize" and _state.connection_state == "connected"):
            _state.connection_state = "disconnected"
            _state.session_info = None
            bridge_mod.bridge.close()
    _redraw()


def _on_bridge_disconnect(reason: str | None) -> None:
    _state.connection_state = "disconnected"
    _state.session_info = None
    if reason:
        _state.last_error = reason
    _redraw()


def _draw_text(layout: bpy.types.UILayout, context: bpy.types.Context, text: str, icon: str = "NONE") -> None:
    region = getattr(context, "region", None)
    width = region.width if region is not None else 240
    scale = context.preferences.system.ui_scale
    characters = max(int(width / (7 * scale)) - 8, 16)
    col = layout.column(align=True)
    for index, line in enumerate(wrap(text, characters)):
        col.label(text=line, icon="BLANK1" if index and icon != "NONE" else icon)


def _has_execution_grants(info: dict[str, Any] | None) -> bool:
    if not isinstance(info, dict):
        return False
    return "needs_access" not in info.get("access", {}).values()


def diagnostic_context() -> dict[str, Any]:
    """Return non-sensitive connected engine metadata for the redacted diagnostic summary."""
    info = _state.session_info if isinstance(_state.session_info, dict) else {}
    meta = _state.install_metadata if isinstance(_state.install_metadata, dict) else {}
    caps: list[str] = []
    raw_caps = info.get("capabilities")
    if isinstance(raw_caps, dict):
        for group, val in raw_caps.items():
            if isinstance(group, str):
                caps.append(group)
            if isinstance(val, dict):
                feats = val.get("supported_features")
                if isinstance(feats, list):
                    caps.extend(f for f in feats if isinstance(f, str))
    return {
        "engine_version": info.get("engine_version") or meta.get("engine_version"),
        "cli_version": info.get("cli_version") or meta.get("cli_version"),
        "endpoint_kind": info.get("endpoint_kind"),
        "capabilities": tuple(dict.fromkeys(caps)),
    }


class DISSECT3D_AP_preferences(bpy.types.AddonPreferences):
    bl_idname = ROOT_PACKAGE

    install_override: StringProperty(
        name="Installation Folder",
        description="Optional manual path to a Dissect3D installation directory",
        subtype="DIR_PATH",
        default="",
    )
    auto_start_engine: BoolProperty(
        name="Auto-start local engine on Connect",
        description="Start the local Dissect3D engine automatically when confirmed stopped",
        default=True,
    )

    def draw(self, context: bpy.types.Context) -> None:
        layout = self.layout
        row = layout.row(align=True)
        row.prop(self, "install_override")
        if self.install_override.strip():
            row.operator(DISSECT3D_OT_clear_install_override.bl_idname, text="", icon="X")
        layout.prop(self, "auto_start_engine")


class DISSECT3D_OT_recheck_engine(bpy.types.Operator):
    """Recheck the local Dissect3D installation without starting processes or network"""

    bl_idname = "dissect3d.recheck_engine"
    bl_label = "Recheck"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return True

    def execute(self, context: bpy.types.Context) -> set[str]:
        if _state.connection_state == "connected" and _state.stop_state in ("stop_requested", "stop_unconfirmed"):
            bridge_mod.bridge.request("recheck_engine", coalesce=True)
        else:
            recheck_local_discovery(context)
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_clear_install_override(bpy.types.Operator):
    """Clear the manual Dissect3D installation path override"""

    bl_idname = "dissect3d.clear_install_override"
    bl_label = "Clear Override"
    bl_options = set()

    @classmethod
    def poll(cls, context: bpy.types.Context) -> bool:
        return bool(_get_override_raw(context))

    def execute(self, context: bpy.types.Context) -> set[str]:
        prefs = _get_prefs(context)
        if prefs is not None:
            prefs.install_override = ""
        recheck_local_discovery(context)
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_connect_engine(bpy.types.Operator):
    """Connect Blender to the local Dissect3D engine"""

    bl_idname = "dissect3d.connect_engine"
    bl_label = "Connect"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return _state.connection_state == "disconnected" and _state.discovery_status == "ready"

    def execute(self, context: bpy.types.Context) -> set[str]:
        recheck_local_discovery(context)
        if _state.discovery_status != "ready":
            self.report({"ERROR"}, _state.discovery_error or "Dissect3D installation not found")
            return {"CANCELLED"}
        auto_start = bool(getattr(_get_prefs(context), "auto_start_engine", True))
        start_first = should_auto_start(_state.engine_status, auto_start_enabled=auto_start)
        return {"FINISHED"} if _request_setup("start_engine" if start_first else "connect") else {"CANCELLED"}


class DISSECT3D_OT_start_engine(bpy.types.Operator):
    """Start the local Dissect3D engine when confirmed stopped without enrolling"""

    bl_idname = "dissect3d.start_engine"
    bl_label = "Start Engine"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return (
            _state.connection_state == "disconnected"
            and _state.discovery_status == "ready"
            and _state.engine_status == "confirmed_stopped"
        )

    def execute(self, context: bpy.types.Context) -> set[str]:
        recheck_local_discovery(context)
        if _state.discovery_status != "ready" or _state.engine_status != "confirmed_stopped":
            self.report({"ERROR"}, "Engine is not confirmed stopped")
            return {"CANCELLED"}
        return {"FINISHED"} if _request_setup("start_engine", connecting=False) else {"CANCELLED"}


class DISSECT3D_OT_stop_engine(bpy.types.Operator):
    """Request explicit shutdown of the verified local Dissect3D engine"""

    bl_idname = "dissect3d.stop_engine"
    bl_label = "Stop Engine"
    bl_options = set()

    confirmed: BoolProperty(default=False, options={"SKIP_SAVE"})
    expected_instance_id: StringProperty(default="", options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return _state.connection_state == "connected"

    def execute(self, _context: bpy.types.Context) -> set[str]:
        if _state.connection_state != "connected" or not isinstance(_state.session_info, dict):
            self.report({"ERROR"}, "Not connected to local Dissect3D engine")
            return {"CANCELLED"}
        current_instance = _state.session_info.get("instance_id")
        if not isinstance(current_instance, str) or not current_instance:
            self.report({"ERROR"}, "Verified engine instance is unavailable")
            return {"CANCELLED"}
        if self.expected_instance_id and self.expected_instance_id != current_instance:
            _state.pending_stop_instance_id = None
            _state.pending_stop_reason = None
            _state.stop_state = None
            _state.last_error = "Engine instance changed. Reconnect before stopping."
            _state.last_error_category = "incompatible"
            _redraw()
            return {"CANCELLED"}
        _state.last_error = None
        _state.last_error_category = None
        bridge_mod.bridge.request(
            "stop_engine",
            instance_id=current_instance,
            confirmed=bool(self.confirmed),
        )
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_cancel_stop_engine(bpy.types.Operator):
    """Dismiss the pending Stop Engine confirmation without sending any request"""

    bl_idname = "dissect3d.cancel_stop_engine"
    bl_label = "Cancel"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return _state.stop_state == "needs_confirmation"

    def execute(self, _context: bpy.types.Context) -> set[str]:
        _state.pending_stop_instance_id = None
        _state.pending_stop_reason = None
        _state.stop_state = None
        _state.stop_message = None
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_disconnect(bpy.types.Operator):
    """Disconnect Blender from the local Dissect3D helper without stopping the engine"""

    bl_idname = "dissect3d.disconnect"
    bl_label = "Disconnect"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return _state.connection_state in ("connected", "reconnecting")

    def execute(self, _context: bpy.types.Context) -> set[str]:
        bridge_mod.bridge.close()
        _state.connection_state = "disconnected"
        _state.session_info = None
        _state.last_error = None
        _state.last_error_category = None
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_authorize_engine(bpy.types.Operator):
    """Request access to submit and manage jobs from Blender"""

    bl_idname = "dissect3d.authorize_engine"
    bl_label = "Authorize Access"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return _state.connection_state == "connected" and not _has_execution_grants(_state.session_info)

    def execute(self, _context: bpy.types.Context) -> set[str]:
        bridge_mod.bridge.request("authorize", online=False)
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_new_connection(bpy.types.Operator):
    """Set up a new connection while keeping existing connection profiles"""

    bl_idname = "dissect3d.new_connection"
    bl_label = "Set Up New Connection"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return _state.connection_state != "connecting" and _state.discovery_status == "ready"

    def invoke(self, context: bpy.types.Context, _event: bpy.types.Event) -> set[str]:
        return context.window_manager.invoke_confirm(self, _event)

    def execute(self, context: bpy.types.Context) -> set[str]:
        recheck_local_discovery(context)
        if _state.discovery_status != "ready":
            self.report({"ERROR"}, _state.discovery_error or "Dissect3D installation not found")
            return {"CANCELLED"}
        return {"FINISHED"} if _request_setup("new_connection") else {"CANCELLED"}


class DISSECT3D_OT_open_engine_site(bpy.types.Operator):
    """Open the Dissect3D website in your browser when Online Access is enabled"""

    bl_idname = "dissect3d.open_engine_site"
    bl_label = "Get Dissect3D Engine"
    bl_options = set()

    url: StringProperty(default=_ENGINE_SITE_URL, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return True

    def execute(self, _context: bpy.types.Context) -> set[str]:
        if not bpy.app.online_access:
            _state.online_access_hint = True
            self.report(
                {"INFO"},
                "Enable Online Access in Edit -> Preferences -> System -> Network -> Allow Online Access.",
            )
            _redraw()
            return {"CANCELLED"}
        _state.online_access_hint = False
        target = self.url if self.url.startswith(_ENGINE_SITE_URL) else _ENGINE_SITE_URL
        bpy.ops.wm.url_open(url=target)
        return {"FINISHED"}


class VIEW3D_PT_dissect3d_engine(bpy.types.Panel):
    bl_label = "Engine"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Dissect3D"

    def draw(self, context: bpy.types.Context) -> None:
        layout = self.layout
        if not _state.discovery_checked and not _state.initial_check_scheduled:
            _schedule_initial_discovery()

        if not _state.discovery_checked:
            layout.label(text="Checking local installation…", icon="TIME")
            layout.operator(DISSECT3D_OT_recheck_engine.bl_idname, icon="FILE_REFRESH")
            return

        if _state.discovery_status != "ready":
            box = layout.box()
            if _state.discovery_status == "invalid_override":
                _draw_text(box, context, "The manual installation override is invalid.", "ERROR")
                box.operator(DISSECT3D_OT_clear_install_override.bl_idname, icon="X")
            else:
                _draw_text(box, context, "Dissect3D engine installation not found.", "INFO")
            row = layout.row(align=True)
            op = row.operator(DISSECT3D_OT_open_engine_site.bl_idname, text="Get Dissect3D Engine", icon="URL")
            op.url = _ENGINE_SITE_URL
            row.operator(DISSECT3D_OT_recheck_engine.bl_idname, icon="FILE_REFRESH")
        elif _state.connection_state == "disconnected":
            layout.label(text="Local engine installed (Disconnected)", icon="UNLINKED")
            _draw_text(layout, context, "Connect Blender to submit and manage local jobs.")
            row = layout.row(align=True)
            row.operator(DISSECT3D_OT_connect_engine.bl_idname, icon="LINKED")
            if _state.engine_status == "confirmed_stopped":
                row.operator(DISSECT3D_OT_start_engine.bl_idname, icon="PLAY")
            row.operator(DISSECT3D_OT_recheck_engine.bl_idname, icon="FILE_REFRESH")
        elif _state.connection_state == "connecting":
            layout.label(text="Connecting to local engine…", icon="TIME")
        else:
            info = _state.session_info or {}
            layout.label(text="Connected to local engine", icon="CHECKMARK")
            if "unsupported" in info.get("access", {}).values():
                _draw_text(layout, context, "Some job actions require a compatible engine version.", "INFO")
            if not _has_execution_grants(info):
                box = layout.box()
                _draw_text(box, context, "Authorize access to submit and manage jobs.", "INFO")
                box.operator(DISSECT3D_OT_authorize_engine.bl_idname, icon="UNLOCKED")

            actions = layout.column(align=True)
            actions.operator(DISSECT3D_OT_disconnect.bl_idname, icon="UNLINKED")
            actions.operator(DISSECT3D_OT_new_connection.bl_idname, text="New Connection", icon="PLUS")
            layout.operator(DISSECT3D_OT_stop_engine.bl_idname, icon="CANCEL")

            if _state.stop_state == "needs_confirmation" and _state.pending_stop_instance_id:
                cbox = layout.box()
                _draw_text(
                    cbox,
                    context,
                    _state.stop_message or "Other applications' work may be interrupted.",
                    "ERROR",
                )
                crow = cbox.row(align=True)
                confirm_op = crow.operator(DISSECT3D_OT_stop_engine.bl_idname, text="Confirm Stop", icon="CANCEL")
                confirm_op.confirmed = True
                confirm_op.expected_instance_id = _state.pending_stop_instance_id
                crow.operator(DISSECT3D_OT_cancel_stop_engine.bl_idname, text="Cancel")
            elif _state.stop_state == "stop_requested":
                sbox = layout.box()
                _draw_text(sbox, context, _state.stop_message or "Stop requested", "INFO")
                sbox.operator(DISSECT3D_OT_recheck_engine.bl_idname, icon="FILE_REFRESH")
            elif _state.stop_state == "stop_unconfirmed":
                sbox = layout.box()
                _draw_text(
                    sbox,
                    context,
                    _state.stop_message or "Stop unconfirmed. Use Recheck to verify engine status.",
                    "ERROR",
                )
                sbox.operator(DISSECT3D_OT_recheck_engine.bl_idname, icon="FILE_REFRESH")

            if should_show_update_hint(info):
                ubox = layout.box()
                _draw_text(ubox, context, "An engine update is available.", "INFO")
                op = ubox.operator(DISSECT3D_OT_open_engine_site.bl_idname, text="Visit dissect3d.com", icon="URL")
                op.url = _ENGINE_SITE_URL

            header, details = layout.panel("dissect3d_engine_details", default_closed=True)
            header.label(text="Technical Details", icon="INFO")
            if details is not None:
                details.label(text=f"API: {info.get('api_version') or 'unknown'}")
                details.label(text=f"Engine: {info.get('engine_version') or 'unknown'}")
                if info.get("cli_version"):
                    details.label(text=f"CLI: {info['cli_version']}")
                _draw_text(details, context, f"Instance: {info.get('instance_id') or 'unknown'}")
                _draw_text(details, context, f"Client: {info.get('client_id') or 'unknown'}")

        if _state.last_error:
            err_box = layout.box()
            _draw_text(err_box, context, _state.last_error, "ERROR")
            if _state.last_error_category == "incompatible":
                err_box.operator(DISSECT3D_OT_new_connection.bl_idname, icon="PLUS")

        if _state.online_access_hint:
            hint = layout.box()
            _draw_text(
                hint,
                context,
                "Online Access is disabled. Enable Edit -> Preferences -> System -> Network -> Allow Online Access.",
                "INFO",
            )


_CLASSES = (
    DISSECT3D_OT_clear_install_override,
    DISSECT3D_AP_preferences,
    DISSECT3D_OT_recheck_engine,
    DISSECT3D_OT_connect_engine,
    DISSECT3D_OT_start_engine,
    DISSECT3D_OT_stop_engine,
    DISSECT3D_OT_cancel_stop_engine,
    DISSECT3D_OT_disconnect,
    DISSECT3D_OT_authorize_engine,
    DISSECT3D_OT_new_connection,
    DISSECT3D_OT_open_engine_site,
    VIEW3D_PT_dissect3d_engine,
)


def register() -> None:
    _state.reset()
    bridge_mod.bridge.set_callbacks(on_response=_on_bridge_response, on_disconnect=_on_bridge_disconnect)
    bridge_mod.register()
    registered = []
    try:
        for cls in _CLASSES:
            bpy.utils.register_class(cls)
            registered.append(cls)
    except BaseException:
        for cls in reversed(registered):
            bpy.utils.unregister_class(cls)
        bridge_mod.unregister()
        bridge_mod.bridge.set_callbacks(on_response=None, on_disconnect=None)
        raise


def unregister() -> None:
    if bpy.app.timers.is_registered(_initial_discovery_timer):
        bpy.app.timers.unregister(_initial_discovery_timer)
    bridge_mod.unregister()
    bridge_mod.bridge.set_callbacks(on_response=None, on_disconnect=None)
    _state.reset()
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
