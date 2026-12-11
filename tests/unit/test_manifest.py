"""Manifest decoding, profile rules and assembly composition."""

from hashlib import sha256
import unittest

from part_set_fixture import ARM_ID, BASE_ID, EXTRA_ID, IDENTITY, artifact, document, encode, put

from dissect3d_saved_result.manifest import ImportIssue, IssueKind, decode_manifest

RESOLVED = ("provenance", "resolved")
DELETE = object()


class ManifestCase(unittest.TestCase):
    def assert_rejected(self, raw, kind, subject=None):
        with self.assertRaises(ImportIssue) as caught:
            decode_manifest(raw)
        self.assertEqual(caught.exception.kind, kind, str(caught.exception))
        self.assertTrue(str(caught.exception))
        if subject is not None:
            self.assertEqual(caught.exception.subject, subject)

    def assert_changes_rejected(self, kind, cases):
        for path, value in cases:
            with self.subTest(path=path, value=repr(value)[:60]):
                record = document()
                if value is DELETE:
                    parent = record
                    for key in path[:-1]:
                        parent = parent[key]
                    del parent[path[-1]]
                else:
                    put(record, path, value)
                self.assert_rejected(encode(record), kind)


class WireTests(ManifestCase):
    def test_accepted_document_exposes_identity_and_exact_digest(self):
        raw = encode(document())
        part_set = decode_manifest(raw)
        self.assertEqual(part_set.result_id, "res_" + "1" * 32)
        self.assertEqual(part_set.job_id, "job_" + "2" * 32)
        self.assertEqual(part_set.attempt_id, "att_" + "3" * 32)
        self.assertEqual(part_set.publication_id, "pub_" + "4" * 32)
        self.assertEqual(part_set.manifest_sha256, sha256(raw).hexdigest())
        self.assertEqual([part.artifact.filename for part in part_set.parts], ["base.obj", "arm.obj"])

    def test_malformed_json_is_damaged(self):
        good = encode(document())
        nested = b'{"a":' * 33 + b"1" + b"}" * 33
        cases = {
            "truncated": b"{",
            "trailing": good + b"{}",
            "bom": b"\xef\xbb\xbf" + good,
            "not utf-8": good.replace(b"unit.image-count", b"\xff"),
            "lone surrogate": good.replace(b"unit.image-count", b"\\ud800"),
            "top-level array": b"[]",
            "root duplicate": good.replace(b"{", b'{"result_id": "x", ', 1),
            "nested duplicate": good.replace(b'"axes"', b'"axes": "unknown", "axes"'),
            "escaped duplicate": good.replace(b'"axes"', b'"\\u0061xes": "unknown", "axes"'),
            "nan": good.replace(b'"published_at_ms": 1', b'"published_at_ms": NaN'),
            "long number": good.replace(b'"published_at_ms": 1', b'"published_at_ms": ' + b"1" * 65),
            "integer range": good.replace(b'"published_at_ms": 1', b'"published_at_ms": 9223372036854775808'),
            "exponent range": good.replace(b'"local_transform": [1', b'"local_transform": [1e309', 1),
            "negative exponent range": good.replace(b'"local_transform": [1', b'"local_transform": [1e-400', 1),
            "depth": nested,
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                self.assertNotEqual(raw, good)
                self.assert_rejected(raw, IssueKind.DAMAGED)

    def test_hostile_unterminated_string_is_rejected_promptly(self):
        self.assert_rejected(b'\\"' * 130_000, IssueKind.DAMAGED)

    def test_nesting_limit_is_inclusive(self):
        record = document()
        for _ in range(30):
            record["task_extensions"] = {"unit.extra/1.0": record.get("task_extensions", {})}
        self.assertEqual(len(decode_manifest(encode(record)).parts), 2)
        record["task_extensions"] = {"unit.extra/1.0": record["task_extensions"]}
        self.assert_rejected(encode(record), IssueKind.DAMAGED)

    def test_manifest_size_limit_is_inclusive(self):
        raw = encode(document())
        decode_manifest(raw + b" " * (262_144 - len(raw)))
        self.assert_rejected(raw + b" " * (262_145 - len(raw)), IssueKind.UNSUPPORTED)

    def test_unsupported_profile_is_reported_before_shape(self):
        for path, value in (
            (("manifest_version",), "2.0"),
            (("required_features",), ["result_publication.part-set-1.0", "result_publication.future-9.0"]),
            (("required_features",), ["result_publication.rp-0.1"]),
        ):
            with self.subTest(value=value):
                record = document()
                put(record, path, value)
                del record["assembly"]
                self.assert_rejected(encode(record), IssueKind.UNSUPPORTED)


class ShapeTests(ManifestCase):
    def test_fields_outside_the_schema_are_damaged(self):
        selection = RESOLVED + ("selection",)
        self.assert_changes_rejected(
            IssueKind.DAMAGED,
            [
                (("result_id",), "invalid"),
                (("result_id",), "res_" + "1" * 32 + "\n"),
                (("job_id",), DELETE),
                (("surprise",), 1),
                (("required_features",), ["result_publication.part-set-1.0"] * 2),
                (("published_at_ms",), True),
                (("published_at_ms",), 1.0),
                (("files",), []),
                (("files", 0, "surprise"), 1),
                (("files", 0, "role"), "unknown_role"),
                (("files", 0, "mandatory"), 1),
                (("files", 0, "byte_length"), 268_435_457),
                (("files", 0, "sha256"), "A" * 64),
                (("components", 0, "parent_id"), DELETE),
                (("components", 0, "local_transform"), IDENTITY[:15]),
                (("components", 0, "appearance"), {"has_uvs": True}),
                (("components", 0, "bounds_aabb"), [1, 0, 0, 0, 1, 1]),
                (("assembly", "vectors"), "row"),
                (("coordinates", "axes"), ""),
                (("materials", "slots"), [{"slot": "albedo"}]),
                (("provenance", "effective_seed"), "1"),
                (("provenance", "input_identities", 0, "input_id"), "inp_1"),
                (RESOLVED + ("inputs",), {}),
                (RESOLVED + ("readiness", "fingerprint"), "x"),
                (RESOLVED + ("validation", 0, "status"), "failed"),
                (selection + ("runtime_id",), "rtp_1"),
                (selection + ("task", "surprise"), 1),
                (selection + ("code", "patches"), [{"id": "p"}]),
                (("validation", "validator_revision"), "2"),
                (("validation", "findings"), [{"severity": "fatal", "code": "x"}]),
                (("task_extensions",), {"Bad Key": {}}),
                (("task_extensions",), {"unit.extra/1.0": 3}),
            ],
        )

    def test_optional_sections_are_accepted(self):
        record = document()
        record["assembly"].update(normalization_transform=None, inverse_normalization_transform=IDENTITY)
        record["coordinates"]["space"] = "unknown"
        record["components"][0].update(
            bounds_aabb=[0, 0, 0, 1, 0, 1],
            appearance={"has_uvs": True, "has_vertex_colors": True, "has_textures": False},
        )
        record["materials"]["slots"] = [{"slot": "albedo", "artifact_id": None}]
        record["provenance"].update(effective_seed=7, pipeline_stages=["unit"], conformance_kit_version="1.0")
        record["task_extensions"] = {"unit.extra/1.0": {"free": [1, 2.5]}}
        record["validation"]["findings"] = [
            {"severity": "warning", "code": "unit", "component_id": "arm", "part_index": 0}
        ]
        record["files"].append(
            artifact(EXTRA_ID, "preview.png", b"x", role="preview", format="png", media_type="image/png")
            | {"mandatory": False, "availability": "data_deleted", "fidelity": "auxiliary_artifact"}
        )
        self.assertEqual(len(decode_manifest(encode(record)).parts), 2)

    def test_input_totals_are_bounded(self):
        item = document()["provenance"]["input_identities"][0]
        for inputs in (
            {"image": [item] * 64, "mask": [item]},
            {"image": [item | {"byte_length": 268_435_456}] * 5},
        ):
            record = document()
            put(record, RESOLVED + ("inputs",), inputs)
            self.assert_rejected(encode(record), IssueKind.DAMAGED, "provenance.resolved.inputs")


class ReferenceTests(ManifestCase):
    def test_unsafe_filenames(self):
        names = ("../x.obj", "a/b.obj", "a\\b.obj", "C:x.obj", "x.obj:s", "x.obj ", "x.obj.", ".x", "x\n", "é.obj", "")
        reserved = ("CON.obj", "nul", "com1.part.obj", "LPT9.obj", "manifest.json", "Manifest.JSON", "BASE.obj")
        self.assert_changes_rejected(IssueKind.UNSAFE, [(("files", 1, "filename"), n) for n in names + reserved])

    def test_ambiguous_or_broken_references_are_damaged(self):
        self.assert_changes_rejected(
            IssueKind.DAMAGED,
            [
                (("files", 1, "artifact_id"), BASE_ID),
                (("components", 1, "component_id"), "arm"),
                (("components", 1, "part_index"), 0),
                (("components", 0, "artifact_ids"), [EXTRA_ID]),
                (("components", 0, "parent_id"), "ghost"),
                (("components", 0, "parent_id"), "arm"),
                (("components", 1, "parent_id"), "arm"),
                (("components", 0, "failure_reason"), "but valid"),
                (("materials", "artifact_ids"), [EXTRA_ID]),
                (("materials", "slots"), [{"slot": "mtl", "artifact_id": EXTRA_ID}]),
                (("validation", "findings"), [{"severity": "info", "code": "x", "component_id": "ghost"}]),
                (
                    ("validation", "findings"),
                    [{"severity": "info", "code": "x", "component_id": "arm", "part_index": 1}],
                ),
            ],
        )


class CompletenessTests(ManifestCase):
    def test_incomplete_results(self):
        count = RESOLVED + ("effective_parameters", "num_parts")
        self.assert_changes_rejected(
            IssueKind.INCOMPLETE,
            [
                (count, 3),
                (count, 1),
                (("components", 1, "part_index"), 5),
                (("components", 0, "status"), "failed"),
                (("components", 0, "artifact_ids"), []),
                (("validation", "geometry_valid"), False),
                (("validation", "part_count_valid"), False),
                (("validation", "partial"), True),
                (("validation", "missing_components"), ["leg"]),
                (("validation", "findings"), [{"severity": "error", "code": "x"}]),
            ],
        )

    def test_part_count_parameter_must_be_a_bounded_integer(self):
        count = RESOLVED + ("effective_parameters", "num_parts")
        self.assert_changes_rejected(IssueKind.DAMAGED, [(count, v) for v in (True, 2.0, "2", 0, 65, None)])
        self.assert_changes_rejected(IssueKind.UNSUPPORTED, [(count, DELETE)])

    def test_unavailable_part_names_its_file(self):
        record = document()
        record["files"][1]["availability"] = "artifact_unavailable"
        self.assert_rejected(encode(record), IssueKind.MISSING, "arm.obj")


class DependencyTests(ManifestCase):
    def test_unsupported_content(self):
        textured = {"has_uvs": True, "has_vertex_colors": False, "has_textures": True}
        self.assert_changes_rejected(
            IssueKind.UNSUPPORTED,
            [
                (("files", 1, "format"), "ply"),
                (("files", 1, "media_type"), "application/octet-stream"),
                (("files", 1, "role"), "assembled_mesh"),
                (("files", 1, "fidelity"), "textured_mesh"),
                (("files", 1, "mandatory"), False),
                (("components", 0, "artifact_ids"), [ARM_ID, BASE_ID]),
                (("components", 0, "artifact_ids"), [ARM_ID, ARM_ID]),
                (("components", 0, "appearance"), textured),
                (("components", 0, "source_face_indices"), [0]),
                (("materials", "status"), "present"),
                (("materials", "artifact_ids"), [BASE_ID]),
                (("materials", "slots"), [{"slot": "mtl", "artifact_id": BASE_ID}]),
                (("materials", "slots"), [{"slot": "embedded_pbr", "artifact_id": None}]),
                (("validation", "segmentation_valid"), True),
                (
                    ("segmentation",),
                    {
                        "input_role": "mesh",
                        "input_face_count": 1,
                        "assigned_face_count": 1,
                        "unassigned_input_faces": [],
                    },
                ),
            ],
        )

    def test_extra_files(self):
        for changes, referenced in (
            ({"role": "assembled_mesh"}, False),
            ({"role": "material_map", "format": "png", "mandatory": False}, True),
            ({"role": "preview", "format": "mtl", "mandatory": False}, True),
        ):
            with self.subTest(changes=changes):
                record = document()
                record["files"].append(artifact(EXTRA_ID, "extra.bin", b"x", **changes))
                if referenced:
                    record["components"][0]["artifact_ids"].append(EXTRA_ID)
                self.assert_rejected(encode(record), IssueKind.UNSUPPORTED, "extra.bin")

    def test_unsupported_coordinates(self):
        moved = IDENTITY[:12] + [1, 0, 0, 1]
        self.assert_changes_rejected(
            IssueKind.UNSUPPORTED,
            [
                (("coordinates", "axes"), "y_up"),
                (("coordinates", "handedness"), "right_handed"),
                (("coordinates", "units"), "meters"),
                (("coordinates", "scale_assumption"), "unit_cube"),
                (("coordinates", "space"), "canonical"),
                (("assembly", "normalization_transform"), moved),
                (("assembly", "inverse_normalization_transform"), moved),
            ],
        )


class AssemblyTests(ManifestCase):
    def test_parent_world_is_applied_after_child_local(self):
        record = document()
        arm, base = record["components"]
        # Parent: +90 degrees about Z then translate (4, 5, 6). Child: scale X by 2, translate (2, 0, 0).
        base["local_transform"] = [0, 1, 0, 0, -1, 0, 0, 0, 0, 0, 1, 0, 4, 5, 6, 1]
        arm["local_transform"] = [2, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 2, 0, 0, 1]
        parts = decode_manifest(encode(record)).parts
        self.assertEqual([part.component_id for part in parts], ["base", "arm"])
        self.assertEqual([part.part_index for part in parts], [1, 0])
        self.assertEqual(parts[1].world_transform, (0, 2, 0, 0, -1, 0, 0, 0, 0, 0, 1, 0, 4, 7, 6, 1))

    def test_shared_mesh_can_be_placed_twice(self):
        record = document()
        record["files"].pop()
        record["components"][0]["artifact_ids"] = [BASE_ID]
        self.assertEqual({part.artifact.artifact_id for part in decode_manifest(encode(record)).parts}, {BASE_ID})

    def test_nonaffine_and_overflowing_transforms_are_damaged(self):
        for index, value in ((3, 1), (7, 1), (11, 1), (15, 2)):
            with self.subTest(index=index):
                record = document()
                record["components"][1]["local_transform"][index] = value
                self.assert_rejected(encode(record), IssueKind.DAMAGED, "components[1].local_transform")
        record = document()
        for item in record["components"]:
            item["local_transform"] = [1e200, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
        self.assert_rejected(encode(record), IssueKind.DAMAGED, "components[0].local_transform")


if __name__ == "__main__":
    unittest.main()
