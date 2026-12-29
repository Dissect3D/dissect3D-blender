# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run engine requests in a separate process so Blender stays responsive."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import queue
import secrets
import shutil
import sys
import tempfile
import threading
from typing import Any

if __package__ in (None, ""):
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    __package__ = "dissect3d.core"

from ..client.bootstrap import (  # noqa: E402
    CliExecutionError,
    InstallDiscoveryError,
    InvalidInstallOverrideError,
    MissingInstallError,
    default_engine_data_root,
    resolve_install,
    run_cli,
)
from ..client.upstream import ApiError, Client, ClientError, Incompatible, TransportError  # noqa: E402
from .connection import (  # noqa: E402
    EndpointProfile,
    active_slot,
    assess,
    connect,
    new_connection_slot,
    revalidate,
    start as start_engine_lifecycle,
    stop as stop_engine_lifecycle,
)
from . import submissions  # noqa: E402
from .jobs import JobUnavailableError, map_job_error, recent, remember  # noqa: E402
from .save import SavePublishError, save as save_bundle  # noqa: E402

MAX_FRAME_BYTES = 262_144
_JOB_OPERATIONS = ("jobs.submit", "jobs.show", "jobs.cancel", "jobs.retry", "results.show", "artifacts.read")
_CAPABILITY_GROUPS = ("discovery", "job_execution", "preparation", "result_publication", "operations")


@dataclass
class HelperSession:
    """In-memory session state held strictly inside the isolated helper process."""

    profile: EndpointProfile | None = None
    client: Client | None = None
    scratch_dir: Path | None = None
    session_key: str = field(default_factory=lambda: secrets.token_hex(16))
    intentional_stop: bool = False

    def ensure_scratch(self) -> Path:
        if self.scratch_dir is None or not self.scratch_dir.is_dir():
            self.scratch_dir = Path(tempfile.mkdtemp(prefix="dissect3d_helper_"))
            if os.name == "posix":
                os.chmod(self.scratch_dir, 0o700)
        return self.scratch_dir

    def cleanup_scratch(self) -> None:
        scratch = self.scratch_dir
        self.scratch_dir = None
        if scratch is not None and scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)


def _sanitize_status(client: Client, info: dict[str, Any], profile: EndpointProfile) -> dict[str, Any]:
    """Extract only safe, non-secret status fields for Blender."""
    capabilities: dict[str, Any] = {}
    for group in _CAPABILITY_GROUPS:
        val = info.get(group)
        if isinstance(val, dict):
            capabilities[group] = val
    update_status = info.get("update_status")
    granted = info.get("granted_operations")
    return {
        "connected": True,
        "endpoint_kind": profile.kind,
        "api_version": info.get("api_version"),
        "engine_version": info.get("engine_version"),
        "cli_version": info.get("cli_version"),
        "installation_id": client.installation_id,
        "instance_id": info.get("instance_id") or client.instance_id,
        "client_id": client.client_id,
        "trust_anchor_sha256": client.trust_anchor_sha256,
        "granted_operations": [g for g in granted if isinstance(g, str)] if isinstance(granted, list) else [],
        "capabilities": capabilities,
        "access": {op: assess(info, op) for op in _JOB_OPERATIONS},
        "has_active_jobs": info.get("has_active_jobs"),
        "update_status": update_status if isinstance(update_status, dict) else None,
        "pending_records": submissions.list_pending(active_slot(profile)),
    }


