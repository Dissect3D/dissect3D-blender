# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Decode part-set manifests and check what an offline import depends on.

The shape tables mirror the public ``result_publication.part-set-1.0`` schema and
the typed upstream decoder. This module stays independent of Blender.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
import json
import math
import re
from typing import Any

PART_SET_FEATURE = "result_publication.part-set-1.0"
WHOLE_MESH_FEATURE = "result_publication.whole-mesh-1.0"
RP_0_1_FEATURE = "result_publication.rp-0.1"
MANIFEST_FILENAME = "manifest.json"
MANIFEST_BYTES_MAX = 262_144
ARTIFACT_BYTES_MAX = 268_435_456
SINGLE_MESH_BYTES_MAX = 1_048_576
PARTS_MAX = 64

_PART_SET_COUNT_TASKS = frozenset({"partcrafter.object", "ref.image-to-parts-count"})
_WHOLE_MESH_TASK_ID = "dissect3d.mesh.glb-copy"
_WHOLE_MESH_VALIDATOR_ID = "dissect3d.mesh.glb-copy.validator"
_WHOLE_MESH_POLICY = "embedded-position-triangles-glb-v1"
_RP_0_1_TASK_ID = "dissect3d.test.mesh-copy"
_RP_0_1_VALIDATOR_ID = "dissect3d.test.validator"
_RP_0_1_POLICY = "positive-index-triangular-obj-v1"

_DEPTH_MAX = 32
_NUMBER_BYTES_MAX = 64
_EXPONENT_MAX = 308
_INPUT_OCCURRENCES_MAX = 64
_INPUT_BYTES_MAX = 1_073_741_824
_IDENTITY = (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)
_IDENTITY_FLOAT = tuple(map(float, _IDENTITY))

Matrix = tuple[float, ...]


class IssueKind(StrEnum):
    """Cause categories that the artist can act on differently."""

    MISSING = "missing"
    DAMAGED = "damaged"
    UNSAFE = "unsafe"
    UNSUPPORTED = "unsupported"
    INCOMPLETE = "incomplete"
    CONFLICT = "conflict"
    SCENE = "scene failure"


