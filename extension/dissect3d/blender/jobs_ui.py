# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Observe jobs, manage submissions, and hand saved results to the import preview."""

from pathlib import Path
from textwrap import wrap
import time
from typing import Any

import bpy
from bpy.props import BoolProperty, StringProperty

from ..core.jobs import (
    ACTIVE_STATES,
    MAX_RECENT_JOBS,
    UNAVAILABLE_JOB_MESSAGE,
    ObservationTracker,
)
from ..core.submissions import can_retry
from . import bridge as bridge_mod
from . import engine_ui
from .saved_result_ui import Target, add_outcome_listener, remove_outcome_listener


# State belongs to the current connection and is cleared when that connection closes.
_observer = ObservationTracker()
_recent_ids: list[str] = []
_pending_records: list[dict[str, Any]] = []
_selected_record_id: str | None = None
_submission_inflight: bool = False
_last_submission_outcome: dict[str, Any] | None = None
_pending_job_reqs: dict[int, int] = {}
_pending_cancels: dict[int, str] = {}
_inflight_poll_gen: int | None = None
_last_cancel_effect: str | None = None
_session_generation: int = 0
_load_generation: int = 0
_inflight_saves: dict[int, dict[str, Any]] = {}
_completed_saves: dict[tuple[int, str, str], dict[str, Any]] = {}
_completed_imports: dict[tuple[int, str, str], dict[str, Any]] = {}
_pending_targets: dict[int, tuple[Target, int]] = {}
_submission_load_generations: dict[int, int] = {}
_record_targets: dict[str, tuple[Target, int]] = {}
_job_targets: dict[tuple[int, str], tuple[Target, int]] = {}
_listener_handle: object | None = None


def _capture_target(req_id: int, context: bpy.types.Context | None) -> None:
    if (
        context is not None
        and getattr(context, "window", None) is not None
        and getattr(context, "scene", None) is not None
        and getattr(context, "view_layer", None) is not None
    ):
        _pending_targets[req_id] = (Target.capture(context), _load_generation)


def request_submit(context: bpy.types.Context, *, source: str, binding: dict[str, Any]) -> int:
    """Dispatch a controlled job submission while capturing the active Blender target."""
    global _submission_inflight
    if _submission_inflight:
        raise bridge_mod.BridgeError("A submission action is already in progress")
    req_id = bridge_mod.bridge.request("submit", source=source, binding=binding)
    _submission_inflight = True
    _submission_load_generations[req_id] = _load_generation
    _capture_target(req_id, context)
    return req_id


def _is_captured_target_valid(context: bpy.types.Context, job_id: str) -> bool:
    entry = _job_targets.get((_session_generation, job_id))
    if entry is None:
        return False
    target, load_gen = entry
    return load_gen == _load_generation and target.is_current(context)


def _is_save_inflight_for(job_id: str | None, result_id: str | None) -> bool:
    for meta in _inflight_saves.values():
        if meta["session_gen"] == _session_generation and (
            meta["job_id"] == job_id or (result_id and meta["result_id"] == result_id)
        ):
            return True
    return False


def _sync_save_stage(snapshot: dict[str, Any] | None) -> None:
    """Restore local save and import status when a fresh job snapshot arrives."""
    if not isinstance(snapshot, dict):
        return
    job_id = snapshot.get("job_id")
    result_id = snapshot.get("result_id")
    if not isinstance(job_id, str) or not isinstance(result_id, str):
        return
    for meta in _inflight_saves.values():
        if meta["session_gen"] == _session_generation and meta["job_id"] == job_id and meta["result_id"] == result_id:
            snapshot["save"] = {"state": "saving", "folder": meta["folder"]}
            break
    else:
        saved = _completed_saves.get((_session_generation, job_id, result_id))
        if saved is not None:
            snapshot["save"] = dict(saved)
    imported = _completed_imports.get((_session_generation, job_id, result_id))
    if imported is not None:
        snapshot["import"] = dict(imported)


