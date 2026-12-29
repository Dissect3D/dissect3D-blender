"""Check accepted geometry, rejected syntax, and deterministic mesh summaries."""

from array import array
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401
from part_set_fixture import TETRAHEDRON_OBJ

from dissect3d.importers import obj
from dissect3d.importers.manifest import ImportIssue, IssueKind

TRIANGLE = b"v 0 0 0\nv 1 0 0\nv 0 1 0\n"
FACE = b"f 1 2 3\n"


def floats(*values):
    return sha256(array("f", values).tobytes()).hexdigest()


def faces(*polygons):
    sizes = array("i", map(len, polygons))
    corners = array("i", (corner for polygon in polygons for corner in polygon))
    return sha256(sha256(sizes.tobytes()).digest() + sha256(corners.tobytes()).digest()).hexdigest()


class ObjCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "part.obj"

    def scan(self, data):
        self.path.write_bytes(data)
        steps = obj.scan_steps(self.path, "arm.obj")
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return done.value

    def assert_rejected(self, data, kind):
        with self.assertRaises(ImportIssue) as caught:
            self.scan(data)
        self.assertEqual((caught.exception.kind, caught.exception.subject), (kind, "arm.obj"), str(caught.exception))


class AcceptedTests(ObjCase):
    def test_summary_matches_hand_computed_geometry(self):
        summary = self.scan(TRIANGLE + b"v 1 1 0\nf 1 2 4 3\nf 3 2 1\n").summary
        self.assertEqual((summary.vertex_count, summary.face_count, summary.corner_count), (4, 2, 7))
        self.assertEqual(summary.raw_sha256, floats(0, 0, 0, 1, 0, 0, 0, 1, 0, 1, 1, 0))
        self.assertEqual(summary.positions_sha256, summary.raw_sha256)
        self.assertEqual(summary.topology_sha256, faces((0, 1, 3, 2), (2, 1, 0)))
        self.assertEqual(summary.bounds, ((0, 0, 0), (1, 1, 0)))
        self.assertEqual(summary.weighted_count, 0)

    def test_relative_indices_resolve_where_the_face_appears(self):
        summary = self.scan(TRIANGLE + b"f -3 -2 -1\nv 0 0 1\nf -4 -3 -1\n").summary
        self.assertEqual(summary.topology_sha256, faces((0, 1, 2), (0, 1, 3)))

    def test_unused_vertices_are_dropped_in_source_order(self):
        geometry = self.scan(b"v 9 9 9\nv 0 0 0\nv 8 8 8 2\nv 1 0 0\nv 0 1 0 0.5\nf 5 2 4\n")
        self.assertEqual(geometry.summary.vertex_count, 3)
        self.assertEqual(geometry.summary.raw_sha256, floats(0, 0, 0, 1, 0, 0, 0, 1, 0))
        self.assertEqual(geometry.summary.topology_sha256, faces((2, 0, 1)))
        self.assertEqual(geometry.summary.bounds, ((0, 0, 0), (1, 2, 0)))
        self.assertEqual(list(geometry.weighted_vertices()), [(2, (0, 2, 0))])

    def test_homogeneous_weights_are_normalized(self):
        geometry = self.scan(b"v 0 0 0 2\nv 2 0 0 2\nv 0 2 0 -4\n" + FACE)
        self.assertEqual(geometry.summary.raw_sha256, floats(0, 0, 0, 2, 0, 0, 0, 2, 0))
        self.assertEqual(geometry.summary.positions_sha256, floats(0, 0, 0, 1, 0, 0, -0.0, -0.5, -0.0))
        self.assertEqual(geometry.summary.weighted_count, 3)
        self.assertEqual(list(geometry.weighted_vertices()), [(0, (0, 0, 0)), (1, (1, 0, 0)), (2, (0, -0.5, 0))])

    def test_supported_attributes_and_layout(self):
        bodies = {
            "labels": "o café\ng a b\ns 1\ns off\n".encode() + TRIANGLE + FACE,
            "uv and normal": TRIANGLE + b"vt 0\nvt 1 0\nvt 0 1 0\nvn 0 0 1\nf 1/1/1 2//-1 3/-1\n",
            "colors": b"v 0 0 0 1 0 0\nv 1 0 0 0 1 0\nv 0 1 0 0 0 1\n" + FACE,
            "comments": b"# x\n#MRGB ffff0000\n  v 0 0 0 # mtllib a\n\tv 1. 0e0 .0\nv +0 1E+0 -0 #\nf 1 +2 03 # 4\n",
            "crlf": (TRIANGLE + FACE).replace(b"\n", b"\r\n"),
            "no final newline": TRIANGLE + FACE[:-1],
        }
        for name, data in bodies.items():
            with self.subTest(name=name):
                summary = self.scan(data).summary
                self.assertEqual((summary.vertex_count, summary.topology_sha256), (3, faces((0, 1, 2))))

    def test_decimal_text_rounds_once_to_single_precision(self):
        above, below, tie = b"1.00000005960464477540", b"1.00000005960464477538", b"1.000000059604644775390625"
        summary = self.scan(b"v " + b" ".join((above, below, tie)) + b"\nv 0 0 0\nv 0 1 0\n" + FACE).summary
        self.assertEqual(summary.raw_sha256, floats(1 + 2**-23, 1, 1, 0, 0, 0, 0, 1, 0))

    def test_rounding_one_coordinate_leaves_its_neighbours_alone(self):
        beside = b"1.00000005960464493082184844752191565930"
        for neighbour in (b"-0", b"1.000000059604644775390625"):
            with self.subTest(neighbour=neighbour):
                summary = self.scan(b"v " + beside + b" " + neighbour + b" 0\nv 0 0 0\nv 0 0 1\n" + FACE).summary
                self.assertEqual(summary.raw_sha256, floats(1 + 2**-23, float(neighbour), 0, 0, 0, 0, 0, 0, 1))

    def test_negative_underflow_is_stored_as_positive_zero(self):
        lines = b"v -0 -1e-46 -1e-400\nv 1 -0.0 -0e5\nv 0 1 -7.0e-46\n"
        summary = self.scan(lines + FACE).summary
        self.assertEqual(summary.raw_sha256, floats(-0.0, 0, 0, 1, -0.0, -0.0, 0, 1, 0))
        self.assertEqual(summary.positions_sha256, summary.raw_sha256)


