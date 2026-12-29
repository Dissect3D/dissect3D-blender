# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify downloaded files and publish the manifest last so incomplete bundles stay hidden."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
from typing import Any

from ..client.upstream import Client, ClientError, Incompatible, TransportError

MANIFEST_BYTES_MAX = 262_144
PART_SET_BYTES_MAX = 268_435_456
SINGLE_MESH_BYTES_MAX = 1_048_576
_CHUNK_BYTES = 65_536

_PART_SET_FEATURE = "result_publication.part-set-1.0"
_WHOLE_MESH_FEATURE = "result_publication.whole-mesh-1.0"
_RP_0_1_FEATURE = "result_publication.rp-0.1"
_SUPPORTED_FEATURES = frozenset({_PART_SET_FEATURE, _WHOLE_MESH_FEATURE, _RP_0_1_FEATURE})

_RESULT_ID_RE = re.compile(r"^res_[0-9a-f]{32}$")
_ARTIFACT_ID_RE = re.compile(r"^art_[0-9a-f]{32}$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DEVICE_NAME_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])$", re.IGNORECASE)
_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9!#$&^_.+\-]+/[a-z0-9!#$&^_.+\-]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LENGTH_RE = re.compile(r"^[0-9]{1,12}$")
_CONTENT_RANGE_RE = re.compile(r"^bytes ([0-9]+)-([0-9]+)/([0-9]+)$")


class SaveError(ClientError):
    """A safe diagnostic for a failed bundle save or validation check."""


class SaveConflictError(SaveError):
    """Raised when the chosen destination already contains conflicting files."""


class SavePublishError(SaveError):
    """Raised when atomic publication fails, recording whether any files landed."""

    def __init__(self, message: str, *, partial: bool = False, installed_files: tuple[str, ...] = ()):
        super().__init__(message)
        self.partial = partial
        self.installed_files = installed_files


def _header(response: Any, name: str) -> str | None:
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    values = headers.get_all(name, [])
    if len(values) > 1:
        raise SaveError(f"Duplicate response header: {name}")
    return values[0] if values else None


def _is_inside_storage(destination: Path, extension_storage: Path) -> bool:
    dest_norm = Path(os.path.normcase(os.path.realpath(destination)))
    storage_norm = Path(os.path.normcase(os.path.realpath(extension_storage)))
    return dest_norm == storage_norm or dest_norm.is_relative_to(storage_norm)


def _decode_strict_json(raw: bytes) -> dict[str, Any]:
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return result

    def reject_constant(_: str) -> None:
        raise ValueError("Non-finite JSON constant")

    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise SaveError("Invalid result manifest JSON") from None
    if not isinstance(doc, dict):
        raise SaveError("Expected a JSON object for result manifest")
    return doc


