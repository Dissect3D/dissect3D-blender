# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Save each request before sending it so recovery can reuse the original key and bytes."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any
import uuid

from ..client.upstream import (
    ApiError,
    Client,
    ClientError,
    Incompatible,
    TransportError,
    encode_request,
)
from . import jobs

_PENDING_DIRNAME = "pending"
_RETRY_SUBDIR = "retry"
_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_JOB_ID_RE = re.compile(r"^job_[0-9a-f]{32}$")
_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".glb": "model/gltf-binary",
}
_DEFINITE_REJECT_STATUSES = frozenset({400, 409, 422})
_NON_RETRYABLE_OFFLINE_CODES = frozenset({"network_denied", "offline_dependency_missing"})
_CHUNK_SIZE = 65_536


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)


def _pending_dir(slot: Path) -> Path:
    return slot / _PENDING_DIRNAME


def _resolve_record_path(slot: Path, record_id: str) -> Path:
    if not isinstance(record_id, str) or not _RECORD_ID_RE.fullmatch(record_id):
        raise ValueError("Invalid pending record identifier")
    pending = _pending_dir(slot).resolve()
    candidate = (pending / f"{record_id}.bin").resolve()
    if candidate.parent != pending:
        raise ValueError("Pending record path escaped active slot")
    return candidate


def _resolve_retry_record_path(slot: Path, source: str, record_id: str) -> Path:
    if not isinstance(source, str) or not _JOB_ID_RE.fullmatch(source):
        raise ValueError("Invalid source job identifier")
    if not isinstance(record_id, str) or not _RECORD_ID_RE.fullmatch(record_id):
        raise ValueError("Invalid pending record identifier")
    retry_root = (_pending_dir(slot) / _RETRY_SUBDIR).resolve()
    source_dir = (retry_root / source).resolve()
    if source_dir.parent != retry_root:
        raise ValueError("Retry source directory escaped active slot")
    candidate = (source_dir / f"{record_id}.json").resolve()
    if candidate.parent != source_dir:
        raise ValueError("Retry record path escaped source directory")
    return candidate


def _find_record_path(slot: Path, record_id: str) -> tuple[Path, str | None]:
    record_path = _resolve_record_path(slot, record_id)
    if record_path.is_file():
        return record_path, None
    retry_root = _pending_dir(slot) / _RETRY_SUBDIR
    if retry_root.is_dir() and not retry_root.is_symlink():
        for source_dir in retry_root.iterdir():
            if source_dir.is_symlink() or not source_dir.is_dir() or not _JOB_ID_RE.fullmatch(source_dir.name):
                continue
            candidate = _resolve_retry_record_path(slot, source_dir.name, record_id)
            if candidate.is_file():
                return candidate, source_dir.name
    raise FileNotFoundError(f"Pending submission record '{record_id}' not found")


def _extract_outcome_code(snapshot: dict[str, Any]) -> str | None:
    outcome = snapshot.get("outcome")
    if not isinstance(outcome, dict) and isinstance(snapshot.get("execution"), dict):
        outcome = snapshot["execution"].get("outcome")
    if isinstance(outcome, dict):
        for key in ("code", "error_code"):
            val = outcome.get(key)
            if isinstance(val, str) and val:
                return val
    for key in ("error_code", "code"):
        val = snapshot.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def can_retry(snapshot: dict[str, Any] | None, *, has_grant: bool) -> bool:
    """Return True only when an observed terminal job is eligible for a fresh linked retry."""
    if not has_grant or not isinstance(snapshot, dict):
        return False
    state = snapshot.get("state")
    if state is None and isinstance(snapshot.get("execution"), dict):
        state = snapshot["execution"].get("state")
    if state not in jobs.TERMINAL_STATES:
        return False
    if _extract_outcome_code(snapshot) in _NON_RETRYABLE_OFFLINE_CODES:
        return False
    return True


