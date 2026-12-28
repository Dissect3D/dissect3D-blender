"""Self-contained part-set documents for the public unit tests."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extension"))

IDENTITY = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
BASE_ID = "art_" + "a" * 32
ARM_ID = "art_" + "b" * 32
EXTRA_ID = "art_" + "c" * 32
BASE_OBJ = b"o Base\nv 0 0 0\nv 3 0 0\nv 0 3 0\nf 1 2 3\n"
ARM_OBJ = b"o Arm\nv 0 0 0\nv 1 0 0\nv 0 0 1\nf 1 2 3\n"
TETRAHEDRON_OBJ = b"v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 3 2\nf 1 2 4\nf 1 4 3\nf 2 3 4\n"
DIGEST = sha256(b"unit fixture").hexdigest()


def make_glb(vertices=((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0))):
    """Build a minimal valid ``embedded-position-triangles-glb-v1`` binary."""
    bin_raw = b"".join(struct.pack("<3f", *v) for v in vertices)
    xs = [v[0] for v in vertices]
    ys = [v[1] for v in vertices]
    zs = [v[2] for v in vertices]
    root = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": len(vertices),
                "type": "VEC3",
                "min": [min(xs), min(ys), min(zs)],
                "max": [max(xs), max(ys), max(zs)],
            }
        ],
        "bufferViews": [{"buffer": 0, "byteLength": len(bin_raw)}],
        "buffers": [{"byteLength": len(bin_raw)}],
    }
    json_raw = json.dumps(root, separators=(",", ":")).encode("utf-8")
    json_raw += b" " * (-len(json_raw) % 4)
    bin_padded = bin_raw + b"\x00" * (-len(bin_raw) % 4)
    chunks = (
        struct.pack("<I4s", len(json_raw), b"JSON")
        + json_raw
        + struct.pack("<I4s", len(bin_padded), b"BIN\x00")
        + bin_padded
    )
    return struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks


def artifact(artifact_id, filename, data, **changes):
    record = {
        "artifact_id": artifact_id,
        "filename": filename,
        "role": "part_mesh",
        "format": "obj",
        "media_type": "model/obj",
        "byte_length": len(data),
        "sha256": sha256(data).hexdigest(),
        "mandatory": True,
        "availability": "available",
        "fidelity": "generated_part",
    }
    record.update(changes)
    return record


def component(name, index, artifact_id, parent=None, transform=None):
    return {
        "component_id": name,
        "part_index": index,
        "artifact_ids": [artifact_id],
        "parent_id": parent,
        "status": "valid",
        "failure_reason": None,
        "local_transform": transform or list(IDENTITY),
    }


_INPUT = {"input_id": "inp_" + "1" * 32, "media_type": "image/png", "byte_length": 10, "sha256": DIGEST}
_DOCUMENT = {
    "manifest_version": "1.0",
    "required_features": ["result_publication.part-set-1.0"],
    "result_id": "res_" + "1" * 32,
    "job_id": "job_" + "2" * 32,
    "attempt_id": "att_" + "3" * 32,
    "publication_id": "pub_" + "4" * 32,
    "published_at_ms": 1,
    "files": [artifact(BASE_ID, "base.obj", BASE_OBJ), artifact(ARM_ID, "arm.obj", ARM_OBJ)],
    "components": [component("arm", 0, ARM_ID, "base"), component("base", 1, BASE_ID)],
    "assembly": {"matrix_storage": "column_major", "vectors": "column", "composition": "parent_world_times_local"},
    "coordinates": {"axes": "unknown", "handedness": "unknown", "units": "unknown", "scale_assumption": "unknown"},
    "materials": {"status": "none", "artifact_ids": []},
    "provenance": {
        "resolved": {
            "selection": {
                "support_id": "mdl_" + "5" * 64,
                "support_ref": "unit@1.0",
                "support_sha256": DIGEST,
                "code": {
                    "upstream_repository": "https://example.invalid/unit",
                    "upstream_revision": "1",
                    "executed_repository": "https://example.invalid/unit",
                    "executed_revision": "1",
                    "patches": [],
                    "build_provenance": "unit",
                },
                "adapter": {
                    "id": "unit",
                    "revision": "1",
                    "sha256": DIGEST,
                    "interface_version": "1.0",
                    "required_worker_features": [],
                },
                "assets": [],
                "task_binding_id": "tsk_" + "6" * 64,
                "task": {"id": "ref.image-to-parts-count", "version": "1.0"},
                "schemas": [{"id": "unit.input", "version": "1.0", "sha256": DIGEST}],
                "runtime_id": "rtp_" + "7" * 64,
                "runtime_ref": "unit@1.0",
                "runtime_sha256": DIGEST,
                "variant": "unit",
            },
            "effective_parameters": {"num_parts": 2},
            "inputs": {"image": [_INPUT]},
            "readiness": {
                "check_id": "unit",
                "fingerprint": DIGEST,
                "runtime_realization": "unit",
                "integrity_sha256": DIGEST,
            },
            "validation": [{"validator_id": "unit", "revision": "1", "status": "passed"}],
            "evidence_scope": "unit",
        },
        "input_identities": [_INPUT],
        "effective_seed": None,
        "preprocessing_path": None,
        "declared_cpu_fallbacks": [],
        "intentional_modifications": [],
        "conformance_kit_version": None,
        "transformations": [],
        "reproducibility_limits": [],
    },
    "validation": {
        "validator_id": "dissect3d.part_set.validator",
        "validator_revision": "1",
        "policy": "part-set-declaration-v1",
        "geometry_valid": True,
        "part_count_valid": True,
        "segmentation_valid": None,
        "partial": False,
        "missing_components": [],
        "findings": [],
    },
}


def document():
    """Return a fresh two-part document whose child is listed before its parent."""
    return deepcopy(_DOCUMENT)


def single_mesh_document(data, *, whole_mesh=False):
    """Return a fresh single-mesh manifest (whole-mesh-1.0 GLB or rp-0.1 OBJ)."""
    if whole_mesh:
        feature = "result_publication.whole-mesh-1.0"
        filename, fmt, media_type = "mesh.glb", "glb", "model/gltf-binary"
        task_id = "dissect3d.mesh.glb-copy"
        validator_id = "dissect3d.mesh.glb-copy.validator"
        policy = "embedded-position-triangles-glb-v1"
        coords = {
            "axes": "y_up_z_forward_minus_x_right",
            "handedness": "right_handed",
            "units": "meters",
            "scale_assumption": "declared_glTF",
        }
    else:
        feature = "result_publication.rp-0.1"
        filename, fmt, media_type = "mesh.obj", "obj", "application/octet-stream"
        task_id = "dissect3d.test.mesh-copy"
        validator_id = "dissect3d.test.validator"
        policy = "positive-index-triangular-obj-v1"
        coords = {"axes": "unknown", "handedness": "unknown", "units": "unknown", "scale_assumption": "unknown"}
    digest = sha256(data).hexdigest()
    mesh_input = {"input_id": "inp_" + "1" * 32, "media_type": media_type, "byte_length": len(data), "sha256": digest}
    selection = deepcopy(_DOCUMENT["provenance"]["resolved"]["selection"])
    selection["task"] = {"id": task_id, "version": "1.0"}
    return {
        "manifest_version": "1.0",
        "required_features": [feature],
        "result_id": "res_" + "1" * 32,
        "job_id": "job_" + "2" * 32,
        "attempt_id": "att_" + "3" * 32,
        "publication_id": "pub_" + "4" * 32,
        "published_at_ms": 1,
        "files": [
            {
                "artifact_id": BASE_ID,
                "filename": filename,
                "role": "mesh",
                "format": fmt,
                "media_type": media_type,
                "byte_length": len(data),
                "sha256": digest,
                "mandatory": True,
                "availability": "available",
                "fidelity": "byte_preserving_copy",
            }
        ],
        "components": [
            {
                "component_id": "mesh",
                "artifact_ids": [BASE_ID],
                "parent_id": None,
                "status": "valid",
                "local_transform": list(IDENTITY),
            }
        ],
        "assembly": {
            "matrix_storage": "column_major",
            "vectors": "column",
            "composition": "parent_world_times_local",
        },
        "coordinates": coords,
        "materials": {"status": "none", "artifact_ids": []},
        "provenance": {
            "resolved": {
                "selection": selection,
                "effective_parameters": {},
                "inputs": {"mesh": [mesh_input]},
                "readiness": deepcopy(_DOCUMENT["provenance"]["resolved"]["readiness"]),
                "validation": [{"validator_id": validator_id, "revision": "1", "status": "passed"}],
                "evidence_scope": "unit",
            },
            "input_identities": [mesh_input],
            "effective_seed": None,
            "transformations": [],
            "reproducibility_limits": ["Unit test copy only."],
        },
        "validation": {
            "validator_id": validator_id,
            "validator_revision": "1",
            "policy": policy,
            "geometry_valid": True,
            "copy_fidelity": True,
            "partial": False,
            "missing_components": [],
            "findings": [],
        },
    }


def encode(record):
    return json.dumps(record).encode()


def put(record, path, value):
    """Set one value addressed by a tuple of keys and indices."""
    for key in path[:-1]:
        record = record[key]
    record[path[-1]] = value