def _build_profile(params: dict[str, Any]) -> EndpointProfile:
    """Resolve and validate EndpointProfile from request parameters."""
    storage_raw = params.get("storage")
    if not isinstance(storage_raw, str) or not storage_raw:
        raise ValueError("Missing extension storage path")
    storage = Path(storage_raw)
    if not storage.is_absolute():
        raise ValueError("Extension storage path must be absolute")

    root_raw = params.get("root")
    override: Path | None = None
    if root_raw is not None:
        if not isinstance(root_raw, str) or not root_raw:
            raise InvalidInstallOverrideError("Installation override must be a non-empty path")
        override = Path(root_raw)

    cli, _ = resolve_install(override)
    install_root = cli.parent.parent

    data_raw = params.get("data_root")
    if isinstance(data_raw, str) and data_raw:
        data_root = Path(data_raw)
        if not data_root.is_absolute():
            raise ValueError("Engine data_root must be absolute")
    else:
        data_root = default_engine_data_root()

    kind = params.get("kind", "local_managed")
    if not isinstance(kind, str) or not kind:
        raise ValueError("Invalid endpoint profile kind")

    return EndpointProfile(root=install_root, data_root=data_root, storage=storage, kind=kind)


def _handle_connect(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    profile = _build_profile(params)
    return _connect_session(session, params, profile, active_slot(profile))


def _connect_session(
    session: HelperSession, params: dict[str, Any], profile: EndpointProfile, slot: Path
) -> dict[str, Any]:
    profile = replace(profile, slot_id=slot.name)
    client = connect(profile, online=bool(params.get("online")), enroll=bool(params.get("enroll", True)))
    info = revalidate(client)
    session.profile = profile
    session.client = client
    session.intentional_stop = False
    return _sanitize_status(client, info, profile)


def _handle_authorize(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    client, profile = _require_connected(session)
    cli, _ = resolve_install(profile.root)
    config = active_slot(profile) / "config.json"
    run_cli(cli, config, ("auth", "authorize", "--execution-access"), online=bool(params.get("online")))
    return _sanitize_status(client, revalidate(client), profile)


def _handle_new_connection(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    profile = _build_profile(params)
    session.cleanup_scratch()
    session.session_key = secrets.token_hex(16)
    return _connect_session(session, params, profile, new_connection_slot(profile))


def _require_connected(session: HelperSession) -> tuple[Client, EndpointProfile]:
    if session.client is None or session.profile is None:
        raise ClientError("Not connected to local Dissect3D engine")
    return session.client, session.profile


def _handle_job(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    client, profile = _require_connected(session)
    job_id = params.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("Missing job_id")
    try:
        try:
            snapshot = client.job(job_id)
        except TransportError:
            if session.intentional_stop:
                raise
            revalidate(client)
            snapshot = client.job(job_id)
    except ApiError as exc:
        raise map_job_error(exc) from None
    remember(active_slot(profile), snapshot["job_id"])
    return snapshot


def _handle_cancel_job(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    client, _profile = _require_connected(session)
    job_id = params.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("Missing job_id")
    try:
        return client.cancel(job_id)
    except ApiError as exc:
        raise map_job_error(exc) from None


def _handle_recent_jobs(session: HelperSession, _params: dict[str, Any]) -> dict[str, Any]:
    _client, profile = _require_connected(session)
    return {"job_ids": recent(active_slot(profile))}


def _handle_submit(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    client, profile = _require_connected(session)
    source = params.get("source")
    binding = params.get("binding")
    if not isinstance(source, str) or not source:
        raise ValueError("Missing source file path")
    source_path = Path(source)
    if not source_path.is_absolute():
        raise ValueError("Source file path must be absolute")
    if not isinstance(binding, dict):
        raise ValueError("Missing submission binding")
    return submissions.submit(
        client,
        active_slot(profile),
        source_path,
        binding,
        scratch_dir=session.ensure_scratch(),
    )


def _handle_resume_submission(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    client, profile = _require_connected(session)
    record_id = params.get("record_id")
    if not isinstance(record_id, str) or not record_id:
        raise ValueError("Missing record_id")
    return submissions.resume(client, active_slot(profile), record_id)


def _handle_linked_retry(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    client, profile = _require_connected(session)
    source = params.get("source")
    if not isinstance(source, str) or not source:
        raise ValueError("Missing source job_id")
    snapshot = params.get("snapshot")
    if snapshot is not None and not isinstance(snapshot, dict):
        raise ValueError("Snapshot must be a JSON object")
    has_grant = params.get("has_grant")
    if has_grant is None:
        info = client.info()
        granted = info.get("granted_operations")
        has_grant = isinstance(granted, list) and "jobs.retry" in granted
    else:
        has_grant = bool(has_grant)
    return submissions.retry(
        client,
        active_slot(profile),
        source,
        snapshot=snapshot,
        has_grant=has_grant,
    )


def _handle_discard_record(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    profile = session.profile if session.profile is not None else _build_profile(params)
    record_id = params.get("record_id")
    if not isinstance(record_id, str) or not record_id:
        raise ValueError("Missing record_id")
    submissions.discard(active_slot(profile), record_id)
    return {"discarded": True, "record_id": record_id}


def _handle_pending_records(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    profile = session.profile if session.profile is not None else _build_profile(params)
    return {"records": submissions.list_pending(active_slot(profile))}


def _handle_save_result(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    client, profile = _require_connected(session)
    result_id = params.get("result_id")
    dest_raw = params.get("destination")
    if not isinstance(result_id, str) or not result_id:
        raise ValueError("Missing result_id")
    if not isinstance(dest_raw, str) or not dest_raw:
        raise ValueError("Missing destination folder")
    destination = Path(dest_raw)
    if not destination.is_absolute():
        raise ValueError("Destination folder must be absolute")
    manifest_path = save_bundle(
        client,
        result_id,
        destination,
        session.ensure_scratch(),
        session_key=session.session_key,
        extension_storage=profile.storage,
    )
    return {
        "saved": True,
        "result_id": result_id,
        "destination": str(destination),
        "manifest_path": str(manifest_path),
    }


def _handle_stop_engine(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    client, _profile = _require_connected(session)
    instance_id = params.get("instance_id")
    if instance_id is None:
        instance_id = client.instance_id
    elif not isinstance(instance_id, str) or not instance_id:
        raise ValueError("Invalid instance_id")
    confirmed = bool(params.get("confirmed", False))
    result = stop_engine_lifecycle(client, instance_id, confirmed=confirmed)
    if result.get("status") in ("stop_requested", "stop_unconfirmed"):
        session.intentional_stop = True
    return result


def _handle_recheck_engine(session: HelperSession, _params: dict[str, Any]) -> dict[str, Any]:
    # A failed read of the pinned instance never proves process exit.
    client, _profile = _require_connected(session)
    return {"instance_id": client.info()["instance_id"]}


def _handle_start_engine(session: HelperSession, params: dict[str, Any]) -> dict[str, Any]:
    profile = session.profile if session.profile is not None else _build_profile(params)
    online = bool(params.get("online", False))
    return start_engine_lifecycle(profile, online=online)


_HANDLERS: dict[str, Callable[[HelperSession, dict[str, Any]], dict[str, Any]]] = {
    "connect": _handle_connect,
    "authorize": _handle_authorize,
    "new_connection": _handle_new_connection,
    "stop_engine": _handle_stop_engine,
    "start_engine": _handle_start_engine,
    "recheck_engine": _handle_recheck_engine,
    "job": _handle_job,
    "cancel_job": _handle_cancel_job,
    "recent_jobs": _handle_recent_jobs,
    "submit": _handle_submit,
    "linked_retry": _handle_linked_retry,
    "resume_submission": _handle_resume_submission,
    "discard_record": _handle_discard_record,
    "pending_records": _handle_pending_records,
    "save_result": _handle_save_result,
}

_DEFAULT_SESSION = HelperSession()


def dispatch(op: str, params: dict[str, Any], *, session: HelperSession | None = None) -> dict[str, Any]:
    """Execute an allowlisted helper operation and return a sanitized response dict."""
    if not isinstance(op, str) or op not in _HANDLERS:
        raise ValueError(f"Operation '{op}' is not allowlisted")
    if not isinstance(params, dict):
        raise ValueError("Operation parameters must be a JSON object")
    active = _DEFAULT_SESSION if session is None else session
    return _HANDLERS[op](active, params)


def _error(category: str, message: str, *, retryable: bool = False) -> dict[str, Any]:
    return {
        "category": category,
        "message": message,
        "code": None,
        "correlation_id": None,
        "retryable": retryable,
    }


def _classify_error(exc: BaseException) -> dict[str, Any]:
    """Send only known error messages and supported details back to Blender."""
    if isinstance(exc, JobUnavailableError):
        return _error("job_unavailable", str(exc))
    if isinstance(exc, ApiError):
        error = _error("api_error", str(exc), retryable=exc.retryable)
        error.update(code=exc.code, correlation_id=exc.correlation_id)
        return error
    if isinstance(exc, Incompatible):
        return _error("incompatible", str(exc))
    if isinstance(exc, TransportError):
        return _error("transport", str(exc), retryable=True)
    if isinstance(exc, InvalidInstallOverrideError):
        return _error("invalid_override", str(exc))
    if isinstance(exc, MissingInstallError):
        return _error("missing_install", str(exc))
    if isinstance(exc, InstallDiscoveryError):
        return _error("discovery", str(exc))
    if isinstance(exc, CliExecutionError):
        return _error("cli_error", str(exc))
    if isinstance(exc, ClientError):
        error = _error("client_error", str(exc))
        if isinstance(exc, SavePublishError):
            error["partial"] = exc.partial
        return error
    if isinstance(exc, ValueError):
        return _error("invalid_request", str(exc))
    return _error("internal_error", "Helper operation failed")


def handle_frame(session: HelperSession, frame: Any) -> dict[str, Any]:
    """Validate and dispatch one decoded request frame into a response frame."""
    req_id = frame.get("id") if isinstance(frame, dict) else None
    if not isinstance(frame, dict) or not isinstance(req_id, int) or isinstance(req_id, bool):
        return {
            "id": None,
            "ok": False,
            "error": _error("invalid_request", "Frame must be an object with integer id"),
        }
    op = frame.get("op")
    params = frame.get("params", {})
    try:
        data = dispatch(op, params, session=session)
        return {"id": req_id, "ok": True, "data": data}
    except Exception as exc:  # noqa: BLE001
        return {"id": req_id, "ok": False, "error": _classify_error(exc)}


def _stdin_reader(
    incoming: "queue.Queue[bytes | None]",
    session: HelperSession,
    done_event: threading.Event,
) -> None:
    """Read bounded stdin lines and force prompt exit on EOF even during stalled I/O."""
    stdin_buf = sys.stdin.buffer
    try:
        while True:
            line = stdin_buf.readline(MAX_FRAME_BYTES + 1)
            if not line:
                break
            incoming.put(line)
    except (OSError, ValueError):
        pass
    finally:
        incoming.put(None)
        if not done_event.wait(timeout=0.05):
            session.cleanup_scratch()
            os._exit(0)


def _write_frame(frame: dict[str, Any]) -> None:
    encoded = (json.dumps(frame, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def main() -> int:
    session = HelperSession()
    incoming: queue.Queue[bytes | None] = queue.Queue()
    done_event = threading.Event()
    reader = threading.Thread(target=_stdin_reader, args=(incoming, session, done_event), daemon=True)
    reader.start()

    try:
        while True:
            raw = incoming.get()
            if raw is None:
                break
            if len(raw) > MAX_FRAME_BYTES:
                _write_frame(
                    {
                        "id": None,
                        "ok": False,
                        "error": _error("invalid_request", "Request frame exceeds maximum byte limit"),
                    }
                )
                continue
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                frame = json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                _write_frame(
                    {
                        "id": None,
                        "ok": False,
                        "error": _error("invalid_request", "Invalid JSON request frame"),
                    }
                )
                continue
            _write_frame(handle_frame(session, frame))
    finally:
        done_event.set()
        session.cleanup_scratch()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
