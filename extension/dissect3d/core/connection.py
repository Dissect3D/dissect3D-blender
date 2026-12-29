# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python connection profile identity, slot persistence, and capability assessment."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import uuid

from ..client.bootstrap import (
    InvalidInstallOverrideError,
    InstallDiscoveryError,
    MissingInstallError,
    configure_profile,
    read_install_metadata,
    resolve_install,
    run_cli,
    start_engine,
)
from ..client.upstream import (
    ApiError,
    Client,
    ClientError,
    Incompatible,
    TransportError,
)

_API_VERSION = "1.0"
_SLOT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_INS_RE = re.compile(r"^ins_[0-9a-f]{32}$")
_CLI_RE = re.compile(r"^cli_[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_CAPABILITIES: dict[str, tuple[str, str, str, list[str]]] = {
    "discovery": ("version", _API_VERSION, "operations", []),
    "job_execution": ("contract_version", "we-0.1", "operations", ["job_execution.we-0.1"]),
    "preparation": ("contract_version", "prep-1.0", "supported_kinds", []),
    "result_publication": ("contract_version", "rp-0.1", "operations", ["result_publication.rp-0.1"]),
}

_OPERATION_GROUPS: dict[str, str] = {
    "models.list": "discovery",
    "models.show": "discovery",
    "runtimes.list": "discovery",
    "runtimes.show": "discovery",
    "tasks.list": "discovery",
    "tasks.show": "discovery",
    "inputs.create": "job_execution",
    "jobs.create": "job_execution",
    "jobs.submit": "job_execution",
    "jobs.show": "job_execution",
    "jobs.list": "job_execution",
    "jobs.cancel": "job_execution",
    "jobs.retry": "job_execution",
    "models.prepare": "preparation",
    "models.verify": "preparation",
    "runtimes.prepare": "preparation",
    "runtimes.verify": "preparation",
    "results.manifest": "result_publication",
    "results.show": "result_publication",
    "artifacts.read": "result_publication",
    "artifacts.show": "result_publication",
}


@dataclass(frozen=True)
class EndpointProfile:
    """Dedicated local or reserved remote connection endpoint profile."""

    root: Path
    data_root: Path
    storage: Path
    kind: str = "local_managed"
    slot_id: str | None = None


def _ensure_private_dir(path: Path) -> None:
    """Create a directory, restricting permissions on POSIX systems."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write a JSON object to disk with owner-private permissions."""
    _ensure_private_dir(path.parent)
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".tmp_", suffix=".json") as handle:
            tmp_path = Path(handle.name)
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _read_json_dict(path: Path) -> dict[str, Any]:
    """Read and validate a JSON object from disk."""
    raw = path.read_bytes()
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise Incompatible("Expected JSON object in connection metadata")
    return parsed


def _slot_dir(profile: EndpointProfile, slot_id: str) -> Path:
    """Resolve and confine a slot directory inside profile.storage."""
    if not _SLOT_RE.fullmatch(slot_id):
        raise Incompatible("Invalid connection slot identifier")
    slot = profile.storage / "slots" / slot_id
    _ensure_private_dir(slot)
    return slot


def active_slot(profile: EndpointProfile) -> Path:
    """Keep a connected session on its original slot if another Blender instance changes the default."""
    if profile.slot_id is not None:
        return _slot_dir(profile, profile.slot_id)
    _ensure_private_dir(profile.storage)
    pointer = profile.storage / "active_slot.json"
    if pointer.is_file():
        try:
            data = _read_json_dict(pointer)
            slot_id = data.get("slot")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise Incompatible("Corrupt active connection slot pointer") from exc
        if not isinstance(slot_id, str) or not _SLOT_RE.fullmatch(slot_id):
            raise Incompatible("Invalid active connection slot pointer")
        return _slot_dir(profile, slot_id)

    slot_id = f"slot_{uuid.uuid4().hex[:12]}"
    slot = _slot_dir(profile, slot_id)
    _atomic_write_json(pointer, {"slot": slot_id})
    return slot