def _on_import_outcome(event: dict[str, Any]) -> None:
    event_manifest = event.get("manifest_path")
    if not isinstance(event_manifest, str) or not event_manifest:
        return
    try:
        resolved_event = Path(event_manifest).resolve()
    except OSError:
        return
    event_rid = event.get("result_id")
    matched_key: tuple[int, str, str] | None = None
    for (s_gen, jid, rid), save_info in _completed_saves.items():
        if s_gen != _session_generation or save_info.get("state") != "saved":
            continue
        saved_manifest = save_info.get("manifest_path")
        if not isinstance(saved_manifest, str) or not saved_manifest:
            continue
        try:
            if Path(saved_manifest).resolve() != resolved_event:
                continue
        except OSError:
            continue
        if event_rid is not None and event_rid != rid:
            continue
        matched_key = (s_gen, jid, rid)
        break
    if matched_key is None:
        return
    if event.get("error_category") is None and event.get("stage") == "import":
        imp_stage: dict[str, Any] = {"state": "imported", "collection": event.get("collection_name")}
    elif event.get("error_category") is not None:
        imp_stage = {"state": "failed", "message": event.get("error_message") or "Import failed"}
    else:
        return
    _completed_imports[matched_key] = imp_stage
    if isinstance(_observer.snapshot, dict) and _observer.snapshot.get("job_id") == matched_key[1]:
        _observer.snapshot["import"] = dict(imp_stage)
    _redraw()


def diagnostic_context() -> dict[str, Any]:
    """Return non-sensitive job/submission state for the redacted diagnostic summary."""
    snap = _observer.snapshot if isinstance(_observer.snapshot, dict) else {}
    outcome = _last_submission_outcome if isinstance(_last_submission_outcome, dict) else {}
    stage = "idle"
    if snap:
        imp = snap.get("import") if isinstance(snap.get("import"), dict) else {}
        sav = snap.get("save") if isinstance(snap.get("save"), dict) else {}
        if imp.get("state") not in (None, "idle"):
            stage = "import"
        elif sav.get("state") not in (None, "idle"):
            stage = "save"
        else:
            stage = "execution"
    elif outcome.get("status"):
        stage = "submission"
    return {
        "stage": stage,
        "error_category": "rejected" if outcome.get("status") == "rejected" else None,
        "job_id": snap.get("job_id") or outcome.get("job_id"),
        "result_id": snap.get("result_id"),
        "error_code": outcome.get("error_code"),
        "correlation_id": outcome.get("correlation_id"),
    }


def _active_record_id() -> str | None:
    if _selected_record_id is not None and any(r.get("record_id") == _selected_record_id for r in _pending_records):
        return _selected_record_id
    if _pending_records:
        rid = _pending_records[0].get("record_id")
        return rid if isinstance(rid, str) else None
    return None


def _remove_pending_record(record_id: str | None) -> None:
    global _pending_records, _selected_record_id
    if record_id is not None:
        _pending_records = [r for r in _pending_records if r.get("record_id") != record_id]
    _selected_record_id = _pending_records[0].get("record_id") if _pending_records else None


def _upsert_pending_record(record_id: str) -> None:
    global _pending_records, _selected_record_id
    if not any(r.get("record_id") == record_id for r in _pending_records):
        _pending_records = [{"record_id": record_id}, *_pending_records]
    _selected_record_id = record_id


def _is_connected() -> bool:
    return engine_ui._state.connection_state == "connected" and engine_ui._state.session_info is not None


def _can_use(operation: str) -> bool:
    info = engine_ui._state.session_info
    if not isinstance(info, dict):
        return False
    return info.get("access", {}).get(operation) == "ready"


def _redraw() -> None:
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


def _draw_text(layout: bpy.types.UILayout, context: bpy.types.Context, text: str, icon: str = "NONE") -> None:
    region = getattr(context, "region", None)
    width = region.width if region is not None else 240
    scale = context.preferences.system.ui_scale
    characters = max(int(width / (7 * scale)) - 8, 16)
    col = layout.column(align=True)
    for index, line in enumerate(wrap(text, characters)):
        col.label(text=line, icon="BLANK1" if index and icon != "NONE" else icon)


def _remember_local_recent(job_id: str) -> None:
    global _recent_ids
    _recent_ids = [job_id, *[item for item in _recent_ids if item != job_id]][:MAX_RECENT_JOBS]