class ImportIssue(Exception):
    """A rejected result or failed import, with text that is safe to show the artist."""

    def __init__(self, kind: IssueKind, stage: str, subject: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.stage = stage
        self.subject = subject


@dataclass(frozen=True)
class Artifact:
    """One required file and the exact content the manifest declares for it."""

    artifact_id: str
    filename: str
    byte_length: int
    sha256: str
    format: str = "obj"


@dataclass(frozen=True)
class Part:
    """One component with its column-major world placement and hierarchy metadata."""

    component_id: str
    part_index: int
    artifact: Artifact
    world_transform: Matrix
    parent_id: str | None = None
    local_transform: Matrix = _IDENTITY_FLOAT


@dataclass(frozen=True)
class PartSet:
    """A complete supported result, with parents ordered before their children."""

    result_id: str
    job_id: str
    attempt_id: str
    publication_id: str
    manifest_sha256: str
    parts: tuple[Part, ...]
    profile: str = PART_SET_FEATURE
    format: str = "obj"
    coordinate_status: str = "unknown"
    task_id: str = ""
    support_ref: str = ""
    warnings: tuple[str, ...] = ()


def _issue(kind: IssueKind, subject: str, message: str) -> ImportIssue:
    return ImportIssue(kind, "manifest", subject, message)


def _damaged(subject: str, message: str) -> ImportIssue:
    return _issue(IssueKind.DAMAGED, subject, f"The manifest is damaged: {subject} {message}.")


def _unsupported(subject: str, message: str) -> ImportIssue:
    return _issue(IssueKind.UNSUPPORTED, subject, f"This result is not supported: {subject} {message}.")


def _incomplete(subject: str, message: str) -> ImportIssue:
    return _issue(IssueKind.INCOMPLETE, subject, f"This result is incomplete: {subject} {message}.")


# Strict JSON


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate key")
    return record


def _integer_token(token: str) -> int:
    if len(token) > _NUMBER_BYTES_MAX or not -(2**63) <= int(token) < 2**63:
        raise ValueError("integer out of range")
    return int(token)


def _decimal_token(token: str) -> float:
    exponent = re.split("[eE]", token)[1:]
    if len(token) > _NUMBER_BYTES_MAX or (exponent and abs(int(exponent[0])) > _EXPONENT_MAX):
        raise ValueError("number out of range")
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("number out of range")
    return value


def _reject_constant(token: str) -> None:
    raise ValueError(f"{token} is not JSON")


def check_json_depth(text: str) -> None:
    depth = 0
    # An unterminated string consumes the rest, which keeps this scan linear.
    for match in re.finditer(r'"(?:[^"\\]|\\.)*+"?|[\[\]{}]', text, re.DOTALL):
        if match[0] in ("[", "{"):
            depth += 1
            if depth > _DEPTH_MAX:
                raise ValueError("nesting too deep")
        elif match[0] in ("]", "}"):
            depth -= 1


def decode_strict_json(text: str) -> Any:
    record = json.loads(
        text,
        object_pairs_hook=_unique_object,
        parse_int=_integer_token,
        parse_float=_decimal_token,
        parse_constant=_reject_constant,
    )
    # Escaped lone surrogates parse but are not valid text.
    json.dumps(record, ensure_ascii=False).encode("utf-8")
    return record


def _decode_json(raw: bytes) -> Any:
    try:
        text = raw.decode("utf-8")
        check_json_depth(text)
        record = decode_strict_json(text)
    except ValueError as error:
        raise _issue(
            IssueKind.DAMAGED,
            MANIFEST_FILENAME,
            f"{MANIFEST_FILENAME} is damaged. It is not valid, unambiguous JSON within the supported limits.",
        ) from error
    return record


# Schema shape

Check = Callable[[Any, str], None]


def _text(maximum: int | None = None, pattern: str | None = None, minimum: int = 1) -> Check:
    compiled = re.compile(pattern) if pattern else None

    def check(value: Any, path: str) -> None:
        if not isinstance(value, str) or len(value) < minimum:
            raise _damaged(path, "must be text")
        if maximum is not None and len(value) > maximum:
            raise _damaged(path, "is too long")
        if compiled and not compiled.fullmatch(value):
            raise _damaged(path, "is malformed")

    return check


def _integer(minimum: int | None = None, maximum: int | None = None) -> Check:
    def check(value: Any, path: str) -> None:
        if type(value) is not int:
            raise _damaged(path, "must be a whole number")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise _damaged(path, "is out of range")

    return check


def _number(value: Any, path: str) -> None:
    if type(value) not in (int, float):
        raise _damaged(path, "must be a number")


def _boolean(value: Any, path: str) -> None:
    if type(value) is not bool:
        raise _damaged(path, "must be true or false")


def _object(value: Any, path: str) -> None:
    if not isinstance(value, dict):
        raise _damaged(path, "must be an object")


def _choice(*allowed: str) -> Check:
    def check(value: Any, path: str) -> None:
        if not isinstance(value, str) or value not in allowed:
            raise _damaged(path, "is not a recognised value")

    return check


def _nullable(inner: Check) -> Check:
    def check(value: Any, path: str) -> None:
        if value is not None:
            inner(value, path)

    return check


def _array(inner: Check, minimum: int = 0, maximum: int | None = None) -> Check:
    def check(value: Any, path: str) -> None:
        if not isinstance(value, list):
            raise _damaged(path, "must be a list")
        if len(value) < minimum or (maximum is not None and len(value) > maximum):
            raise _damaged(path, "has an invalid number of entries")
        for index, item in enumerate(value):
            inner(item, f"{path}[{index}]")

    return check


def _section(required: dict[str, Check], optional: dict[str, Check] | None = None) -> Check:
    """Check an object whose only fields are the named ones."""
    fields = required | (optional or {})

    def check(value: Any, path: str) -> None:
        _object(value, path or MANIFEST_FILENAME)
        if value.keys() - fields.keys():
            raise _damaged(path or MANIFEST_FILENAME, "has an unrecognised field")
        for key, inner in fields.items():
            name = f"{path}.{key}" if path else key
            if key in value:
                inner(value[key], name)
            elif key in required:
                raise _damaged(name, "is missing")

    return check


def _mapping(key_pattern: str, inner: Check, minimum: int, maximum: int) -> Check:
    compiled = re.compile(key_pattern)

    def check(value: Any, path: str) -> None:
        _object(value, path)
        if not minimum <= len(value) <= maximum:
            raise _damaged(path, "has an invalid number of entries")
        for key, item in value.items():
            if not compiled.fullmatch(key):
                raise _damaged(path, "has a malformed name")
            inner(item, path)

    return check


def _filename(value: Any, path: str) -> None:
    """Require one portable path component, excluding Windows device and stream aliases."""
    if not isinstance(value, str):
        raise _damaged(path, "must be text")
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value)
        or value.endswith(".")
        or value.lower() == MANIFEST_FILENAME
        or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[0-9]", value.split(".")[0].upper())
    ):
        raise _issue(IssueKind.UNSAFE, path, f"The manifest names an unsafe file in {path}.")


_TEXT = _text()
_DIGEST = _text(pattern="[0-9a-f]{64}")
_ARTIFACT_ID = _text(pattern="art_[0-9a-f]{32}")
_COMPONENT_ID = _text(pattern="[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_MEDIA_TYPE = _text(128, r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+")
_VERSION = r"[0-9]+\.[0-9]+"
_TRANSFORM = _array(_number, 16, 16)
_FACE_INDICES = _array(_integer(0), 0, 1_000_000)

