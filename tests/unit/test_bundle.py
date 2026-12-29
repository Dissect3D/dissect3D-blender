"""Check file access, integrity, and cleanup of temporary preview copies."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401
from part_set_fixture import (
    ARM_OBJ,
    BASE_OBJ,
    EXTRA_ID,
    IDENTITY,
    TETRAHEDRON_OBJ,
    artifact,
    document,
    encode,
    make_glb,
    single_mesh_document,
)

import dissect3d
from dissect3d.importers import bundle
from dissect3d.importers.glb import GlbSummary
from dissect3d.importers.manifest import ImportIssue, IssueKind
from dissect3d.importers.obj import ObjSummary


class BundleCase(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        patcher = mock.patch.object(tempfile, "tempdir", str(self.scratch))
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name="saved result café", record=None, arm=ARM_OBJ):
        directory = self.root / name
        directory.mkdir()
        if record is None:
            record = document()
        (directory / "manifest.json").write_bytes(encode(record))
        (directory / "base.obj").write_bytes(BASE_OBJ)
        if arm is not None:
            (directory / "arm.obj").write_bytes(arm)
        return directory

    def with_arm(self, data):
        record = document()
        record["files"][1].update(artifact(record["files"][1]["artifact_id"], "arm.obj", data))
        return record

    def assert_rejected(self, path, kind, subject=None):
        with self.assertRaises(ImportIssue) as caught, bundle.inspect_bundle(path):
            pass
        self.assertEqual(caught.exception.kind, kind, str(caught.exception))
        if subject:
            self.assertEqual(caught.exception.subject, subject)
        self.assertEqual(list(self.scratch.iterdir()), [], "Scratch was not removed")
        self.assertNotIn(str(self.root), str(caught.exception), "Feedback exposes a personal path")
        return caught.exception


class CaptureTests(BundleCase):
    @unittest.skipUnless(os.name == "nt", "Windows scratch sharing")
    def test_changed_scratch_is_rejected_before_preview(self):
        data = b"vt 0.25 0.50\n" + ARM_OBJ
        directory = self.write(record=self.with_arm(data), arm=data)
        capture = bundle._capture_steps

        def change_after_capture(source, item, target):
            yield from capture(source, item, target)
            if item.filename == "arm.obj":
                target.write_bytes(data.replace(b"0.25", b"0.75"))

        with mock.patch.object(bundle, "_capture_steps", change_after_capture):
            issue = self.assert_rejected(directory / "manifest.json", IssueKind.DAMAGED, "arm.obj")
        self.assertEqual(issue.stage, "scratch")

    @unittest.skipUnless(os.name == "nt", "Windows scratch sharing")
    def test_scratch_open_failure_names_the_artifact_and_scratch_stage(self):
        directory = self.write()
        capture = bundle._capture_steps

        for replace_with_directory, kind in ((False, IssueKind.MISSING), (True, IssueKind.UNSAFE)):
            with self.subTest(replace_with_directory=replace_with_directory):

                def replace_after_capture(source, item, target):
                    yield from capture(source, item, target)
                    if item.filename == "arm.obj":
                        target.unlink()
                        if replace_with_directory:
                            target.mkdir()

                with mock.patch.object(bundle, "_capture_steps", replace_after_capture):
                    issue = self.assert_rejected(directory / "manifest.json", kind, "arm.obj")
                self.assertEqual(issue.stage, "scratch")
                self.assertIn("Open the saved result again", str(issue))

    def test_verified_bytes_survive_changes_to_the_source(self):
        directory = self.write()
        before = sorted(path.name for path in directory.iterdir())
        with bundle.inspect_bundle(directory / "manifest.json") as verified:
            self.assertEqual(sorted(path.name for path in directory.iterdir()), before)
            base, arm = verified.part_set.parts
            (directory / "arm.obj").write_bytes(b"replaced")
            shutil.rmtree(directory)
            self.assertEqual(verified.obj_path(base).read_bytes(), BASE_OBJ)
            self.assertEqual(verified.obj_path(arm).read_bytes(), ARM_OBJ)
            self.assertEqual(verified.obj_summary(arm).vertex_count, 3)
            self.assertEqual(list(verified.weighted_vertices(arm)), [])
            for part in (base, arm):
                self.assertEqual([path.name for path in verified.obj_path(part).parent.iterdir()], ["part.obj"])
        self.assertEqual(list(self.scratch.iterdir()), [])
        verified.close()

    def test_weighted_vertices_are_streamed_from_the_snapshot(self):
        data = b"v 0 0 0\nv 4 0 0 2\nv 0 1 0\nf 1 2 3\n"
        directory = self.write(record=self.with_arm(data), arm=data)
        with bundle.inspect_bundle(directory / "manifest.json") as verified:
            self.assertEqual(list(verified.weighted_vertices(verified.part_set.parts[1])), [(1, (2, 0, 0))])

    def test_abandoned_inspection_releases_files_and_scratch(self):
        directory = self.write()
        steps = bundle.inspect_bundle_steps(directory / "manifest.json")
        total = 0
        with self.assertRaises(StopIteration) as finished:
            while True:
                next(steps)
                total += 1
        finished.exception.value.close()
        self.assertGreater(total, 3)
        for count in range(1, total):
            with self.subTest(count=count):
                steps = bundle.inspect_bundle_steps(directory / "manifest.json")
                for _ in range(count):
                    next(steps)
                steps.close()
                self.assertEqual(list(self.scratch.iterdir()), [])
        directory.rename(self.root / "moved")

    def test_unreferenced_optional_file_may_be_absent(self):
        record = document()
        record["files"].append(artifact(EXTRA_ID, "preview.png", b"x", role="preview", format="png", mandatory=False))
        bundle.inspect_bundle(self.write(record=record) / "manifest.json").close()


class RejectionTests(BundleCase):
    def test_integrity(self):
        cases = {
            "missing": (None, IssueKind.MISSING),
            "truncated": (ARM_OBJ[:-1], IssueKind.DAMAGED),
            "extended": (ARM_OBJ + b"\n", IssueKind.DAMAGED),
            "same length": (ARM_OBJ.replace(b"v 1", b"v 2"), IssueKind.DAMAGED),
        }
        for name, (data, kind) in cases.items():
            with self.subTest(name=name):
                self.assert_rejected(self.write(name, arm=data) / "manifest.json", kind, "arm.obj")

    def test_manifest_selection(self):
        directory = self.write()
        (directory / "other.json").write_bytes(encode(document()))
        self.assert_rejected(directory / "other.json", IssueKind.UNSUPPORTED)
        (directory / "manifest.json").unlink()
        self.assert_rejected(directory / "manifest.json", IssueKind.MISSING, "manifest.json")
        self.assert_rejected(self.root / "absent" / "manifest.json", IssueKind.MISSING)
        (directory / "manifest.json").write_bytes(encode(document()) + b" " * 262_144)
        self.assert_rejected(directory / "manifest.json", IssueKind.UNSUPPORTED)

    def test_empty_manifest_is_rejected(self):
        directory = self.write(record={})
        self.assert_rejected(directory / "manifest.json", IssueKind.DAMAGED, "required_features")

    def test_matching_digest_does_not_excuse_unusable_geometry(self):
        for name, data, kind in (
            ("no faces", b"v 0 0 0\nv 1 0 0\nv 0 1 0\n", IssueKind.DAMAGED),
            ("material", b"mtllib ../x.mtl\n" + ARM_OBJ, IssueKind.UNSUPPORTED),
        ):
            with self.subTest(name=name):
                directory = self.write(name, self.with_arm(data), data)
                self.assert_rejected(directory / "manifest.json", kind, "arm.obj")

    def test_placement_must_fit_blender_storage(self):
        large = b"v 0 0 0\nv 3e38 0 0\nv 0 1 0\nf 1 2 3\n"
        for name, index, value, data in (("translation", 12, 1e39, ARM_OBJ), ("scaled vertex", 0, 2, large)):
            with self.subTest(name=name):
                record = self.with_arm(data)
                record["components"][0]["local_transform"] = list(IDENTITY)
                record["components"][0]["local_transform"][index] = value
                directory = self.write(name, record, data)
                self.assert_rejected(directory / "manifest.json", IssueKind.UNSUPPORTED, "arm")

    def test_scratch_shortage_and_write_failure(self):
        directory = self.write()
        usage = shutil.disk_usage(self.root)._replace(free=len(BASE_OBJ))
        with mock.patch.object(bundle.shutil, "disk_usage", return_value=usage):
            self.assertEqual(self.assert_rejected(directory / "manifest.json", IssueKind.UNSUPPORTED).stage, "scratch")

        stream = mock.MagicMock()
        stream.__exit__.return_value = False
        stream.write.side_effect = OSError(28, "No space left on device")
        with mock.patch.object(bundle, "open", return_value=stream, create=True):
            self.assertEqual(self.assert_rejected(directory / "manifest.json", IssueKind.UNSUPPORTED).stage, "scratch")


class HeldScratchTests(BundleCase):
    """Another program, such as a virus scanner, can briefly hold or remove a private copy."""

    def blocked_removal(self):
        return mock.patch.object(bundle.shutil, "rmtree", side_effect=PermissionError(13, "held"))

    def test_blocked_removal_keeps_the_real_cause_and_is_retried(self):
        data = ARM_OBJ.replace(b"f", b"l")
        directory = self.write(record=self.with_arm(data), arm=data)
        with self.blocked_removal(), self.assertRaises(ImportIssue) as caught:
            bundle.inspect_bundle(directory / "manifest.json")
        self.assertEqual(caught.exception.subject, "arm.obj")
        self.assertEqual(len(list(self.scratch.iterdir())), 1)
        bundle.remove_scratch()
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_blocked_close_does_not_raise_and_is_retried_by_the_next_inspection(self):
        directory = self.write()
        verified = bundle.inspect_bundle(directory / "manifest.json")
        steps = bundle.inspect_bundle_steps(directory / "manifest.json")
        next(steps)
        with self.blocked_removal():
            verified.close()
            steps.close()
        self.assertEqual(len(list(self.scratch.iterdir())), 2)
        bundle.inspect_bundle(directory / "manifest.json").close()
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_lost_private_copy_is_a_scratch_issue(self):
        data = b"v 0 0 0\nv 4 0 0 2\nv 0 1 0\nf 1 2 3\n"
        directory = self.write(record=self.with_arm(data), arm=data)
        with mock.patch.object(bundle, "scan_steps", side_effect=FileNotFoundError(2, "gone", str(self.root))):
            self.assertEqual(self.assert_rejected(directory / "manifest.json", IssueKind.UNSUPPORTED).stage, "scratch")
        with bundle.inspect_bundle(directory / "manifest.json") as verified:
            arm = verified.part_set.parts[1]
            with (
                mock.patch.object(bundle, "scan_steps", side_effect=FileNotFoundError(2, "gone", str(self.root))),
                self.assertRaises(ImportIssue) as caught,
            ):
                list(verified.weighted_vertices(arm))
        self.assertEqual(caught.exception.stage, "scratch")


class ConfinementTests(BundleCase):
    def replace_arm(self, make):
        directory = self.write(arm=None)
        outside = self.root / "outside.obj"
        outside.write_bytes(ARM_OBJ)
        try:
            make(outside, directory / "arm.obj")
        except OSError as error:
            self.skipTest(f"This host cannot create the redirect: {error}")
        self.assert_rejected(directory / "manifest.json", IssueKind.UNSAFE, "arm.obj")

    def test_symbolic_link_with_matching_content(self):
        self.replace_arm(lambda outside, link: link.symlink_to(outside))

    def test_hard_link_with_matching_content(self):
        self.replace_arm(lambda outside, link: os.link(outside, link))

    def test_directory_in_place_of_a_file(self):
        self.replace_arm(lambda outside, link: link.mkdir())

    @unittest.skipUnless(os.name == "nt", "Windows reparse points")
    def test_junctions(self):
        import _winapi

        self.replace_arm(lambda outside, link: _winapi.CreateJunction(str(self.scratch), str(link)))
        _winapi.CreateJunction(str(self.write("real")), str(self.root / "redirected"))
        self.assert_rejected(self.root / "redirected" / "manifest.json", IssueKind.UNSAFE)

    @unittest.skipUnless(os.name == "nt", "Windows paths and sharing")
    def test_windows_remote_paths_and_open_writers(self):
        directory = self.write()
        for path in (r"\\localhost\share\manifest.json", r"\\?\C:\x\manifest.json", r"\\.\C:\manifest.json"):
            with self.subTest(path=path):
                self.assert_rejected(Path(path), IssueKind.UNSUPPORTED)
        with mock.patch.object(bundle, "_drive_type", return_value=4):
            self.assert_rejected(directory / "manifest.json", IssueKind.UNSUPPORTED)
        with open(directory / "arm.obj", "ab"):
            self.assert_rejected(directory / "manifest.json", IssueKind.DAMAGED, "arm.obj")

    @unittest.skipIf(os.name == "nt", "POSIX special files")
    def test_fifo_is_rejected_without_blocking(self):
        self.replace_arm(lambda outside, link: os.mkfifo(link))

    def test_plain_python_import_is_lazy_and_blender_free(self):
        self.assertTrue(callable(dissect3d.register))
        self.assertTrue(callable(dissect3d.unregister))
        self.assertNotIn("bpy", sys.modules)
        self.assertNotIn("mathutils", sys.modules)
        self.assertNotIn("dissect3d.blender.scene", sys.modules)
        self.assertNotIn("dissect3d.blender.saved_result_ui", sys.modules)

    def test_single_mesh_glb_and_rp_0_1_capture_and_cleanup(self):
        glb_bytes = make_glb()
        glb_dir = self.root / "glb_bundle"
        glb_dir.mkdir()
        (glb_dir / "manifest.json").write_bytes(encode(single_mesh_document(glb_bytes, whole_mesh=True)))
        (glb_dir / "mesh.glb").write_bytes(glb_bytes)

        with bundle.inspect_bundle(glb_dir / "manifest.json") as verified:
            part = verified.part_set.parts[0]
            staged = verified.artifact_path(part)
            self.assertIsInstance(verified.artifact_summary(part), GlbSummary)
            (glb_dir / "mesh.glb").write_bytes(b"replaced after verification")
            self.assertEqual(staged.read_bytes(), glb_bytes)
            with self.assertRaises(ImportIssue) as err:
                verified.obj_path(part)
            self.assertEqual(err.exception.kind, IssueKind.UNSUPPORTED)
        self.assertFalse(staged.exists())

        rp_dir = self.root / "rp_bundle"
        rp_dir.mkdir()
        (rp_dir / "manifest.json").write_bytes(encode(single_mesh_document(TETRAHEDRON_OBJ, whole_mesh=False)))
        (rp_dir / "mesh.obj").write_bytes(TETRAHEDRON_OBJ)
        with bundle.inspect_bundle(rp_dir / "manifest.json") as verified:
            part = verified.part_set.parts[0]
            staged = verified.artifact_path(part)
            self.assertIsInstance(verified.artifact_summary(part), ObjSummary)
            self.assertEqual(staged.read_bytes(), TETRAHEDRON_OBJ)
        self.assertFalse(staged.exists())

    def test_part_set_zero_area_warning_deduplicated_and_weighted_rescan(self):
        mixed_weighted = b"v 0 0 0 2\nv 2 0 0 2\nv 0 2 0 2\nv 0 0 0 2\nf 1 4 2\nf 1 2 3\n"
        record = self.with_arm(mixed_weighted)
        record["validation"]["findings"] = [
            {"severity": "warning", "code": "zero_area_faces_preserved", "component_id": "arm", "part_index": 0}
        ]
        directory = self.write("mixed_weighted", record=record, arm=mixed_weighted)
        with bundle.inspect_bundle(directory / "manifest.json") as verified:
            self.assertEqual(verified.warnings.count("zero_area_faces_preserved (arm)"), 1)
            arm = verified.part_set.parts[1]
            self.assertEqual(len(list(verified.weighted_vertices(arm))), 4)


if __name__ == "__main__":
    unittest.main()
