"""Self-contained part-set documents for the public unit tests."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extension"))

IDENTITY = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
BASE_ID = "art_" + "a" * 32
ARM_ID = "art_" + "b" * 32
EXTRA_ID = "art_" + "c" * 32
BASE_OBJ = b"o Base\nv 0 0 0\nv 3 0 0\nv 0 3 0\nf 1 2 3\n"
ARM_OBJ = b"o Arm\nv 0 0 0\nv 1 0 0\nv 0 0 1\nf 1 2 3\n"
DIGEST = sha256(b"unit fixture").hexdigest()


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
                "task": {"id": "unit.image-count", "version": "1.0"},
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


def encode(record):
    return json.dumps(record).encode()


def put(record, path, value):
    """Set one value addressed by a tuple of keys and indices."""
    for key in path[:-1]:
        record = record[key]
    record[path[-1]] = value