_FILE = _section(
    {
        "artifact_id": _ARTIFACT_ID,
        "filename": _filename,
        "role": _choice(
            "part_mesh",
            "assembled_mesh",
            "primary_mesh",
            "textured_mesh",
            "segmented_mesh",
            "segmentation_map",
            "bounding_boxes",
            "point_cloud",
            "splat_cloud",
            "material_map",
            "exploded_view",
            "preview",
            "mesh",
        ),
        "format": _choice("obj", "glb", "ply", "stl", "png", "webp", "gif", "mtl", "json", "npy"),
        "media_type": _MEDIA_TYPE,
        "byte_length": _integer(1, ARTIFACT_BYTES_MAX),
        "sha256": _DIGEST,
        "mandatory": _boolean,
        "availability": _choice("available", "data_deleted", "artifact_unavailable"),
        "fidelity": _choice(
            "generated_part",
            "segmented_part",
            "completed_part",
            "assembled_scene",
            "textured_mesh",
            "auxiliary_artifact",
            "byte_preserving_copy",
        ),
    }
)
_COMPONENT = _section(
    {
        "component_id": _COMPONENT_ID,
        "part_index": _integer(0, PARTS_MAX - 1),
        "artifact_ids": _array(_ARTIFACT_ID, 0, 8),
        "parent_id": _nullable(_COMPONENT_ID),
        "status": _choice("valid", "missing", "failed", "unusable"),
        "failure_reason": _nullable(_text(128)),
        "local_transform": _TRANSFORM,
    },
    {
        "bounds_aabb": _array(_number, 6, 6),
        "appearance": _section({"has_uvs": _boolean, "has_vertex_colors": _boolean, "has_textures": _boolean}),
        "source_face_indices": _FACE_INDICES,
    },
)
_INPUT_IDENTITY = _section(
    {
        "input_id": _text(pattern="inp_[0-9a-f]{32}"),
        "media_type": _MEDIA_TYPE,
        "byte_length": _integer(1, ARTIFACT_BYTES_MAX),
        "sha256": _DIGEST,
    }
)
# The schema leaves these engine records partly open. The typed upstream decoder closes them.
_SELECTION = _section(
    {
        "support_id": _text(pattern="mdl_[0-9a-f]{64}"),
        "support_ref": _TEXT,
        "support_sha256": _DIGEST,
        "code": _section(
            {
                "upstream_repository": _TEXT,
                "upstream_revision": _TEXT,
                "executed_repository": _TEXT,
                "executed_revision": _TEXT,
                "patches": _array(_section({"id": _TEXT, "sha256": _DIGEST})),
                "build_provenance": _TEXT,
            }
        ),
        "adapter": _section(
            {
                "id": _TEXT,
                "revision": _TEXT,
                "sha256": _DIGEST,
                "interface_version": _TEXT,
                "required_worker_features": _array(_text(minimum=0)),
            }
        ),
        "assets": _array(
            _section(
                {
                    "id": _TEXT,
                    "kind": _TEXT,
                    "source": _TEXT,
                    "revision": _TEXT,
                    "sha256": _DIGEST,
                    "byte_length": _integer(1),
                    "prerequisites": _array(_text(minimum=0)),
                    "rights_id": _TEXT,
                }
            ),
            0,
            1024,
        ),
        "task_binding_id": _text(pattern="tsk_[0-9a-f]{64}"),
        "task": _section({"id": _text(1024), "version": _text(32, _VERSION)}),
        "schemas": _array(_section({"id": _TEXT, "version": _TEXT, "sha256": _DIGEST}), 0, 1024),
        "runtime_id": _text(pattern="rtp_[0-9a-f]{64}"),
        "runtime_ref": _TEXT,
        "runtime_sha256": _DIGEST,
        "variant": _TEXT,
    }
)
_RESOLVED = _section(
    {
        "selection": _SELECTION,
        "effective_parameters": _object,
        "inputs": _mapping("[a-z][a-z0-9_]{0,63}", _array(_INPUT_IDENTITY, 1, 64), 1, 16),
        "readiness": _section(
            {"check_id": _TEXT, "fingerprint": _DIGEST, "runtime_realization": _TEXT, "integrity_sha256": _DIGEST}
        ),
        "validation": _array(_section({"validator_id": _TEXT, "revision": _TEXT, "status": _choice("passed")}), 1, 128),
        "evidence_scope": _text(128),
    }
)
_ASSEMBLY = _section(
    {
        "matrix_storage": _choice("column_major"),
        "vectors": _choice("column"),
        "composition": _choice("parent_world_times_local"),
    },
    {
        "normalization_transform": _nullable(_TRANSFORM),
        "inverse_normalization_transform": _nullable(_TRANSFORM),
    },
)
_COORDINATES = _section(
    {
        "axes": _text(64),
        "handedness": _choice("right_handed", "left_handed", "unknown"),
        "units": _text(64),
        "scale_assumption": _text(128),
    },
    {"space": _choice("input", "canonical", "exploded", "unknown")},
)
_MATERIAL_SLOT = _section(
    {
        "slot": _choice(
            "albedo",
            "metallic",
            "roughness",
            "metallic_roughness",
            "normal",
            "ao",
            "emissive",
            "mtl",
            "embedded_pbr",
        ),
        "artifact_id": _nullable(_ARTIFACT_ID),
    }
)
_MATERIALS = _section(
    {"status": _choice("none", "present", "unknown"), "artifact_ids": _array(_ARTIFACT_ID, 0, 32)},
    {"slots": _array(_MATERIAL_SLOT, 0, 32)},
)
_PROVENANCE = _section(
    {
        "resolved": _RESOLVED,
        "input_identities": _array(_INPUT_IDENTITY, 1, 16),
        "effective_seed": _nullable(_integer()),
        "preprocessing_path": _nullable(_text(128)),
        "declared_cpu_fallbacks": _array(_text(128), 0, 64),
        "intentional_modifications": _array(_text(256), 0, 64),
        "conformance_kit_version": _nullable(_text(pattern=_VERSION)),
        "transformations": _array(_text(1024), 0, 16),
        "reproducibility_limits": _array(_text(1024), 0, 16),
    },
    {"pipeline_stages": _array(_text(128), 0, 16)},
)
_FINDING = _section(
    {"severity": _choice("info", "warning", "error"), "code": _text(128)},
    {"component_id": _text(64), "part_index": _integer(0, PARTS_MAX - 1)},
)
_VALIDATION = _section(
    {
        "validator_id": _choice("dissect3d.part_set.validator"),
        "validator_revision": _choice("1"),
        "policy": _choice("part-set-declaration-v1"),
        "geometry_valid": _boolean,
        "part_count_valid": _boolean,
        "segmentation_valid": _nullable(_boolean),
        "partial": _boolean,
        "missing_components": _array(_text(64), 0, 64),
        "findings": _array(_FINDING, 0, 128),
    }
)
_SEGMENTATION = _section(
    {
        "input_role": _text(64),
        "input_face_count": _integer(1),
        "assigned_face_count": _integer(0),
        "unassigned_input_faces": _FACE_INDICES,
    },
    {"target_artifact_id": _nullable(_ARTIFACT_ID)},
)
_MANIFEST = _section(
    {
        "manifest_version": _choice("1.0"),
        "required_features": _array(_text(128), 1, 8),
        "result_id": _text(pattern="res_[0-9a-f]{32}"),
        "job_id": _text(pattern="job_[0-9a-f]{32}"),
        "attempt_id": _text(pattern="att_[0-9a-f]{32}"),
        "publication_id": _text(pattern="pub_[0-9a-f]{32}"),
        "published_at_ms": _integer(0),
        "files": _array(_FILE, 1, 64),
        "components": _array(_COMPONENT, 1, PARTS_MAX),
        "assembly": _ASSEMBLY,
        "coordinates": _COORDINATES,
        "materials": _MATERIALS,
        "provenance": _PROVENANCE,
        "validation": _VALIDATION,
    },
    {
        "segmentation": _SEGMENTATION,
        "task_extensions": _mapping(r"[a-z0-9._-]+/[0-9]+\.[0-9]+", _object, 0, 16),
    },
)


