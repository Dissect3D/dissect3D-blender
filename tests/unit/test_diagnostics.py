"""Pure-Python redacted diagnostic summary tests."""

import json
import sys
import unittest

import part_set_fixture  # noqa: F401  (makes the extension importable)

from dissect3d.core.diagnostics import DiagnosticInput, format_diagnostic_summary


class DiagnosticSummaryTests(unittest.TestCase):
    def test_success_summary_serializes_only_known_safe_fields(self):
        info = DiagnosticInput(
            extension_version="0.1.0",
            blender_version="5.0.1",
            blender_build="a3db93c5b259",
            os_name="Darwin",
            arch="arm64",
            capabilities=("offline_saved_result_import", "part-set-1.0", "whole-mesh-1.0", "rp-0.1"),
            stage="import",
            profile="result_publication.part-set-1.0",
            result_id="res_" + "1" * 32,
            job_id="job_" + "2" * 32,
            attempt_id="att_" + "3" * 32,
            publication_id="pub_" + "4" * 32,
            online_access=False,
        )
        raw = format_diagnostic_summary(info)
        data = json.loads(raw)
        self.assertEqual(
            data,
            {
                "arch": "arm64",
                "attempt_id": "att_" + "3" * 32,
                "blender_build": "a3db93c5b259",
                "blender_version": "5.0.1",
                "capabilities": ["offline_saved_result_import", "part-set-1.0", "whole-mesh-1.0", "rp-0.1"],
                "extension_version": "0.1.0",
                "job_id": "job_" + "2" * 32,
                "online_access": False,
                "os": "Darwin",
                "profile": "result_publication.part-set-1.0",
                "publication_id": "pub_" + "4" * 32,
                "result_id": "res_" + "1" * 32,
                "stage": "import",
                "status": "ok",
            },
        )
        self.assertNotIn("error_category", data)
        self.assertNotIn("bpy", sys.modules)

    def test_rejection_summary_omits_unavailable_fields(self):
        info = DiagnosticInput(
            extension_version="0.1.0",
            blender_version="5.0.1",
            blender_build="a3db93c5b259",
            os_name="Windows",
            arch="AMD64",
            capabilities=("offline_saved_result_import",),
            stage="manifest",
            error_category="damaged",
        )
        data = json.loads(format_diagnostic_summary(info))
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["stage"], "manifest")
        self.assertEqual(data["error_category"], "damaged")
        for omitted in ("profile", "result_id", "job_id", "attempt_id", "publication_id", "online_access"):
            self.assertNotIn(omitted, data)

    def test_sensitive_values_are_never_emitted(self):
        info = DiagnosticInput(
            extension_version="0.1.0",
            blender_version="5.0.1",
            blender_build="a3db93c5b259",
            os_name="Windows",
            arch="AMD64",
            capabilities=("offline_saved_result_import", r"C:\Users\alice\secret\manifest.json"),
            stage="files",
            error_category="missing",
            profile="Bearer sk-secret-token-12345",
            result_id="/Users/alice/PrivateScene.blend",
            job_id="https://user:pass@example.com/image.png",
        )
        raw = format_diagnostic_summary(info)
        for forbidden in (
            "alice",
            "Users",
            "manifest.json",
            "Bearer",
            "sk-secret-token",
            "PrivateScene",
            "example.com",
            "image.png",
            "pass",
        ):
            self.assertNotIn(forbidden, raw)


if __name__ == "__main__":
    unittest.main()