def _observe_job() -> None:
    global _inflight_poll_gen
    if not _is_connected() or not _observer.observing:
        return None
    now = time.monotonic()
    due = _observer.should_poll(now=now)
    if not _observer.observing:
        _inflight_poll_gen = None
        return None
    if now - (_observer.last_drawn_at or 0) >= 0.25:
        _redraw()
    if due and _inflight_poll_gen != _observer.generation and _observer.job_id:
        gen = _observer.generation
        try:
            req_id = bridge_mod.bridge.request("job", job_id=_observer.job_id, coalesce=True)
        except (bridge_mod.BridgeError, OSError) as exc:
            _observer.record_poll_failure(str(exc), generation=gen, now=now)
        else:
            _pending_job_reqs[req_id] = gen
            _inflight_poll_gen = gen


def _set_pending_records(records: Any) -> None:
    global _pending_records, _selected_record_id
    if isinstance(records, list):
        _pending_records = [r for r in records if isinstance(r, dict) and isinstance(r.get("record_id"), str)]
        _selected_record_id = _active_record_id()


def _submission_error(payload: dict[str, Any], fallback: str) -> dict[str, Any]:
    return {
        "status": "error",
        "message": str(payload.get("message") or fallback),
        "error_code": payload.get("code"),
        "correlation_id": payload.get("correlation_id"),
    }


def _on_submission(req_id: int, ok: bool, payload: dict[str, Any]) -> None:
    global _submission_inflight, _last_submission_outcome
    _submission_inflight = False
    same_file = _submission_load_generations.pop(req_id, _load_generation) == _load_generation
    captured = _pending_targets.pop(req_id, None)
    if not ok:
        _last_submission_outcome = _submission_error(payload, "Submission failed")
        return

    _last_submission_outcome = dict(payload)
    status = payload.get("status")
    record_id = payload.get("record_id")
    if status == "unresolved" and isinstance(record_id, str):
        if same_file and captured is not None:
            _record_targets[record_id] = captured
        _upsert_pending_record(record_id)
        return

    if status in ("confirmed", "rejected"):
        _remove_pending_record(record_id if isinstance(record_id, str) else None)
    job_id = payload.get("job_id")
    if status != "confirmed" or not isinstance(job_id, str):
        return

    # Keep the receipt across file loads, but only follow the job in its original file.
    _remember_local_recent(job_id)
    if not same_file:
        return
    if captured is not None:
        _job_targets[(_session_generation, job_id)] = captured
    try:
        _open_job(bpy.context, job_id)
    except (bridge_mod.BridgeError, OSError):
        # The observation timer can retry the read without repeating the submission.
        pass


def _on_bridge_response(req_id: int, op: str, ok: bool, payload: dict[str, Any]) -> None:
    global _inflight_poll_gen, _last_cancel_effect, _recent_ids, _last_submission_outcome

    if op in ("connect", "new_connection") and ok:
        _reset_state()
        _set_pending_records(payload.get("pending_records"))
        try:
            bridge_mod.bridge.request("recent_jobs", coalesce=True)
        except (bridge_mod.BridgeError, OSError):
            pass
        _redraw()
        return

    if op == "pending_records" and ok:
        _set_pending_records(payload.get("records"))
        _redraw()
        return

    if op in ("submit", "resume_submission", "linked_retry"):
        _on_submission(req_id, ok, payload)
        _redraw()
        return

    if op == "discard_record":
        if ok:
            record_id = payload.get("record_id")
            if isinstance(record_id, str):
                _record_targets.pop(record_id, None)
            _remove_pending_record(record_id if isinstance(record_id, str) else None)
            if isinstance(_last_submission_outcome, dict) and _last_submission_outcome.get("record_id") == record_id:
                _last_submission_outcome = None
        else:
            _last_submission_outcome = _submission_error(payload, "Discard failed")
        _redraw()
        return

    if op == "recent_jobs" and ok:
        ids = payload.get("job_ids")
        if isinstance(ids, list):
            _recent_ids = [item for item in ids if isinstance(item, str)][:MAX_RECENT_JOBS]
        _redraw()
        return

    if op == "job":
        gen = _pending_job_reqs.pop(req_id, None)
        if gen is None:
            return
        if _inflight_poll_gen == gen:
            _inflight_poll_gen = None
        now = time.monotonic()
        if ok:
            if _observer.record_snapshot(payload, generation=gen, now=now):
                _sync_save_stage(_observer.snapshot)
                jid = payload.get("job_id")
                if isinstance(jid, str):
                    _remember_local_recent(jid)
        else:
            cat = payload.get("category")
            msg = str(payload.get("message") or UNAVAILABLE_JOB_MESSAGE)
            retryable = bool(payload.get("retryable", False))
            _observer.record_poll_failure(
                msg,
                generation=gen,
                now=now,
                unavailable=(cat == "job_unavailable"),
                stop=(not retryable and cat != "job_unavailable"),
            )
        _redraw()
        return

    if op == "save_result":
        meta = _inflight_saves.pop(req_id, None)
        if meta is None or meta["session_gen"] != _session_generation:
            return
        if ok:
            save_stage: dict[str, Any] = {
                "state": "saved",
                "folder": meta["folder"],
                "manifest_path": payload.get("manifest_path"),
            }
        else:
            save_stage = {
                "state": "failed",
                "folder": meta["folder"],
                "message": str(payload.get("message") or "Save failed"),
            }
        _completed_saves[(meta["session_gen"], meta["job_id"], meta["result_id"])] = save_stage
        if isinstance(_observer.snapshot, dict) and _observer.snapshot.get("job_id") == meta["job_id"]:
            _observer.snapshot["save"] = dict(save_stage)
        _redraw()
        return

    if op == "cancel_job":
        _pending_cancels.pop(req_id, None)
        gen = _pending_job_reqs.pop(req_id, None)
        if gen is None or gen != _observer.generation:
            _redraw()
            return
        now = time.monotonic()
        if ok:
            _last_cancel_effect = payload.get("cancel_effect")
            snap = payload.get("job_snapshot")
            if isinstance(snap, dict):
                _observer.record_snapshot(snap, generation=gen, now=now)
        else:
            cat = payload.get("category")
            msg = str(payload.get("message") or "Cancel failed")
            _observer.record_poll_failure(
                msg,
                generation=gen,
                now=now,
                unavailable=(cat == "job_unavailable"),
            )
        _redraw()