_SINGLE_COMPONENT = _section(
    {
        "component_id": _text(64),
        "artifact_ids": _array(_ARTIFACT_ID, 1, 1),
        "parent_id": _nullable(_text(64)),
        "status": _choice("valid", "missing", "failed", "unusable"),
        "local_transform": _TRANSFORM,
    }
)
_SINGLE_ASSEMBLY = _section(
    {
        "matrix_storage": _choice("column_major"),
        "vectors": _choice("column"),
        "composition": _choice("parent_world_times_local"),
    }
)
_SINGLE_COORDINATES = _section(
    {
        "axes": _text(64),
        "handedness": _choice("right_handed", "left_handed", "unknown"),
        "units": _text(64),
        "scale_assumption": _text(128),
    }
)
_SINGLE_MATERIALS = _section(
    {"status": _choice("none", "present", "unknown"), "artifact_ids": _array(_ARTIFACT_ID, 0, 32)}
)
_SINGLE_PROVENANCE = _section(
    {
        "resolved": _RESOLVED,
        "input_identities": _array(_INPUT_IDENTITY, 1, 1),
        "effective_seed": _nullable(_integer()),
        "transformations": _array(_text(1024), 0, 16),
        "reproducibility_limits": _array(_text(1024), 1, 16),
    }
)
_SINGLE_FINDING = _section({"severity": _choice("info", "warning", "error"), "code": _text(128)})
_SINGLE_VALIDATION = _section(
    {
        "validator_id": _text(128),
        "validator_revision": _text(128),
        "policy": _text(128),
        "geometry_valid": _boolean,
        "copy_fidelity": _boolean,
        "partial": _boolean,
        "missing_components": _array(_text(64), 0, 64),
        "findings": _array(_SINGLE_FINDING, 0, 64),
    }
)
_SINGLE_MESH_MANIFEST = _section(
    {
        "manifest_version": _choice("1.0"),
        "required_features": _array(_text(128), 1, 8),
        "result_id": _text(pattern="res_[0-9a-f]{32}"),
        "job_id": _text(pattern="job_[0-9a-f]{32}"),
        "attempt_id": _text(pattern="att_[0-9a-f]{32}"),
        "publication_id": _text(pattern="pub_[0-9a-f]{32}"),
        "published_at_ms": _integer(0),
        "files": _array(_FILE, 1, 1),
        "components": _array(_SINGLE_COMPONENT, 1, 1),
        "assembly": _SINGLE_ASSEMBLY,
        "coordinates": _SINGLE_COORDINATES,
        "materials": _SINGLE_MATERIALS,
        "provenance": _SINGLE_PROVENANCE,
        "validation": _SINGLE_VALIDATION,
    }
)