def _validate_manifest_wire(
    raw: bytes, headers: dict[str, str | None], result_id: str
) -> tuple[str, list[dict[str, Any]]]:
    if headers.get("Transfer-Encoding") is not None or headers.get("Content-Encoding") is not None:
        raise SaveError("Manifest response used disallowed transfer or content encoding")
    if headers.get("Content-Type") != "application/json":
        raise SaveError("Manifest response must have application/json media type")
    length_raw = headers.get("Content-Length")
    if not isinstance(length_raw, str) or not _LENGTH_RE.fullmatch(length_raw):
        raise SaveError("Manifest response missing valid Content-Length")
    declared_len = int(length_raw)
    if declared_len > MANIFEST_BYTES_MAX or len(raw) > MANIFEST_BYTES_MAX or len(raw) != declared_len:
        raise SaveError("Manifest exceeds 262,144-byte cap or Content-Length mismatch")
    x_sha = headers.get("X-Content-SHA256")
    if not isinstance(x_sha, str) or not _SHA256_RE.fullmatch(x_sha) or x_sha != sha256(raw).hexdigest():
        raise SaveError("Manifest X-Content-SHA256 integrity check failed")

    doc = _decode_strict_json(raw)
    if doc.get("manifest_version") != "1.0" or doc.get("result_id") != result_id:
        raise Incompatible("Result manifest version or result_id does not match")

    required = doc.get("required_features")
    if (
        not isinstance(required, list)
        or len(required) != 1
        or not isinstance(required[0], str)
        or required[0] not in _SUPPORTED_FEATURES
    ):
        raise Incompatible("Unsupported result manifest required_features")
    feature = required[0]

    files = doc.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 64:
        raise Incompatible("Result manifest file table is empty or exceeds bounds")

    cap = SINGLE_MESH_BYTES_MAX if feature in (_WHOLE_MESH_FEATURE, _RP_0_1_FEATURE) else PART_SET_BYTES_MAX
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    validated: list[dict[str, Any]] = []
    for entry in files:
        if not isinstance(entry, dict):
            raise Incompatible("Invalid file entry in result manifest")
        art_id = entry.get("artifact_id")
        filename = entry.get("filename")
        media_type = entry.get("media_type")
        byte_length = entry.get("byte_length")
        digest = entry.get("sha256")
        availability = entry.get("availability")
        if (
            not isinstance(art_id, str)
            or not _ARTIFACT_ID_RE.fullmatch(art_id)
            or art_id in seen_ids
            or not isinstance(filename, str)
            or not _FILENAME_RE.fullmatch(filename)
            or filename.endswith(".")
            or ".." in filename
            or _DEVICE_NAME_RE.fullmatch(filename.split(".", 1)[0])
            or filename.lower() == "manifest.json"
            or filename.lower() in seen_names
            or not isinstance(media_type, str)
            or len(media_type) > 128
            or not _MEDIA_TYPE_RE.fullmatch(media_type)
            or type(byte_length) is not int
            or not 0 < byte_length <= cap
            or not isinstance(digest, str)
            or not _SHA256_RE.fullmatch(digest)
        ):
            raise Incompatible("Invalid or ambiguous artifact entry in result manifest")
        if availability != "available":
            raise SaveError(f"Artifact {filename} is not available for download")
        seen_ids.add(art_id)
        seen_names.add(filename.lower())
        validated.append(entry)

    if feature == _WHOLE_MESH_FEATURE:
        if (
            len(validated) != 1
            or validated[0]["filename"] != "mesh.glb"
            or validated[0]["media_type"] != "model/gltf-binary"
        ):
            raise Incompatible("Whole-mesh GLB manifest layout does not match profile")
    elif feature == _RP_0_1_FEATURE:
        if len(validated) != 1 or validated[0]["media_type"] != "application/octet-stream":
            raise Incompatible("rp-0.1 manifest layout does not match profile")

    return feature, validated


def _check_destination_conflicts(destination: Path, files: list[dict[str, Any]]) -> None:
    if destination.exists() and not destination.is_dir():
        raise SaveError("Destination path is not a directory")
    destination.mkdir(parents=True, exist_ok=True)
    expected_lower = {entry["filename"].lower() for entry in files} | {"manifest.json"}
    existing_lower = {name.lower() for name in os.listdir(destination)}
    conflicts = sorted(expected_lower & existing_lower)
    if conflicts:
        raise SaveConflictError(f"Destination already contains conflicting file(s): {', '.join(conflicts)}")
    for name in [entry["filename"] for entry in files] + ["manifest.json"]:
        if os.path.lexists(destination / name):
            raise SaveConflictError(f"Destination already contains {name}")


def _scratch_paths(scratch: Path, session_key: str, result_id: str, artifact_id: str) -> tuple[Path, Path]:
    key = sha256(f"{session_key}\0{result_id}\0{artifact_id}".encode("utf-8")).hexdigest()[:32]
    return scratch / f"{key}.part", scratch / f"{key}.meta.json"


def _discard_scratch_entry(part_path: Path, meta_path: Path) -> None:
    part_path.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)