def _on_bridge_disconnect(_reason: str | None) -> None:
    _reset_state(disconnected=True)
    _redraw()


def _on_load_pre() -> None:
    global _inflight_poll_gen, _load_generation
    _load_generation += 1
    _observer.on_load_pre()
    _pending_job_reqs.clear()
    _inflight_poll_gen = None


def _open_job(context: bpy.types.Context, job_id: str) -> None:
    """Observe a job selected by the artist or confirmed by the engine."""
    global _inflight_poll_gen, _last_cancel_effect
    window_manager = getattr(context, "window_manager", None)
    if hasattr(window_manager, "dissect3d_job_id"):
        window_manager.dissect3d_job_id = job_id

    generation = _observer.start(job_id, now=time.monotonic())
    _last_cancel_effect = None
    request_id = bridge_mod.bridge.request("job", job_id=job_id, coalesce=True)
    _pending_job_reqs[request_id] = generation
    _inflight_poll_gen = generation


class DISSECT3D_OT_open_job(bpy.types.Operator):
    """Open and observe a creator job by ID"""

    bl_idname = "dissect3d.open_job"
    bl_label = "Open Job"
    bl_options = set()

    job_id: StringProperty(name="Job ID", default="", options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return _is_connected() and _can_use("jobs.show")

    def execute(self, context: bpy.types.Context) -> set[str]:
        wm_id = getattr(context.window_manager, "dissect3d_job_id", "")
        target_id = self.job_id.strip() or (wm_id.strip() if isinstance(wm_id, str) else "")
        if not target_id:
            self.report({"ERROR"}, "Enter a Job ID")
            return {"CANCELLED"}
        _open_job(context, target_id)
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_cancel_job(bpy.types.Operator):
    """Request cancellation of the currently observed active job"""

    bl_idname = "dissect3d.cancel_job"
    bl_label = "Cancel Job"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        if not _is_connected() or not _can_use("jobs.cancel"):
            return False
        if _observer.unavailable_message is not None:
            return False
        snap = _observer.snapshot
        if not isinstance(snap, dict):
            return False
        return (
            snap.get("state") in ACTIVE_STATES
            and snap.get("state") != "cancel_requested"
            and not snap.get("cancel_requested")
            and snap.get("job_id") not in _pending_cancels.values()
        )

    def execute(self, _context: bpy.types.Context) -> set[str]:
        snap = _observer.snapshot
        if not isinstance(snap, dict) or not isinstance(snap.get("job_id"), str):
            return {"CANCELLED"}
        req_id = bridge_mod.bridge.request("cancel_job", job_id=snap["job_id"])
        _pending_job_reqs[req_id] = _observer.generation
        _pending_cancels[req_id] = snap["job_id"]
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_linked_retry(bpy.types.Operator):
    """Create a linked retry job from an eligible terminal source job"""

    bl_idname = "dissect3d.linked_retry"
    bl_label = "Linked Retry"
    bl_options = set()

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        if not _is_connected() or _submission_inflight:
            return False
        if _observer.unavailable_message is not None:
            return False
        return can_retry(_observer.snapshot, has_grant=_can_use("jobs.retry"))

    def execute(self, context: bpy.types.Context) -> set[str]:
        global _submission_inflight
        snap = _observer.snapshot
        if not isinstance(snap, dict) or not isinstance(snap.get("job_id"), str):
            return {"CANCELLED"}
        req_id = bridge_mod.bridge.request(
            "linked_retry",
            source=snap["job_id"],
            snapshot=snap,
            has_grant=_can_use("jobs.retry"),
        )
        _submission_inflight = True
        _submission_load_generations[req_id] = _load_generation
        _capture_target(req_id, context)
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_resume_submission(bpy.types.Operator):
    """Resume an unresolved submission using its original verified key and bytes"""

    bl_idname = "dissect3d.resume_submission"
    bl_label = "Resume Submission"
    bl_options = set()

    record_id: StringProperty(name="Record ID", default="", options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        record_id = _active_record_id()
        if not _is_connected() or record_id is None or _submission_inflight:
            return False
        return _can_use("jobs.retry" if record_id.startswith("ret_") else "jobs.submit")

    def execute(self, _context: bpy.types.Context) -> set[str]:
        global _submission_inflight
        target_id = self.record_id.strip() or _active_record_id()
        if not target_id:
            self.report({"ERROR"}, "No unresolved submission selected")
            return {"CANCELLED"}
        req_id = bridge_mod.bridge.request("resume_submission", record_id=target_id)
        _submission_inflight = True
        _submission_load_generations[req_id] = _load_generation
        if target_id in _record_targets:
            _pending_targets[req_id] = _record_targets[target_id]
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_discard_record(bpy.types.Operator):
    """Discard a local pending submission record without canceling any engine job"""

    bl_idname = "dissect3d.discard_record"
    bl_label = "Discard Record"
    bl_options = set()

    record_id: StringProperty(name="Record ID", default="", options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        return _active_record_id() is not None and not _submission_inflight

    def invoke(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        return context.window_manager.invoke_confirm(
            self,
            event,
            title="Discard Record",
            message="This removes local recovery information. It will not cancel a job.",
        )

    def execute(self, _context: bpy.types.Context) -> set[str]:
        target_id = self.record_id.strip() or _active_record_id()
        if not target_id:
            self.report({"ERROR"}, "No unresolved submission selected")
            return {"CANCELLED"}
        bridge_mod.bridge.request("discard_record", record_id=target_id)
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_save_result(bpy.types.Operator):
    """Save or retry downloading a verified portable bundle to an artist-chosen folder"""

    bl_idname = "dissect3d.save_result"
    bl_label = "Save Result"
    bl_options = set()

    directory: StringProperty(name="Destination Folder", subtype="DIR_PATH", default="", options={"SKIP_SAVE"})
    job_id: StringProperty(name="Job ID", default="", options={"SKIP_SAVE"})
    result_id: StringProperty(name="Result ID", default="", options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, _context: bpy.types.Context) -> bool:
        if not _is_connected() or _observer.unavailable_message is not None:
            return False
        snap = _observer.snapshot
        if not _can_use("results.show") or not _can_use("artifacts.read"):
            return False
        if not isinstance(snap, dict) or snap.get("state") != "succeeded":
            return False
        rid = snap.get("result_id")
        if not isinstance(rid, str) or not rid:
            return False
        return not _is_save_inflight_for(snap.get("job_id"), rid)

    def invoke(self, context: bpy.types.Context, _event: bpy.types.Event) -> set[str]:
        if self.directory.strip():
            return self.execute(context)
        snap = _observer.snapshot
        self._save_session = _session_generation
        self.job_id = snap["job_id"]
        self.result_id = snap["result_id"]
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context: bpy.types.Context) -> set[str]:
        snap = _observer.snapshot if isinstance(_observer.snapshot, dict) else {}
        target_job_id = self.job_id.strip() or (snap.get("job_id") if isinstance(snap.get("job_id"), str) else "")
        target_result_id = self.result_id.strip() or (
            snap.get("result_id") if isinstance(snap.get("result_id"), str) else ""
        )
        dest_raw = self.directory.strip()
        if not target_result_id or not dest_raw:
            self.report({"ERROR"}, "Select a destination folder and a completed result")
            return {"CANCELLED"}
        if (
            getattr(self, "_save_session", _session_generation) != _session_generation
            or target_job_id != snap.get("job_id")
            or target_result_id != snap.get("result_id")
            or not self.poll(context)
        ):
            self.report({"ERROR"}, "Open the completed job again before saving its result")
            return {"CANCELLED"}
        dest_path = str(Path(bpy.path.abspath(dest_raw)).resolve())
        req_id = bridge_mod.bridge.request("save_result", result_id=target_result_id, destination=dest_path)
        _inflight_saves[req_id] = {
            "session_gen": _session_generation,
            "job_id": target_job_id,
            "result_id": target_result_id,
            "folder": dest_path,
        }
        if isinstance(_observer.snapshot, dict) and _observer.snapshot.get("job_id") == target_job_id:
            _observer.snapshot["save"] = {"state": "saving", "folder": dest_path}
        _redraw()
        return {"FINISHED"}


class DISSECT3D_OT_import_job_result(bpy.types.Operator):
    """Open the saved result preview after confirming the target scene"""

    bl_idname = "dissect3d.import_job_result"
    bl_label = "Import to Scene"
    bl_options = set()

    confirm_target: BoolProperty(default=False, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context: bpy.types.Context) -> bool:
        if not _is_connected() or _observer.unavailable_message is not None:
            return False
        if context.window is None or context.scene is None or context.view_layer is None:
            return False
        snap = _observer.snapshot
        if not isinstance(snap, dict):
            return False
        save = snap.get("save")
        if not isinstance(save, dict) or save.get("state") != "saved":
            return False
        manifest = save.get("manifest_path")
        return isinstance(manifest, str) and bool(manifest)

    def invoke(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        snap = _observer.snapshot if isinstance(_observer.snapshot, dict) else {}
        job_id = snap.get("job_id")
        self._import_choice = (
            _session_generation,
            _load_generation,
            job_id,
            snap.get("save", {}).get("manifest_path"),
            Target.capture(context),
        )
        if isinstance(job_id, str) and _is_captured_target_valid(context, job_id):
            self.confirm_target = True
            return self.execute(context)
        self.confirm_target = True
        return context.window_manager.invoke_confirm(
            self,
            event,
            title="Confirm Import Target",
            message=f'Import into "{context.scene.name}" ({context.view_layer.name})?',
        )

    def execute(self, context: bpy.types.Context) -> set[str]:
        snap = _observer.snapshot if isinstance(_observer.snapshot, dict) else {}
        job_id = snap.get("job_id")
        save = snap.get("save") if isinstance(snap.get("save"), dict) else {}
        manifest = save.get("manifest_path")
        if not isinstance(job_id, str) or save.get("state") != "saved" or not isinstance(manifest, str) or not manifest:
            self.report({"ERROR"}, "Save the result before importing")
            return {"CANCELLED"}
        chosen = getattr(self, "_import_choice", None)
        if chosen is not None and (
            chosen[:4] != (_session_generation, _load_generation, job_id, manifest) or not chosen[4].is_current(context)
        ):
            self.report({"ERROR"}, "The saved result or import target changed. Open Import to Scene again.")
            return {"CANCELLED"}
        if not _is_captured_target_valid(context, job_id) and not self.confirm_target:
            self.report(
                {"ERROR"},
                "Target scene changed or unknown. Confirm the current scene and view layer before importing.",
            )
            return {"CANCELLED"}
        if context.window is not None and context.scene is not None and context.view_layer is not None:
            _job_targets[(_session_generation, job_id)] = (Target.capture(context), _load_generation)
        return bpy.ops.dissect3d.open_saved_result(filepath=str(manifest))


class DISSECT3D_PT_jobs(bpy.types.Panel):
    bl_label = "Jobs"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Dissect3D"

    def draw(self, context: bpy.types.Context) -> None:
        layout = self.layout
        if not _is_connected():
            layout.label(text="Connect to local engine to view jobs.", icon="UNLINKED")
            return
        _observer.mark_drawn(now=time.monotonic())

        active_rec = _active_record_id()
        if active_rec is not None:
            pend_box = layout.box()
            pend_box.label(text="Unresolved Submission", icon="ERROR")
            _draw_text(
                pend_box,
                context,
                "Recovers the original job or starts it if it never reached the engine.",
                "INFO",
            )
            actions = pend_box.column(align=True)
            actions.enabled = not _submission_inflight
            res_op = actions.operator(
                DISSECT3D_OT_resume_submission.bl_idname,
                text="Resume Submission",
                icon="FILE_REFRESH",
            )
            res_op.record_id = active_rec
            disc_op = actions.operator(
                DISSECT3D_OT_discard_record.bl_idname,
                text="Discard Record",
                icon="TRASH",
            )
            disc_op.record_id = active_rec

        if isinstance(_last_submission_outcome, dict) and _last_submission_outcome.get("status") == "error":
            _draw_text(layout.box(), context, _last_submission_outcome["message"], "ERROR")
        if isinstance(_last_submission_outcome, dict) and _last_submission_outcome.get("status") == "rejected":
            rej_box = layout.box()
            rej_box.label(text="Rejected", icon="ERROR")
            if _last_submission_outcome.get("error_code"):
                rej_box.label(text=f"Code: {_last_submission_outcome['error_code']}")
            if _last_submission_outcome.get("correlation_id"):
                rej_box.label(text=f"Correlation: {_last_submission_outcome['correlation_id']}")
            if _last_submission_outcome.get("remedy"):
                _draw_text(rej_box, context, str(_last_submission_outcome["remedy"]), "INFO")

        row = layout.row(align=True)
        row.prop(context.window_manager, "dissect3d_job_id", text="")
        op = row.operator(DISSECT3D_OT_open_job.bl_idname, text="Open", icon="VIEWZOOM")
        op.job_id = ""

        if _recent_ids:
            recent_box = layout.box()
            recent_box.label(text="Recent Jobs", icon="TIME")
            for jid in _recent_ids[:5]:
                item_op = recent_box.operator(DISSECT3D_OT_open_job.bl_idname, text=jid)
                item_op.job_id = jid

        if _observer.unavailable_message:
            box = layout.box()
            _draw_text(box, context, _observer.unavailable_message, "ERROR")
            return

        snap = _observer.snapshot
        if not isinstance(snap, dict):
            if _observer.observing:
                layout.label(text="Loading jobโ€ฆ", icon="TIME")
            return

        if snap.get("stale"):
            stale_box = layout.box()
            _draw_text(
                stale_box, context, "Job information may be out of date because the connection was lost.", "ERROR"
            )

        sub_box = layout.box()
        sub_box.label(text=f"Submission: {snap['submission'].get('state', 'accepted')}", icon="EXPORT")

        exec_box = layout.box()
        exec_stage = snap["execution"]
        exec_box.label(text=f"Execution: {exec_stage.get('state', 'unknown')}", icon="PLAY")
        if exec_stage.get("phase"):
            exec_box.label(text=f"Phase: {exec_stage['phase']}")
        if exec_stage.get("progress") is not None:
            exec_box.label(text=f"Progress: {exec_stage['progress']}")
        if exec_stage.get("cancel_requested"):
            exec_box.label(text="Cancel requested", icon="PAUSE")
        for blocker in exec_stage.get("blockers", []):
            msg = blocker.get("message") if isinstance(blocker, dict) else str(blocker)
            if msg:
                _draw_text(exec_box, context, f"Blocker: {msg}", "INFO")
        for finding in exec_stage.get("validation_findings", []):
            msg = finding.get("message") if isinstance(finding, dict) else str(finding)
            if msg:
                _draw_text(exec_box, context, f"Finding: {msg}", "ERROR")
        if DISSECT3D_OT_cancel_job.poll(context):
            exec_box.operator(DISSECT3D_OT_cancel_job.bl_idname, icon="CANCEL")
        if DISSECT3D_OT_linked_retry.poll(context):
            exec_box.operator(DISSECT3D_OT_linked_retry.bl_idname, icon="FILE_REFRESH")

        save_box = layout.box()
        save_stage = snap["save"]
        save_box.label(text=f"Save: {save_stage.get('state', 'idle')}", icon="FILE_TICK")
        if save_stage.get("folder"):
            save_box.label(text=f"Folder: {save_stage['folder']}")
        if save_stage.get("message"):
            _draw_text(save_box, context, str(save_stage["message"]), "ERROR")
        if DISSECT3D_OT_save_result.poll(context):
            btn_text = "Retry Download" if save_stage.get("state") == "failed" else "Save Result"
            save_box.operator(DISSECT3D_OT_save_result.bl_idname, text=btn_text, icon="FILE_FOLDER")

        imp_box = layout.box()
        imp_stage = snap["import"]
        imp_box.label(text=f"Import: {imp_stage.get('state', 'idle')}", icon="IMPORT")
        if imp_stage.get("collection"):
            imp_box.label(text=f"Collection: {imp_stage['collection']}")
        if imp_stage.get("message"):
            _draw_text(imp_box, context, str(imp_stage["message"]), "ERROR")
        if DISSECT3D_OT_import_job_result.poll(context):
            jid = snap.get("job_id")
            if isinstance(jid, str) and not _is_captured_target_valid(context, jid):
                _draw_text(
                    imp_box,
                    context,
                    "Target scene changed or unknown; confirm current scene to import.",
                    "INFO",
                )
            imp_box.operator(DISSECT3D_OT_import_job_result.bl_idname, icon="IMPORT")

        if _observer.last_error:
            err_box = layout.box()
            _draw_text(err_box, context, _observer.last_error, "ERROR")


_CLASSES = (
    DISSECT3D_OT_open_job,
    DISSECT3D_OT_cancel_job,
    DISSECT3D_OT_linked_retry,
    DISSECT3D_OT_resume_submission,
    DISSECT3D_OT_discard_record,
    DISSECT3D_OT_save_result,
    DISSECT3D_OT_import_job_result,
    DISSECT3D_PT_jobs,
)


def _reset_state(*, disconnected: bool = False) -> None:
    global _inflight_poll_gen, _last_cancel_effect, _recent_ids, _session_generation
    global _pending_records, _selected_record_id, _submission_inflight, _last_submission_outcome
    if disconnected:
        _observer.on_disconnect()
    else:
        _observer.reset()
    _recent_ids = []
    _pending_records = []
    _selected_record_id = None
    _submission_inflight = False
    _last_submission_outcome = None
    _pending_job_reqs.clear()
    _pending_cancels.clear()
    _inflight_poll_gen = None
    _last_cancel_effect = None
    _session_generation += 1
    _inflight_saves.clear()
    _completed_saves.clear()
    _completed_imports.clear()
    _pending_targets.clear()
    _submission_load_generations.clear()
    _record_targets.clear()
    _job_targets.clear()


def register() -> None:
    global _listener_handle
    _reset_state()
    bpy.types.WindowManager.dissect3d_job_id = StringProperty(
        name="Job ID",
        description="Enter the ID of a job to reopen",
        default="",
        options={"SKIP_SAVE"},
    )
    _listener_handle = bridge_mod.bridge.add_listener(
        on_response=_on_bridge_response,
        on_disconnect=_on_bridge_disconnect,
        on_load_pre=_on_load_pre,
        on_tick=_observe_job,
    )
    add_outcome_listener(_on_import_outcome)
    registered = []
    try:
        for cls in _CLASSES:
            bpy.utils.register_class(cls)
            registered.append(cls)
    except BaseException:
        for cls in reversed(registered):
            bpy.utils.unregister_class(cls)
        remove_outcome_listener(_on_import_outcome)
        if _listener_handle is not None:
            bridge_mod.bridge.remove_listener(_listener_handle)
            _listener_handle = None
        if hasattr(bpy.types.WindowManager, "dissect3d_job_id"):
            del bpy.types.WindowManager.dissect3d_job_id
        raise


def unregister() -> None:
    global _listener_handle
    remove_outcome_listener(_on_import_outcome)
    if _listener_handle is not None:
        bridge_mod.bridge.remove_listener(_listener_handle)
        _listener_handle = None
    _reset_state()
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    if hasattr(bpy.types.WindowManager, "dissect3d_job_id"):
        del bpy.types.WindowManager.dissect3d_job_id