class RejectedTests(ObjCase):
    def assert_all_rejected(self, kind, cases):
        for data in cases:
            with self.subTest(data=data[:60]):
                self.assert_rejected(data, kind)

    def test_dependencies_and_other_primitives_are_unsupported(self):
        lines = (
            b"mtllib x.mtl",
            b"\tmtllib\tx.mtl",
            b"usemtl Red",
            b"maplib x",
            b"usemap x",
            b"call x.obj",
            b"shadow_obj x.obj",
            b"l 1 2",
            b"p 1",
            b"vp 0 0",
            b"curv 0 1 1 2",
            b"V 0 0 0",
            b"v 0 0 0 1 1 0 0",
            b"# continued \\",
            b"o name\\",
        )
        self.assert_all_rejected(IssueKind.UNSUPPORTED, [line + b"\n" + TRIANGLE + FACE for line in lines])

    def test_malformed_values_are_damaged(self):
        vertices = (
            b"0 0",
            b"0 0 0 1 0",
            b"nan 0 0",
            b"inf 0 0",
            b"0x1 0 0",
            b"1_0 0 0",
            b"0 0 0#c",
            b"0 0 0 0",
            b"1e39 0 0",
            b"1e38 0 0 1e-9",
            b"1e38 0 0 1e-300",
            b"1e999 0 0",
            b"0." + b"1" * 63 + b" 0 0",
            b"0 0 \x01 0",
        )
        others = (b"vt", b"vt 0 0 0 0", b"vt 1e39", b"vn 0 0", b"vn 0 0 x", b"o \xff", b"o a\x00b")
        self.assert_all_rejected(
            IssueKind.DAMAGED,
            [b"v " + body + b"\n" + TRIANGLE + FACE for body in vertices]
            + [body + b"\n" + TRIANGLE + FACE for body in others],
        )

    def test_unusable_topology_is_damaged(self):
        corners = (
            b"1 2",
            b"1 2 4",
            b"1 2 0",
            b"1 2 -4",
            b"1 2 2",
            b"1 2 3/1",
            b"1 2 3//1",
            b"1 2 3/",
            b"1 2 3/1/",
            b"1 2 3/1/1/1",
            b"1 2 3.0",
            b"1 2 3#x",
            b"1 2 " + b"0" * 16 + b"3",
        )
        self.assert_all_rejected(IssueKind.DAMAGED, [TRIANGLE + b"f " + body + b"\n" for body in corners])
        self.assert_all_rejected(
            IssueKind.DAMAGED,
            [
                b"",
                TRIANGLE,
                FACE + TRIANGLE,
                b"v 0 0 0\nv 1 0 0\nv 2 0 0\n" + FACE,
                b"v 1 0 0\nv 1.000000001 0 0\nv 1.000000001 1e-46 0\n" + FACE,
            ],
        )

    def test_repeated_faces_are_unsupported(self):
        self.assert_all_rejected(IssueKind.UNSUPPORTED, [TRIANGLE + FACE + face for face in (FACE, b"f 3 2 1\n")])

    def test_limits(self):
        self.scan(b"#" * 65_535 + b"\n" + TRIANGLE + FACE)
        self.assert_rejected(b"#" * 65_536 + b"\n" + TRIANGLE + FACE, IssueKind.UNSUPPORTED)
        for name, extra in (
            ("VERTICES_MAX", b"v 1 1 1\n"),
            ("VERTICES_MAX", b"vt 0\n" * 4),
            ("VERTICES_MAX", b"vn 0 0 1\n" * 4),
            ("FACES_MAX", b"v 1 1 1\nf 1 2 4\n"),
        ):
            with self.subTest(extra=extra[:8]), mock.patch.multiple(obj, VERTICES_MAX=4, FACES_MAX=1):
                self.scan(TRIANGLE + FACE)
                with mock.patch.object(obj, name, 3 if name == "VERTICES_MAX" else 1):
                    self.assert_rejected(TRIANGLE + FACE + extra, IssueKind.UNSUPPORTED)