# Result semantics


def _check_profile(record: Any) -> str:
    """Name an unsupported version or feature before judging fields this version may not know."""
    _object(record, MANIFEST_FILENAME)
    version, features = record.get("manifest_version"), record.get("required_features")
    if isinstance(version, str) and version != "1.0":
        raise _unsupported("manifest_version", "is not 1.0")
    if isinstance(features, list) and features and all(isinstance(item, str) for item in features):
        unique = set(features)
        if len(unique) != 1 or next(iter(unique)) not in _PROFILE_DECODERS:
            supported = ", ".join(sorted(_PROFILE_DECODERS))
            raise _unsupported("required_features", f"must be one of: {supported}")
        if len(features) != 1:
            raise _damaged("required_features", "repeats an entry")
        return features[0]
    if "required_features" not in record:
        raise _damaged("required_features", "is missing")
    raise _damaged("required_features", "must be a list of feature names")


def _index_files(files: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    names = set()
    for index, item in enumerate(files):
        if item["artifact_id"] in by_id:
            raise _damaged(f"files[{index}].artifact_id", "is repeated")
        by_id[item["artifact_id"]] = item
        if item["filename"].lower() in names:
            subject = f"files[{index}].filename"
            raise _issue(IssueKind.UNSAFE, subject, f"The manifest names colliding files in {subject}.")
        names.add(item["filename"].lower())
    return by_id


def _check_inputs(inputs: dict[str, list[dict[str, Any]]]) -> None:
    items = [item for group in inputs.values() for item in group]
    if len(items) > _INPUT_OCCURRENCES_MAX or sum(item["byte_length"] for item in items) > _INPUT_BYTES_MAX:
        raise _damaged("provenance.resolved.inputs", "exceeds its limits")


def _index_components(record: dict[str, Any], files: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    indices = set()
    for index, item in enumerate(record["components"]):
        path = f"components[{index}]"
        if item["component_id"] in by_id:
            raise _damaged(f"{path}.component_id", "is repeated")
        if item["part_index"] in indices:
            raise _damaged(f"{path}.part_index", "is repeated")
        by_id[item["component_id"]] = item
        indices.add(item["part_index"])
        if any(reference not in files for reference in item["artifact_ids"]):
            raise _damaged(f"{path}.artifact_ids", "refers to an undeclared file")
        bounds = item.get("bounds_aabb")
        if bounds and any(low > high for low, high in zip(bounds[:3], bounds[3:], strict=True)):
            raise _damaged(f"{path}.bounds_aabb", "is inverted")
    for index, item in enumerate(record["components"]):
        if item["parent_id"] is not None and item["parent_id"] not in by_id:
            raise _damaged(f"components[{index}].parent_id", "refers to an undeclared part")
    return by_id


def _check_references(
    record: dict[str, Any], files: dict[str, dict[str, Any]], components: dict[str, dict[str, Any]]
) -> None:
    """Resolve the remaining file and part references, including optional sections."""
    materials = record["materials"]
    if any(reference not in files for reference in materials["artifact_ids"]):
        raise _damaged("materials.artifact_ids", "refers to an undeclared file")
    if any(slot["artifact_id"] not in files for slot in materials.get("slots", ()) if slot["artifact_id"]):
        raise _damaged("materials.slots", "refers to an undeclared file")
    target = record.get("segmentation", {}).get("target_artifact_id")
    if target is not None and target not in files:
        raise _damaged("segmentation.target_artifact_id", "refers to an undeclared file")

    by_index = {item["part_index"]: item["component_id"] for item in components.values()}
    for index, item in enumerate(record["validation"]["findings"]):
        named, numbered = item.get("component_id"), item.get("part_index")
        if (
            (named is not None and named not in components)
            or (numbered is not None and numbered not in by_index)
            or (named is not None and numbered is not None and by_index[numbered] != named)
        ):
            raise _damaged(f"validation.findings[{index}]", "does not match a declared part")


def _check_complete(record: dict[str, Any]) -> None:
    """Require the full requested part count and a validation record that agrees with it."""
    parameters = record["provenance"]["resolved"]["effective_parameters"]
    subject = "provenance.resolved.effective_parameters.num_parts"
    if "num_parts" not in parameters:
        raise _unsupported(subject, "is absent, so this is not an image and part count result")
    count = parameters["num_parts"]
    _integer(1, PARTS_MAX)(count, subject)
    for index, item in enumerate(record["components"]):
        if item["status"] != "valid":
            raise _incomplete(f"components[{index}]", f"is {item['status']}")
        if item["failure_reason"] is not None:
            raise _damaged(f"components[{index}].failure_reason", "contradicts a valid part")
    if {item["part_index"] for item in record["components"]} != set(range(count)):
        raise _incomplete("components", f"do not match the {count} requested parts")

    validation = record["validation"]
    for field in ("geometry_valid", "part_count_valid"):
        if not validation[field]:
            raise _incomplete(f"validation.{field}", "reports a failed check")
    if validation["partial"] or validation["missing_components"]:
        raise _incomplete("validation", "reports missing parts")
    if any(item["severity"] == "error" for item in validation["findings"]):
        raise _incomplete("validation.findings", "reports an error")


def _check_slice(record: dict[str, Any]) -> None:
    """Reject declared features that a texture-free image and count import cannot honour."""
    task = record["provenance"]["resolved"]["selection"]["task"]
    task_id, task_version = task["id"], task["version"]
    if "mask" in task_id:
        raise _unsupported("provenance.resolved.selection.task", "mask part-set results are not supported yet")
    if "segment" in task_id:
        raise _unsupported("provenance.resolved.selection.task", "segmentation part-set results are not supported yet")
    if task_id not in _PART_SET_COUNT_TASKS or task_version != "1.0":
        raise _unsupported("provenance.resolved.selection.task", f"task {task_id}@{task_version} is not supported")
    inputs = record["provenance"]["resolved"]["inputs"]
    if list(inputs.keys()) != ["image"] or len(inputs["image"]) != 1:
        raise _unsupported("provenance.resolved.inputs", "must contain exactly one image input")
    for field, value in record["coordinates"].items():
        if value != "unknown":
            raise _unsupported(f"coordinates.{field}", "declares a convention that cannot be applied yet")
    for field in ("normalization_transform", "inverse_normalization_transform"):
        transform = record["assembly"].get(field)
        if transform is not None and tuple(transform) != _IDENTITY:
            raise _unsupported(f"assembly.{field}", "is not the identity")
    if "segmentation" in record or record["validation"]["segmentation_valid"] is not None:
        raise _unsupported("segmentation", "belongs to a different kind of result")
    materials = record["materials"]
    if (
        materials["status"] == "present"
        or materials["artifact_ids"]
        or any(slot["artifact_id"] or slot["slot"] == "embedded_pbr" for slot in materials.get("slots", ()))
    ):
        raise _unsupported("materials", "requires materials or textures")


def _part_artifact(item: dict[str, Any], path: str, files: dict[str, dict[str, Any]]) -> Artifact:
    """Return the one mandatory OBJ that supplies a component's geometry."""
    if "source_face_indices" in item:
        raise _unsupported(f"{path}.source_face_indices", "belongs to a different kind of result")
    if item.get("appearance", {}).get("has_textures"):
        raise _unsupported(f"{path}.appearance", "requires textures")
    references = [files[reference] for reference in item["artifact_ids"]]
    if not references:
        raise _incomplete(path, "has no part file")
    for file in references:
        if "textured_mesh" in (file["role"], file["fidelity"]) or file["role"] == "material_map":
            raise _unsupported(file["filename"], "requires textures")
        if file["format"] == "mtl":
            raise _unsupported(file["filename"], "is a material file")
    meshes = [file for file in references if file["role"] == "part_mesh"]
    if len(meshes) != 1 or not meshes[0]["mandatory"]:
        raise _unsupported(path, "does not have exactly one required part mesh")
    mesh = meshes[0]
    if mesh["format"] != "obj" or mesh["media_type"] != "model/obj":
        raise _unsupported(mesh["filename"], "is not an OBJ mesh")
    if mesh["availability"] != "available":
        raise _issue(
            IssueKind.MISSING,
            mesh["filename"],
            f"The required part file {mesh['filename']} is declared unavailable. Save the result again.",
        )
    return Artifact(mesh["artifact_id"], mesh["filename"], mesh["byte_length"], mesh["sha256"])


def _compose(parent: Matrix, local: Matrix) -> Matrix:
    return tuple(
        sum(parent[k * 4 + row] * local[column * 4 + k] for k in range(4)) for column in range(4) for row in range(4)
    )


def _ordered_parts(components: list[dict[str, Any]], artifacts: list[Artifact]) -> tuple[Part, ...]:
    """Compose world transforms, placing each parent before its children."""
    parts: list[Part] = []
    worlds: dict[str | None, Matrix] = {None: tuple(map(float, _IDENTITY))}
    pending = sorted(range(len(components)), key=lambda index: components[index]["part_index"])
    while pending:
        ready = [index for index in pending if components[index]["parent_id"] in worlds]
        if not ready:
            raise _damaged(f"components[{pending[0]}].parent_id", "never reaches a root part")
        for index in ready:
            item = components[index]
            subject = f"components[{index}].local_transform"
            local = tuple(map(float, item["local_transform"]))
            if local[3::4] != (0, 0, 0, 1):
                raise _damaged(subject, "is not an affine transform")
            world = _compose(worlds[item["parent_id"]], local)
            if not all(map(math.isfinite, world)):
                raise _damaged(subject, "places the part outside the representable range")
            worlds[item["component_id"]] = world
            parts.append(
                Part(
                    item["component_id"],
                    item["part_index"],
                    artifacts[index],
                    world,
                    parent_id=item["parent_id"],
                    local_transform=local,
                )
            )
        pending = [index for index in pending if index not in ready]
    return tuple(parts)


def _collect_warnings(record: dict[str, Any]) -> tuple[str, ...]:
    """Collect non-blocking manifest findings and reproducibility limits without duplicates."""
    warnings: list[str] = []
    seen: set[str] = set()
    for finding in record["validation"]["findings"]:
        if finding["severity"] != "warning":
            continue
        code = finding["code"]
        component_id = finding.get("component_id")
        entry = f"{code} ({component_id})" if component_id else code
        if entry not in seen:
            seen.add(entry)
            warnings.append(entry)
    for limit in record["provenance"].get("reproducibility_limits", ()):
        if limit not in seen:
            seen.add(limit)
            warnings.append(limit)
    return tuple(warnings)


def _decode_part_set(record: dict[str, Any], digest: str) -> PartSet:
    _MANIFEST(record, "")
    files = _index_files(record["files"])
    _check_inputs(record["provenance"]["resolved"]["inputs"])
    _check_references(record, files, _index_components(record, files))
    _check_complete(record)
    _check_slice(record)

    artifacts = [_part_artifact(item, f"components[{index}]", files) for index, item in enumerate(record["components"])]
    used = {artifact.artifact_id for artifact in artifacts}
    for item in record["files"]:
        if item["mandatory"] and item["artifact_id"] not in used:
            raise _unsupported(item["filename"], "is required but is not a part mesh")
    selection = record["provenance"]["resolved"]["selection"]
    return PartSet(
        record["result_id"],
        record["job_id"],
        record["attempt_id"],
        record["publication_id"],
        digest,
        _ordered_parts(record["components"], artifacts),
        profile=PART_SET_FEATURE,
        format="obj",
        coordinate_status="unknown",
        task_id=selection["task"]["id"],
        support_ref=selection["support_ref"],
        warnings=_collect_warnings(record),
    )


def _decode_single_mesh(record: dict[str, Any], digest: str, *, whole_mesh: bool) -> PartSet:
    """Validate ``whole-mesh-1.0`` (GLB) or ``rp-0.1`` (OBJ) against upstream ``validate_profile``."""
    _SINGLE_MESH_MANIFEST(record, "")
    if whole_mesh:
        profile = WHOLE_MESH_FEATURE
        expected_format = "glb"
        expected_media = "model/gltf-binary"
        expected_task = _WHOLE_MESH_TASK_ID
        expected_validator = _WHOLE_MESH_VALIDATOR_ID
        expected_policy = _WHOLE_MESH_POLICY
        expected_coords = {
            "axes": "y_up_z_forward_minus_x_right",
            "handedness": "right_handed",
            "units": "meters",
            "scale_assumption": "declared_glTF",
        }
        coordinate_status = "declared_glTF"
    else:
        profile = RP_0_1_FEATURE
        expected_format = "obj"
        expected_media = "application/octet-stream"
        expected_task = _RP_0_1_TASK_ID
        expected_validator = _RP_0_1_VALIDATOR_ID
        expected_policy = _RP_0_1_POLICY
        expected_coords = {
            "axes": "unknown",
            "handedness": "unknown",
            "units": "unknown",
            "scale_assumption": "unknown",
        }
        coordinate_status = "unknown"

    file = record["files"][0]
    component = record["components"][0]
    if file["role"] != "mesh" or file["format"] != expected_format or file["media_type"] != expected_media:
        raise _unsupported(file["filename"], f"is not a {expected_format.upper()} mesh for {profile}")
    if whole_mesh and file["filename"] != "mesh.glb":
        raise _damaged("files[0].filename", "must be mesh.glb for whole-mesh-1.0")
    if not 1 <= file["byte_length"] <= SINGLE_MESH_BYTES_MAX:
        raise _unsupported(file["filename"], f"exceeds the {SINGLE_MESH_BYTES_MAX} byte limit")
    if not file["mandatory"]:
        raise _damaged("files[0].mandatory", "must be true")
    if file["availability"] != "available":
        raise _issue(
            IssueKind.MISSING,
            file["filename"],
            f"The required mesh file {file['filename']} is declared unavailable. Save the result again.",
        )
    if file["fidelity"] != "byte_preserving_copy":
        raise _unsupported("files[0].fidelity", "must be byte_preserving_copy")

    if component["artifact_ids"] != [file["artifact_id"]]:
        raise _damaged("components[0].artifact_ids", "must reference the sole mesh artifact")
    if component["parent_id"] is not None:
        raise _damaged("components[0].parent_id", "must be null")
    if component["status"] != "valid":
        raise _incomplete("components[0]", f"is {component['status']}")
    local = tuple(map(float, component["local_transform"]))
    if local != _IDENTITY_FLOAT:
        raise _unsupported("components[0].local_transform", "must be the identity transform")

    for key, expected in expected_coords.items():
        if record["coordinates"][key] != expected:
            raise _unsupported(f"coordinates.{key}", f"must be {expected}")
    materials = record["materials"]
    if materials["artifact_ids"] or (
        materials["status"] != "none" and (whole_mesh or materials["status"] != "unknown")
    ):
        raise _unsupported("materials", "requires materials or textures")

    provenance = record["provenance"]
    resolved = provenance["resolved"]
    _check_inputs(resolved["inputs"])
    selection = resolved["selection"]
    if selection["task"]["id"] != expected_task or selection["task"]["version"] != "1.0":
        raise _unsupported("provenance.resolved.selection.task", f"must be {expected_task}@1.0")
    if provenance["effective_seed"] is not None:
        raise _damaged("provenance.effective_seed", "must be null")
    if provenance["transformations"]:
        raise _damaged("provenance.transformations", "must be empty")
    input_id = provenance["input_identities"][0]
    if (
        input_id["media_type"] != expected_media
        or list(resolved["inputs"].keys()) != ["mesh"]
        or resolved["inputs"]["mesh"] != provenance["input_identities"]
        or input_id["byte_length"] != file["byte_length"]
        or input_id["sha256"] != file["sha256"]
    ):
        raise _damaged("provenance.input_identities", "does not match the mesh artifact")

    validation = record["validation"]
    if validation["validator_id"] != expected_validator or validation["policy"] != expected_policy:
        raise _unsupported("validation", f"must match {expected_validator} / {expected_policy}")
    if whole_mesh and validation["validator_revision"] != "1":
        raise _unsupported("validation.validator_revision", "must be 1")
    if not validation["geometry_valid"] or not validation["copy_fidelity"]:
        raise _incomplete("validation", "reports a failed geometry or copy fidelity check")
    if validation["partial"] or validation["missing_components"]:
        raise _incomplete("validation", "reports a partial result")
    if any(item["severity"] == "error" for item in validation["findings"]):
        raise _incomplete("validation.findings", "reports an error")
    if whole_mesh:
        if resolved["effective_parameters"]:
            raise _damaged("provenance.resolved.effective_parameters", "must be empty for whole-mesh-1.0")
        if not any(
            entry["validator_id"] == _WHOLE_MESH_VALIDATOR_ID
            and entry["revision"] == "1"
            and entry["status"] == "passed"
            for entry in resolved["validation"]
        ):
            raise _incomplete("provenance.resolved.validation", "missing passed GLB validator evidence")

    artifact = Artifact(
        file["artifact_id"], file["filename"], file["byte_length"], file["sha256"], format=expected_format
    )
    part = Part(
        component["component_id"],
        0,
        artifact,
        _IDENTITY_FLOAT,
        parent_id=None,
        local_transform=_IDENTITY_FLOAT,
    )
    return PartSet(
        record["result_id"],
        record["job_id"],
        record["attempt_id"],
        record["publication_id"],
        digest,
        (part,),
        profile=profile,
        format=expected_format,
        coordinate_status=coordinate_status,
        task_id=selection["task"]["id"],
        support_ref=selection["support_ref"],
        warnings=_collect_warnings(record),
    )


def _decode_whole_mesh(record: dict[str, Any], digest: str) -> PartSet:
    return _decode_single_mesh(record, digest, whole_mesh=True)


def _decode_rp_0_1(record: dict[str, Any], digest: str) -> PartSet:
    return _decode_single_mesh(record, digest, whole_mesh=False)


_PROFILE_DECODERS: dict[str, Callable[[dict[str, Any], str], PartSet]] = {
    PART_SET_FEATURE: _decode_part_set,
    WHOLE_MESH_FEATURE: _decode_whole_mesh,
    RP_0_1_FEATURE: _decode_rp_0_1,
}


def decode_manifest(raw: bytes) -> PartSet:
    """Return the complete supported assembly declared by the exact manifest bytes."""
    if len(raw) > MANIFEST_BYTES_MAX:
        raise _unsupported(MANIFEST_FILENAME, f"is larger than {MANIFEST_BYTES_MAX} bytes")
    record = _decode_json(raw)
    feature = _check_profile(record)
    return _PROFILE_DECODERS[feature](record, sha256(raw).hexdigest())