def _validate_catalog(
    client: Client,
    *,
    task: dict[str, str],
    model_id: str,
    runtime_id: str,
    variant: str,
    role: str,
    media_type: str,
) -> None:
    task_id = f"{task['id']}@{task['version']}"
    model_items = client.discover("models").get("items")
    if not isinstance(model_items, list) or not any(
        isinstance(item, dict) and item.get("support_ref") == model_id for item in model_items
    ):
        raise Incompatible(f"Model '{model_id}' is not advertised by the connected engine")

    runtime_items = client.discover("runtimes").get("items")
    if not isinstance(runtime_items, list) or not any(
        isinstance(item, dict) and item.get("runtime_ref") == runtime_id for item in runtime_items
    ):
        raise Incompatible(f"Runtime '{runtime_id}' is not advertised by the connected engine")

    raw_model = client.discover("models", model_id)
    model_item = raw_model.get("item") if isinstance(raw_model, dict) else None
    model_decl = model_item.get("declaration") if isinstance(model_item, dict) else None

    variants_list = model_decl.get("variants") if isinstance(model_decl, dict) else None
    if not isinstance(variants_list, list) or not any(
        isinstance(entry, dict)
        and entry.get("id") == variant
        and isinstance(entry.get("runtime_refs"), list)
        and runtime_id in entry["runtime_refs"]
        and isinstance(entry.get("task_keys"), list)
        and task in entry["task_keys"]
        for entry in variants_list
    ):
        raise Incompatible(f"Binding ({model_id}, {runtime_id}, {variant}) is not supported for task '{task_id}'")

    raw_detail = client.discover("tasks", task["id"], version=task["version"], support_ref=model_id)
    task_detail = raw_detail.get("item") if isinstance(raw_detail, dict) else None
    if (
        not isinstance(task_detail, dict)
        or task_detail.get("task") != task
        or not isinstance(task_detail.get("bindings"), list)
    ):
        raise Incompatible(f"Task '{task_id}' did not match discovered task detail")
    matched = next(
        (e for e in task_detail["bindings"] if isinstance(e, dict) and e.get("support_ref") == model_id),
        None,
    )
    if matched is None:
        raise Incompatible(f"Binding ({model_id}, {runtime_id}, {variant}) is not supported for task '{task_id}'")
    binding = matched.get("binding")
    schema_ref = binding.get("input_schema") if isinstance(binding, dict) else None
    schemas = matched.get("schemas")
    in_schema = None
    if isinstance(schema_ref, dict) and isinstance(schemas, list):
        for attachment in schemas:
            if not isinstance(attachment, dict) or attachment.get("sha256") != schema_ref.get("sha256"):
                continue
            doc = attachment.get("document")
            if isinstance(doc, dict) and (doc.get("id"), doc.get("version")) == (
                schema_ref.get("id"),
                schema_ref.get("version"),
            ):
                in_schema = doc.get("schema")
                break
    props = in_schema.get("properties") if isinstance(in_schema, dict) else None
    role_prop = props.get(role) if isinstance(props, dict) else None
    allowed = role_prop.get("x-media-types") if isinstance(role_prop, dict) else None
    if not isinstance(allowed, list) or media_type not in allowed:
        raise Incompatible(f"Input role '{role}' ({media_type}) is not supported for task '{task_id}'")