class StepTests(ObjCase):
    def test_scan_yields_and_releases_its_file_when_closed(self):
        self.path.write_bytes(b"# padding\n" * 20_000 + TRIANGLE + FACE)
        steps = obj.scan_steps(self.path, "arm.obj")
        for _ in range(3):
            next(steps)
        steps.close()
        self.path.unlink()


class PolicyTests(ObjCase):
    def scan_with(self, data, **kwargs):
        self.path.write_bytes(data)
        steps = obj.scan_steps(self.path, "part.obj", **kwargs)
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return done.value

    def test_part_set_limits_and_zero_area_tolerance(self):
        self.assertEqual(obj.VERTICES_MAX, 2_500_000)
        self.assertEqual(obj.FACES_MAX, 5_000_000)
        mixed = b"v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 0\nf 1 4 2\nf 1 2 3\n"
        result = self.scan_with(mixed, allow_zero_area=True)
        self.assertEqual(result.summary.face_count, 2)
        self.assertEqual(result.summary.zero_area_face_count, 1)

        # Weighted vertices with zero-area face still preserve both faces.
        weighted_mixed = b"v 0 0 0 2\nv 2 0 0 2\nv 0 2 0 2\nv 0 0 0 2\nf 1 4 2\nf 1 2 3\n"
        weighted = self.scan_with(weighted_mixed, allow_zero_area=True)
        self.assertEqual(weighted.summary.weighted_count, 4)
        self.assertEqual(weighted.summary.zero_area_face_count, 1)

        # All-zero or repeated-index faces still fail closed.
        for bad in (
            b"v 0 0 0\nv 1 0 0\nv 2 0 0\nf 1 2 3\n",
            b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 1 2\nf 1 2 3\n",
            b"v 0 0 0\nv nan 0 0\nv 0 1 0\nf 1 2 3\n",
        ):
            with self.subTest(bad=bad), self.assertRaises(ImportIssue) as caught:
                self.scan_with(bad, allow_zero_area=True)
            self.assertEqual(caught.exception.kind, IssueKind.DAMAGED)

    def test_strict_single_mesh_obj_policy(self):
        ok = self.scan_with(TETRAHEDRON_OBJ, strict_single_mesh=True)
        self.assertEqual((ok.summary.vertex_count, ok.summary.face_count), (4, 4))

        for label, bad in (
            ("mixed zero area", b"v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nv 0 0 0\nf 1 5 2\nf 1 3 2\nf 1 2 4\nf 1 4 3\n"),
            ("too few faces", TETRAHEDRON_OBJ.removesuffix(b"f 2 3 4\n")),
            ("negative index", TETRAHEDRON_OBJ.replace(b"f 1 3 2", b"f -4 -2 -3")),
            ("uv directive", b"vt 0 0\n" + TETRAHEDRON_OBJ),
            ("object directive", b"o Mesh\n" + TETRAHEDRON_OBJ),
            ("coord > 1e6", TETRAHEDRON_OBJ.replace(b"v 1 0 0", b"v 1000001 0 0")),
            ("line > 4096", b"#" * 4096 + b"\n" + TETRAHEDRON_OBJ),
            ("quad face", b"v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nf 1 2 3 4\nf 1 2 4\nf 1 3 4\nf 2 3 4\n"),
        ):
            with self.subTest(label=label), self.assertRaises(ImportIssue):
                self.scan_with(bad, strict_single_mesh=True)

        with mock.patch.object(obj, "STRICT_LINES_MAX", 5), self.assertRaises(ImportIssue):
            self.scan_with(TETRAHEDRON_OBJ, strict_single_mesh=True)


if __name__ == "__main__":
    unittest.main()