def _load_resumable_prefix(
    part_path: Path,
    meta_path: Path,
    *,
    session_key: str,
    result_id: str,
    artifact_id: str,
    expected_length: int,
    expected_sha256: str,
) -> tuple[int, str | None]:
    if not part_path.is_file() or not meta_path.is_file():
        _discard_scratch_entry(part_path, meta_path)
        return 0, None
    try:
        meta = json.loads(meta_path.read_bytes().decode("utf-8"))
        prefix_len = part_path.stat().st_size
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        _discard_scratch_entry(part_path, meta_path)
        return 0, None

    expected_etag = f'"{expected_sha256}"'
    if (
        not isinstance(meta, dict)
        or meta.get("session_key") != session_key
        or meta.get("result_id") != result_id
        or meta.get("artifact_id") != artifact_id
        or meta.get("accept_ranges") != "bytes"
        or meta.get("etag") != expected_etag
        or meta.get("byte_length") != expected_length
        or meta.get("sha256") != expected_sha256
        or not 0 < prefix_len < expected_length
    ):
        _discard_scratch_entry(part_path, meta_path)
        return 0, None
    return prefix_len, expected_etag


def _write_meta(
    meta_path: Path,
    *,
    session_key: str,
    result_id: str,
    artifact_id: str,
    accept_ranges: str | None,
    etag: str | None,
    expected_length: int,
    expected_sha256: str,
) -> None:
    payload = {
        "session_key": session_key,
        "result_id": result_id,
        "artifact_id": artifact_id,
        "accept_ranges": accept_ranges,
        "etag": etag,
        "byte_length": expected_length,
        "sha256": expected_sha256,
    }
    meta_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")


def _stage_artifact(
    client: Client,
    entry: dict[str, Any],
    scratch: Path,
    *,
    session_key: str,
    result_id: str,
) -> Path:
    artifact_id = entry["artifact_id"]
    expected_len = entry["byte_length"]
    expected_sha = entry["sha256"]
    expected_media = entry["media_type"]
    expected_etag = f'"{expected_sha}"'
    part_path, meta_path = _scratch_paths(scratch, session_key, result_id, artifact_id)

    offset, req_etag = _load_resumable_prefix(
        part_path,
        meta_path,
        session_key=session_key,
        result_id=result_id,
        artifact_id=artifact_id,
        expected_length=expected_len,
        expected_sha256=expected_sha,
    )

    with client.read_artifact(artifact_id, offset=offset, etag=req_etag) as response:
        if _header(response, "Transfer-Encoding") is not None or _header(response, "Content-Encoding") is not None:
            _discard_scratch_entry(part_path, meta_path)
            raise SaveError("Artifact response used disallowed transfer or content encoding")
        if _header(response, "Content-Type") != expected_media:
            _discard_scratch_entry(part_path, meta_path)
            raise SaveError("Artifact Content-Type does not match manifest")
        length_hdr = _header(response, "Content-Length")
        if not isinstance(length_hdr, str) or not _LENGTH_RE.fullmatch(length_hdr):
            _discard_scratch_entry(part_path, meta_path)
            raise SaveError("Artifact response missing valid Content-Length")
        resp_len = int(length_hdr)
        x_sha = _header(response, "X-Content-SHA256")
        if x_sha is not None and x_sha != expected_sha:
            _discard_scratch_entry(part_path, meta_path)
            raise SaveError("Artifact X-Content-SHA256 does not match manifest")

        resp_accept_ranges = _header(response, "Accept-Ranges")
        resp_etag = _header(response, "ETag")
        resp_range = _header(response, "Content-Range")

        if response.status == 200:
            if resp_range is not None:
                _discard_scratch_entry(part_path, meta_path)
                raise SaveError("HTTP 200 artifact response must not include Content-Range")
            if resp_len != expected_len:
                _discard_scratch_entry(part_path, meta_path)
                raise SaveError("Artifact Content-Length does not match manifest")
            _write_meta(
                meta_path,
                session_key=session_key,
                result_id=result_id,
                artifact_id=artifact_id,
                accept_ranges=resp_accept_ranges,
                etag=resp_etag if resp_etag == expected_etag else None,
                expected_length=expected_len,
                expected_sha256=expected_sha,
            )
            mode = "wb"
            remaining = resp_len
        elif response.status == 206:
            if offset <= 0 or req_etag is None:
                _discard_scratch_entry(part_path, meta_path)
                raise SaveError("Unexpected HTTP 206 without negotiated range")
            if resp_etag != expected_etag:
                _discard_scratch_entry(part_path, meta_path)
                raise SaveError("HTTP 206 ETag validator does not match manifest SHA-256")
            match = _CONTENT_RANGE_RE.fullmatch(resp_range or "")
            if match is None:
                _discard_scratch_entry(part_path, meta_path)
                raise SaveError("Malformed Content-Range on HTTP 206 response")
            start, end, total = int(match[1]), int(match[2]), int(match[3])
            if start != offset or total != expected_len or end != total - 1 or resp_len != (end - start + 1):
                _discard_scratch_entry(part_path, meta_path)
                raise SaveError("HTTP 206 Content-Range disagrees with expected slice")
            mode = "r+b"
            remaining = resp_len
        else:
            _discard_scratch_entry(part_path, meta_path)
            raise SaveError(f"Unexpected artifact HTTP status: {response.status}")

        with open(part_path, mode) as handle:
            if mode == "r+b":
                handle.seek(offset)
                handle.truncate(offset)
            while remaining > 0:
                chunk = response.read(min(remaining, _CHUNK_BYTES))
                if not chunk:
                    handle.flush()
                    raise TransportError("Artifact stream ended early")
                handle.write(chunk)
                remaining -= len(chunk)
            handle.flush()
            os.fsync(handle.fileno())

    if part_path.stat().st_size != expected_len:
        _discard_scratch_entry(part_path, meta_path)
        raise SaveError("Staged artifact byte length does not match manifest")

    digest = sha256()
    with open(part_path, "rb") as handle:
        while True:
            block = handle.read(_CHUNK_BYTES)
            if not block:
                break
            digest.update(block)
    if digest.hexdigest() != expected_sha:
        _discard_scratch_entry(part_path, meta_path)
        raise SaveError("Staged artifact SHA-256 does not match manifest")

    return part_path