def new_connection_slot(profile: EndpointProfile) -> Path:
    """Allocate a fresh connection slot and switch the active pointer without altering prior slots."""
    _ensure_private_dir(profile.storage)
    pointer = profile.storage / "active_slot.json"
    slot_id = f"slot_{uuid.uuid4().hex[:12]}"
    slot = _slot_dir(profile, slot_id)
    _atomic_write_json(pointer, {"slot": slot_id})
    return slot


def load_pin(slot: Path) -> tuple[str, str, str] | None:
    """Load the persisted (installation_id, trust_anchor_sha256, client_id) pin, or None if unset."""
    pin_path = slot / "pin.json"
    if not pin_path.is_file():
        return None
    try:
        data = _read_json_dict(pin_path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Incompatible("Corrupt pinned connection identity") from exc
    installation_id = data.get("installation_id")
    anchor_hex = data.get("trust_anchor_sha256")
    client_id = data.get("client_id")
    if (
        not isinstance(installation_id, str)
        or not _INS_RE.fullmatch(installation_id)
        or not isinstance(anchor_hex, str)
        or not _SHA256_RE.fullmatch(anchor_hex)
        or not isinstance(client_id, str)
        or not _CLI_RE.fullmatch(client_id)
    ):
        raise Incompatible("Invalid pinned connection identity")
    return (installation_id, anchor_hex.lower(), client_id)


def save_pin(slot: Path, pin: tuple[str, str, str]) -> None:
    """Atomically persist the verified (installation_id, trust_anchor_sha256, client_id) tuple."""
    installation_id, anchor_hex, client_id = pin
    if (
        not _INS_RE.fullmatch(installation_id)
        or not _SHA256_RE.fullmatch(anchor_hex)
        or not _CLI_RE.fullmatch(client_id)
    ):
        raise ValueError("Invalid pinned connection identity")
    _atomic_write_json(
        slot / "pin.json",
        {
            "installation_id": installation_id,
            "trust_anchor_sha256": anchor_hex.lower(),
            "client_id": client_id,
        },
    )


def connect(profile: EndpointProfile, *, online: bool, enroll: bool = False) -> Client:
    """Connect and verify a local Dissect3D session using the active slot and pinned identity."""
    if profile.kind != "local_managed":
        raise Incompatible(f"Unsupported endpoint profile kind: {profile.kind}")

    cli, engine = resolve_install(profile.root)
    slot = active_slot(profile)
    config = slot / "config.json"
    expected = load_pin(slot)

    if expected is not None:
        return Client(cli, config, expected=expected, online=online)

    if not config.exists() and not enroll:
        raise ClientError("Selected profile slot is not enrolled")

    if enroll:
        configure_profile(cli, config, data_root=profile.data_root, engine_binary=engine, online=online)
        if config.exists():
            try:
                client = Client(cli, config, expected=None, online=online)
            except ClientError as exc:
                # A trust or transport failure must not trigger a fresh enrollment.
                if isinstance(exc, (Incompatible, TransportError)):
                    raise
                run_cli(cli, config, ("auth", "setup", "--execution-access"), online=online)
                client = Client(cli, config, expected=None, online=online)
        else:
            run_cli(cli, config, ("auth", "setup", "--execution-access"), online=online)
            client = Client(cli, config, expected=None, online=online)
    else:
        client = Client(cli, config, expected=None, online=online)

    # Persist the identity only after the first connection has succeeded.
    save_pin(slot, (client.installation_id, client.trust_anchor_sha256, client.client_id))
    return client


def revalidate(client: Client, *, timeout: float | None = None) -> dict[str, Any]:
    """Revalidate an active or idle-dropped session against the same pinned identity without replaying mutations."""
    try:
        return client.info(timeout=timeout)
    except (TransportError, ApiError) as exc:
        if isinstance(exc, ApiError) and not exc.retryable:
            raise
        return client.reconnect(timeout=timeout)


def assess(info: dict[str, Any], operation: str, auth_status: dict[str, Any] | None = None) -> str:
    """Assess whether an operation is 'ready', 'needs_access', or 'unsupported' for the given info."""
    if not isinstance(info, dict) or not isinstance(operation, str) or not operation:
        return "unsupported"
    if operation in ("owner.read", "owner_recovery"):
        return "unsupported"
    if (
        info.get("api_version") != _API_VERSION
        or info.get("required_features") != []
        or not isinstance(info.get("granted_operations"), list)
    ):
        return "unsupported"

    if auth_status is not None:
        if not isinstance(auth_status, dict):
            return "unsupported"
        if (
            "installation_id" in auth_status
            and auth_status["installation_id"] != info.get("installation_id")
            or "instance_id" in auth_status
            and auth_status["instance_id"] != info.get("instance_id")
        ):
            return "unsupported"
        if auth_status.get("active") is not True:
            return "needs_access"

    granted = info["granted_operations"]
    if operation == "engine.shutdown":
        ops_cap = info.get("operations")
        if ops_cap is not None:
            if not isinstance(ops_cap, dict) or ops_cap.get("required_features", []) != []:
                return "unsupported"
        return "ready" if operation in granted else "needs_access"

    group = _OPERATION_GROUPS.get(operation)
    if group is None:
        return "unsupported"

    cap = info.get(group)
    if not isinstance(cap, dict):
        return "unsupported"

    version_field, version, ops_field, allowed_features = _CAPABILITIES[group]
    required = cap.get("required_features", [])
    if (
        cap.get(version_field) != version
        or not isinstance(cap.get(ops_field), list)
        or not isinstance(required, list)
        or any(item not in allowed_features for item in required)
        or (group == "result_publication" and required != allowed_features)
    ):
        return "unsupported"

    if group == "job_execution":
        submission = info.get("submission")
        if (
            not isinstance(submission, dict)
            or submission.get("version") != _API_VERSION
            or type(cap.get("dispatch_enabled")) is not bool
            or submission.get("dispatch_enabled") is not cap["dispatch_enabled"]
        ):
            return "unsupported"

    if operation not in cap[ops_field]:
        return "unsupported"

    grant = cap.get("authorization_grant") if group == "discovery" else operation
    if not isinstance(grant, str) or not grant:
        return "unsupported"

    return "ready" if grant in granted else "needs_access"


def should_auto_start(engine_status: str, *, auto_start_enabled: bool) -> bool:
    """Return True only when auto-start is enabled and the engine is unambiguously confirmed stopped."""
    return bool(auto_start_enabled) and engine_status == "confirmed_stopped"


def start(profile: EndpointProfile, *, online: bool = False) -> dict[str, Any]:
    """Start the local engine via native CLI `engine start` without enrollment or authorization."""
    if profile.kind != "local_managed":
        raise Incompatible(f"Unsupported endpoint profile kind: {profile.kind}")
    cli, engine = resolve_install(profile.root)
    slot = active_slot(profile)
    config = slot / "config.json"
    payload = start_engine(
        cli,
        config,
        online=online,
        data_root=profile.data_root,
        engine_binary=engine,
    )
    data = payload.get("data")
    return {"started": True, "data": data if isinstance(data, dict) else {}}


def _fail_closed(reason: str, message: str, *, offer_reconnect: bool = True) -> dict[str, Any]:
    return {
        "status": "failed",
        "reason": reason,
        "offer_reconnect": offer_reconnect,
        "shutdown_committed": False,
        "process_exited": False,
        "message": message,
    }


def stop(client: Client, instance_id: str, *, confirmed: bool = False) -> dict[str, Any]:
    """Request explicit engine shutdown after refreshing activity and verifying identity/grants."""
    if not isinstance(instance_id, str) or not instance_id:
        raise ValueError("Missing engine instance_id")

    verified_grants: list[str] | None = None
    needs_confirm_reason: str | None = None

    try:
        info = client.info()
    except Incompatible as exc:
        return _fail_closed("instance_changed", str(exc))
    except (ApiError, TransportError, ClientError):
        # Refresh failed (e.g. 503 store_unavailable): require fresh same-pin GET /v1/auth/status
        try:
            auth_status = client.auth_status()
        except ClientError as exc:
            return _fail_closed("auth_status_failed", str(exc))
        if (
            not isinstance(auth_status, dict)
            or auth_status.get("active") is not True
            or auth_status.get("client_id") != client.client_id
            or auth_status.get("installation_id") != client.installation_id
            or auth_status.get("instance_id") != instance_id
        ):
            return _fail_closed("identity_changed", "Engine identity or active session could not be verified.")
        grants = auth_status.get("granted_operations")
        if not isinstance(grants, list) or "engine.shutdown" not in grants:
            return _fail_closed("missing_grant", "Missing engine.shutdown grant.")
        verified_grants = grants
        needs_confirm_reason = "activity_unknown"
    else:
        if info.get("instance_id") != instance_id or info.get("installation_id") != client.installation_id:
            return _fail_closed("instance_changed", "Engine instance changed. Reconnect before stopping.")
        shutdown_access = assess(info, "engine.shutdown")
        if shutdown_access == "unsupported":
            return _fail_closed("unsupported", "Engine shutdown operation is not supported by this endpoint.")
        if shutdown_access != "ready":
            return _fail_closed("missing_grant", "Missing engine.shutdown grant.")
        verified_grants = info.get("granted_operations")
        has_active = info.get("has_active_jobs")
        if has_active is False:
            needs_confirm_reason = None
        elif has_active is True:
            needs_confirm_reason = "active_jobs"
        else:
            needs_confirm_reason = "activity_unknown"

    if needs_confirm_reason is not None and not confirmed:
        return {
            "status": "needs_confirmation",
            "instance_id": instance_id,
            "reason": needs_confirm_reason,
        }

    try:
        receipt = client.shutdown(instance_id, check_info=False, granted_operations=verified_grants)
    except ApiError as exc:
        return {
            "status": "failed",
            "reason": "rejected",
            "code": exc.code,
            "correlation_id": exc.correlation_id,
            "offer_reconnect": False,
            "shutdown_committed": False,
            "process_exited": False,
            "message": str(exc),
        }
    except ClientError:
        return {
            "status": "stop_unconfirmed",
            "instance_id": instance_id,
            "shutdown_committed": False,
            "process_exited": False,
            "recheck_recommended": True,
            "message": "Stop request could not be confirmed. Use Recheck to verify engine status.",
        }

    op_id = receipt.get("operation_id")
    op_status: str | None = None
    shutdown_committed = False
    if isinstance(op_id, str) and op_id:
        try:
            op_data = client.operation(op_id)
        except ClientError:
            return {
                "status": "stop_unconfirmed",
                "instance_id": instance_id,
                "operation_id": op_id,
                "shutdown_committed": False,
                "process_exited": False,
                "recheck_recommended": True,
                "message": "Connection dropped while confirming shutdown. Use Recheck to verify engine status.",
            }
        op_status = op_data.get("status") if isinstance(op_data.get("status"), str) else None
        if op_status == "succeeded":
            shutdown_committed = True
        elif op_status == "failed":
            return {
                "status": "failed",
                "reason": "rejected",
                "operation_id": op_id,
                "operation_status": op_status,
                "offer_reconnect": False,
                "shutdown_committed": False,
                "process_exited": False,
                "message": "Engine shutdown operation failed.",
            }

    return {
        "status": "stop_requested",
        "instance_id": instance_id,
        "operation_id": op_id,
        "operation_status": op_status,
        "shutdown_committed": shutdown_committed,
        "process_exited": False,
        "recheck_recommended": True,
    }


__all__ = [
    "EndpointProfile",
    "InvalidInstallOverrideError",
    "InstallDiscoveryError",
    "MissingInstallError",
    "active_slot",
    "assess",
    "connect",
    "load_pin",
    "new_connection_slot",
    "read_install_metadata",
    "resolve_install",
    "revalidate",
    "save_pin",
    "should_auto_start",
    "start",
    "stop",
]
