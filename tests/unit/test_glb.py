"""Check the supported subset of binary glTF meshes before import."""

import json
from pathlib import Path
import struct
import tempfile
import unittest

import extension_path  # noqa: F401
import part_set_fixture as fixtures

from dissect3d.importers.glb import GLB_BYTES_MAX, GlbSummary, inspect_glb_steps
from dissect3d.importers.manifest import ImportIssue, IssueKind


def _drain(gen):
    while True:
        try:
            next(gen)
        except StopIteration as done:
            return done.value


def _mutate_json(glb_bytes, mutator):
    json_len = struct.unpack_from("<I", glb_bytes, 12)[0]
    root = json.loads(glb_bytes[20 : 20 + json_len])
    mutator(root)
    raw = json.dumps(root, separators=(",", ":")).encode("utf-8")
    raw += b" " * (-len(raw) % 4)
    chunks = struct.pack("<I4s", len(raw), b"JSON") + raw + glb_bytes[20 + json_len :]
    return struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks


class GlbCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def inspect(self, data):
        path = self.root / "mesh.glb"
        path.write_bytes(data)
        return _drain(inspect_glb_steps(path, "mesh.glb"))

    def assert_rejected(self, data, kind=None):
        path = self.root / "mesh.glb"
        path.write_bytes(data)
        with self.assertRaises(ImportIssue) as caught:
            _drain(inspect_glb_steps(path, "mesh.glb"))
        if kind is not None:
            self.assertEqual(caught.exception.kind, kind, str(caught.exception))
        return caught.exception

    def test_valid_triangle_glb(self):
        glb = fixtures.make_glb(((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 2.0, 0.0)))
        summary = self.inspect(glb)
        self.assertEqual(
            summary,
            GlbSummary(vertex_count=3, triangle_count=1, bounds=((0.0, 0.0, 0.0), (1.0, 2.0, 0.0))),
        )

    def test_header_and_chunk_errors(self):
        valid = fixtures.make_glb()
        cases = {
            "too short": b"glTF",
            "wrong magic": b"BAD!" + valid[4:],
            "wrong version": struct.pack("<4sII", b"glTF", 1, len(valid)) + valid[12:],
            "wrong total length": struct.pack("<4sII", b"glTF", 2, len(valid) + 4) + valid[12:],
            "oversized": valid + b"\x00" * (GLB_BYTES_MAX + 4 - len(valid)),
            "bad json chunk type": valid[:16] + b"XXXX" + valid[20:],
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                self.assert_rejected(data, IssueKind.DAMAGED)

    def test_strict_json_and_key_sets(self):
        valid = fixtures.make_glb()
        mutations = {
            "scene extras": lambda r: r["scenes"][0].update(extras={"a": 1}),
            "root extensions": lambda r: r.update(extensionsUsed=["KHR_materials_unlit"]),
            "explicit mode 4": lambda r: r["meshes"][0]["primitives"][0].update(mode=4),
            "external buffer uri": lambda r: r["buffers"][0].update(uri="external.bin"),
            "bufferView byteOffset": lambda r: r["bufferViews"][0].update(byteOffset=0),
            "bufferView byteStride": lambda r: r["bufferViews"][0].update(byteStride=12),
            "accessor wrong componentType": lambda r: r["accessors"][0].update(componentType=5123),
            "accessor wrong type": lambda r: r["accessors"][0].update(type="VEC2"),
            "wrong asset version": lambda r: r["asset"].update(version="1.0"),
            "wrong bounds max": lambda r: r["accessors"][0].update(max=[2.0, 1.0, 0.0]),
            "wrong bounds min": lambda r: r["accessors"][0].update(min=[-1.0, 0.0, 0.0]),
            "extra attribute": lambda r: r["meshes"][0]["primitives"][0]["attributes"].update(NORMAL=0),
            "buffer byteLength mismatch": lambda r: r["buffers"][0].update(byteLength=32),
        }
        for label, fn in mutations.items():
            with self.subTest(label=label):
                self.assert_rejected(_mutate_json(valid, fn))

    def test_degenerate_and_nonfinite_triangles_rejected(self):
        collinear = fixtures.make_glb(((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (2.0, 0.0, 0.0)))
        self.assert_rejected(collinear, IssueKind.DAMAGED)

        valid = bytearray(fixtures.make_glb())
        json_len = struct.unpack_from("<I", valid, 12)[0]
        bin_start = 28 + json_len
        struct.pack_into("<f", valid, bin_start, float("nan"))
        self.assert_rejected(bytes(valid), IssueKind.DAMAGED)

    def test_incremental_yielding(self):
        verts = []
        for i in range(1_050):
            verts.extend([(float(i), 0.0, 0.0), (float(i) + 1.0, 0.0, 0.0), (float(i), 1.0, 0.0)])
        path = self.root / "many.glb"
        path.write_bytes(fixtures.make_glb(verts))
        steps = inspect_glb_steps(path, "many.glb")
        yields = 0
        while True:
            try:
                next(steps)
                yields += 1
            except StopIteration as done:
                summary = done.value
                break
        self.assertGreaterEqual(yields, 2)
        self.assertEqual(summary.triangle_count, 1_050)
        self.assertEqual(summary.vertex_count, 3_150)


if __name__ == "__main__":
    unittest.main()