def _install_no_replace(
    destination: Path, target_name: str, *, source_path: Path | None = None, data: bytes | None = None
) -> None:
    tmp_path = destination / f".dissect3d_tmp_{secrets.token_hex(8)}"
    target_path = destination / target_name
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp_path, flags, 0o644)
    try:
        try:
            if data is not None:
                view = memoryview(data)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
            elif source_path is not None:
                with open(source_path, "rb") as src:
                    while True:
                        chunk = src.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        view = memoryview(chunk)
                        written = 0
                        while written < len(view):
                            written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        # Linking fails if the target exists, including if it appeared after the conflict check.
        os.link(tmp_path, target_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def save(
    client: Client,
    result_id: str,
    destination: Path,
    scratch: Path,
    *,
    session_key: str = "",
    extension_storage: Path | None = None,
) -> Path:
    """Stream, verify, and atomically publish a complete portable result bundle."""
    if not isinstance(result_id, str) or not _RESULT_ID_RE.fullmatch(result_id):
        raise ValueError("Invalid result identifier")
    destination = Path(destination)
    scratch = Path(scratch)
    if extension_storage is not None and _is_inside_storage(destination, Path(extension_storage)):
        raise SaveError("Choose a destination folder outside Dissect3D extension storage")

    scratch.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(scratch, 0o700)

    raw_manifest, manifest_headers = client.read_manifest(result_id)
    _feature, files = _validate_manifest_wire(raw_manifest, manifest_headers, result_id)
    _check_destination_conflicts(destination, files)

    staged: list[tuple[dict[str, Any], Path]] = []
    for entry in files:
        part_path = _stage_artifact(client, entry, scratch, session_key=session_key, result_id=result_id)
        staged.append((entry, part_path))

    installed: list[str] = []
    try:
        for entry, part_path in staged:
            _install_no_replace(destination, entry["filename"], source_path=part_path)
            installed.append(entry["filename"])
        # The manifest makes the bundle discoverable only after all artifacts are in place.
        _install_no_replace(destination, "manifest.json", data=raw_manifest)
    except OSError as exc:
        partial = bool(installed)
        msg = (
            f"Bundle installation failed after installing {', '.join(installed)}; choose another folder."
            if partial
            else f"Bundle installation failed ({exc}); no files were installed."
        )
        raise SavePublishError(msg, partial=partial, installed_files=tuple(installed)) from None

    for entry, _ in staged:
        part_path, meta_path = _scratch_paths(scratch, session_key, result_id, entry["artifact_id"])
        _discard_scratch_entry(part_path, meta_path)

    return destination / "manifest.json"