@contextmanager
def _freeze_regular_file(source: Path, media_type: str, *, scratch_dir: Path | None) -> Any:
    if not isinstance(source, Path):
        source = Path(source)
    if source.is_symlink() or not source.is_file():
        raise ValueError("Input source must be an existing regular file, not a symlink")
    suffix = source.suffix.lower()
    if suffix not in _MEDIA_TYPES or _MEDIA_TYPES[suffix] != media_type:
        raise ValueError(f"Unsupported input file suffix '{suffix}' for media type '{media_type}'")

    if scratch_dir is not None:
        _ensure_private_dir(scratch_dir)
    frozen_path: Path | None = None
    digest = sha256()
    total_bytes = 0

    try:
        with source.open("rb") as src_stream:
            st = os.fstat(src_stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                raise ValueError("Input source must be a nonempty regular file")
            with tempfile.NamedTemporaryFile(
                dir=scratch_dir, delete=False, prefix=".frozen_", suffix=suffix
            ) as dst_stream:
                frozen_path = Path(dst_stream.name)
                if os.name == "posix":
                    os.chmod(frozen_path, 0o600)
                while True:
                    chunk = src_stream.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    digest.update(chunk)
                    total_bytes += len(chunk)
                    dst_stream.write(chunk)
                dst_stream.flush()
                os.fsync(dst_stream.fileno())
        yield frozen_path, total_bytes, digest.hexdigest()
    finally:
        if frozen_path is not None:
            frozen_path.unlink(missing_ok=True)


def _rejection_remedy(code: str) -> str:
    if "count" in code or "part" in code:
        return "Adjust the requested part count to a valid value and submit again."
    if "prerequisite" in code or "retry" in code or "terminal" in code:
        return "Verify the source job prerequisites and status before retrying."
    return "Check the input file and submission parameters, then submit again."


def _unlink_record(record_path: Path) -> None:
    record_path.unlink(missing_ok=True)
    parent = record_path.parent
    if parent.name != _PENDING_DIRNAME and _JOB_ID_RE.fullmatch(parent.name):
        try:
            parent.rmdir()
        except OSError:
            pass


def _execute_and_classify(
    client: Client,
    slot: Path,
    record_path: Path,
    record_id: str,
    send_fn: Any,
) -> dict[str, Any]:
    try:
        receipt = send_fn()
    except ApiError as exc:
        # Only a definite rejection can safely remove the recovery record.
        if exc.status in _DEFINITE_REJECT_STATUSES and not exc.retryable and exc.code != "idempotency_conflict":
            _unlink_record(record_path)
            return {
                "status": "rejected",
                "record_id": record_id,
                "error_code": exc.code,
                "correlation_id": exc.correlation_id,
                "message": str(exc),
                "remedy": _rejection_remedy(exc.code),
            }
        return {
            "status": "unresolved",
            "record_id": record_id,
            "error_code": exc.code,
            "correlation_id": exc.correlation_id,
            "message": str(exc),
        }
    except TransportError as exc:
        return {
            "status": "unresolved",
            "record_id": record_id,
            "error_code": None,
            "correlation_id": None,
            "message": str(exc),
        }

    job_id = receipt["job_id"]
    try:
        jobs.remember(slot, job_id)
        _unlink_record(record_path)
    except OSError:
        return {
            "status": "unresolved",
            "record_id": record_id,
            "message": "The engine accepted the job. Resume after local job storage is available.",
        }
    return {
        "status": "confirmed",
        "record_id": record_id,
        "job_id": job_id,
        "retry_of": receipt.get("retry_of"),
        "replayed": bool(receipt.get("replayed", False)),
        "receipt": receipt,
    }


def submit(
    client: Client,
    slot: Path,
    source: Path,
    binding: dict[str, Any],
    *,
    scratch_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate binding, freeze and upload typed bytes, persist intent, and submit once."""
    if not isinstance(binding, dict):
        raise ValueError("Submission binding must be a JSON object")

    task_id = binding.get("task_id")
    model_id = binding.get("model_id")
    runtime_id = binding.get("runtime_id")
    variant = binding.get("variant")
    role = binding.get("role")
    parameters = binding.get("parameters", {})
    if (
        not isinstance(task_id, str)
        or not task_id
        or not isinstance(model_id, str)
        or not model_id
        or not isinstance(runtime_id, str)
        or not runtime_id
        or not isinstance(variant, str)
        or not variant
        or not isinstance(role, str)
        or not role
        or not isinstance(parameters, dict)
    ):
        raise ValueError("Incomplete submission binding")
    task_base, _, task_version = task_id.partition("@")
    if not task_base or not task_version:
        raise ValueError("Use a versioned task identifier")
    task = {"id": task_base, "version": task_version}

    source_path = Path(source)
    suffix = source_path.suffix.lower()
    inferred_media = _MEDIA_TYPES.get(suffix)
    if inferred_media is None:
        raise ValueError(f"Unsupported input file suffix '{suffix}'")
    media_type = binding.get("media_type", inferred_media)
    if media_type != inferred_media:
        raise ValueError(f"Binding media_type '{media_type}' does not match '{suffix}'")

    with _freeze_regular_file(source_path, media_type, scratch_dir=scratch_dir) as (
        frozen_path,
        frozen_size,
        frozen_sha256,
    ):
        _validate_catalog(
            client,
            task=task,
            model_id=model_id,
            runtime_id=runtime_id,
            variant=variant,
            role=role,
            media_type=media_type,
        )
        upload_receipt = client.upload(frozen_path, media_type)
        if (
            upload_receipt.get("byte_length") != frozen_size
            or upload_receipt.get("sha256") != frozen_sha256
            or upload_receipt.get("media_type") != media_type
        ):
            raise ClientError("Upload receipt does not match frozen input bytes")

    req_payload = {
        "api_version": "1.0",
        "support_ref": model_id,
        "task": task,
        "runtime_ref": runtime_id,
        "variant": variant,
        "inputs": {role: [{"input_id": upload_receipt["input_id"]}]},
        "parameters": parameters,
        "required_features": ["job_execution.we-0.1"],
        "evaluation_consent": binding.get("evaluation_consent") is True,
    }
    request_bytes = encode_request(req_payload)

    key = f"sub_{uuid.uuid4().hex}"
    record_id = f"rec_{uuid.uuid4().hex[:16]}"
    pending_dir = _pending_dir(slot)
    _ensure_private_dir(pending_dir)
    record_path = _resolve_record_path(slot, record_id)

    # Save the exact request and key before sending so an uncertain outcome can be resumed.
    client.save_submission(record_path, key, request_bytes)

    return _execute_and_classify(
        client,
        slot,
        record_path,
        record_id,
        lambda: client.submit(key, request_bytes),
    )


def retry(
    client: Client,
    slot: Path,
    source: str,
    *,
    snapshot: dict[str, Any] | None = None,
    has_grant: bool = True,
) -> dict[str, Any]:
    """Persist linked retry intent in a source-specific private directory and dispatch once."""
    if not isinstance(source, str) or not _JOB_ID_RE.fullmatch(source):
        raise ValueError("Invalid source job identifier")
    if snapshot is not None and not can_retry(snapshot, has_grant=has_grant):
        raise ClientError("Source job is not eligible for linked retry")

    request_bytes = encode_request({"api_version": "1.0", "required_features": []})
    key = f"ret_{uuid.uuid4().hex}"
    record_id = f"ret_{uuid.uuid4().hex[:16]}"
    record_path = _resolve_retry_record_path(slot, source, record_id)
    _ensure_private_dir(record_path.parent)
    client.save_submission(record_path, key, request_bytes)

    return _execute_and_classify(
        client,
        slot,
        record_path,
        record_id,
        lambda: client.retry(source, key, request_bytes),
    )


def resume(client: Client, slot: Path, record_id: str) -> dict[str, Any]:
    """Resume one pending submission or linked retry record in the active slot."""
    record_path, source_job_id = _find_record_path(slot, record_id)
    if source_job_id is not None:

        def _send_retry() -> dict[str, Any]:
            key, request_bytes = client.read_pending(record_path)
            return client.retry(source_job_id, key, request_bytes)

        return _execute_and_classify(client, slot, record_path, record_id, _send_retry)

    return _execute_and_classify(
        client,
        slot,
        record_path,
        record_id,
        lambda: client.resume_submission(record_path),
    )


def discard(slot: Path, record_id: str) -> None:
    """Remove a local pending submission or retry record without calling the engine."""
    try:
        record_path, _ = _find_record_path(slot, record_id)
    except FileNotFoundError:
        return
    _unlink_record(record_path)


def _summarize_pending_file(entry: Path, *, kind: str, source_job_id: str | None) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "record_id": entry.stem,
        "kind": kind,
        "source_job_id": source_job_id,
        "task_id": None,
        "model_id": None,
        "client_id": None,
        "installation_id": None,
        "damaged": False,
    }
    try:
        raw = entry.read_bytes()
        payload = raw[32:]
        header, sep, body = payload.partition(b"\n")
        if len(raw) >= 32 and sha256(payload).digest() == raw[:32] and sep == b"\n":
            hdr_doc = json.loads(header.decode("utf-8"))
            req_doc = json.loads(body.decode("utf-8"))
            if isinstance(hdr_doc, dict) and isinstance(req_doc, dict):
                summary["client_id"] = hdr_doc.get("client_id")
                summary["installation_id"] = hdr_doc.get("installation_id")
                task = req_doc.get("task")
                if isinstance(task, dict) and isinstance(task.get("id"), str) and isinstance(task.get("version"), str):
                    summary["task_id"] = f"{task['id']}@{task['version']}"
                summary["model_id"] = req_doc.get("support_ref")
            else:
                summary["damaged"] = True
        else:
            summary["damaged"] = True
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        summary["damaged"] = True
    return summary


def list_pending(slot: Path) -> list[dict[str, Any]]:
    """Enumerate unresolved submission and retry records in the active slot without dispatching them."""
    pending_dir = _pending_dir(slot)
    if not pending_dir.is_dir():
        return []
    candidates: list[tuple[float, Path, str, str | None]] = []
    for entry in pending_dir.iterdir():
        if (
            entry.is_file()
            and not entry.is_symlink()
            and entry.suffix == ".bin"
            and _RECORD_ID_RE.fullmatch(entry.stem)
        ):
            candidates.append((entry.stat().st_mtime, entry, "submit", None))
    retry_root = pending_dir / _RETRY_SUBDIR
    if retry_root.is_dir() and not retry_root.is_symlink():
        for source_dir in retry_root.iterdir():
            if source_dir.is_symlink() or not source_dir.is_dir() or not _JOB_ID_RE.fullmatch(source_dir.name):
                continue
            for entry in source_dir.iterdir():
                if (
                    entry.is_file()
                    and not entry.is_symlink()
                    and entry.suffix == ".json"
                    and _RECORD_ID_RE.fullmatch(entry.stem)
                ):
                    candidates.append((entry.stat().st_mtime, entry, "retry", source_dir.name))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [_summarize_pending_file(entry, kind=kind, source_job_id=src) for _, entry, kind, src in candidates]
