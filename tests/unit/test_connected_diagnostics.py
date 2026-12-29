"""Check which engine details and update notices Blender can display."""

import json
import sys
import unittest

import extension_path  # noqa: F401

from dissect3d.core.diagnostics import (
    DiagnosticInput,
    format_diagnostic_summary,
    should_show_update_hint,
)


class ConnectedDiagnosticSummaryTests(unittest.TestCase):
    def test_connected_fields_are_serialized_when_allowlisted(self):
        info = DiagnosticInput(
            extension_version="0.1.0",
            blender_version="5.0.1",
            blender_build="a3db93c5b259",
            os_name="Windows",
            arch="AMD64",
            capabilities=(
                "offline_saved_result_import",
                "part-set-1.0",
                "whole-mesh-1.0",
                "rp-0.1",
                "job_execution",
                "result_publication",
            ),
            stage="save",
            error_category="rejected",
            profile="result_publication.part-set-1.0",
            result_id="res_" + "1" * 32,
            job_id="job_" + "2" * 32,
            online_access=False,
            engine_version="0.4.2",
            cli_version="0.4.1",
            endpoint_kind="local_managed",
            error_code="invalid_part_count",
            correlation_id="cor_abc123def456",
        )
        raw = format_diagnostic_summary(info)
        data = json.loads(raw)
        self.assertEqual(data["engine_version"], "0.4.2")
        self.assertEqual(data["cli_version"], "0.4.1")
        self.assertEqual(data["endpoint_kind"], "local_managed")
        self.assertEqual(data["error_code"], "invalid_part_count")
        self.assertEqual(data["correlation_id"], "cor_abc123def456")
        self.assertEqual(data["stage"], "save")
        self.assertIn("job_execution", data["capabilities"])
        self.assertNotIn("bpy", sys.modules)

    def test_offline_omits_connected_fields(self):
        info = DiagnosticInput(
            extension_version="0.1.0",
            blender_version="5.0.1",
            blender_build="a3db93c5b259",
            os_name="Windows",
            arch="AMD64",
            capabilities=("offline_saved_result_import",),
            stage="idle",
            online_access=False,
        )
        data = json.loads(format_diagnostic_summary(info))
        for key in ("engine_version", "cli_version", "endpoint_kind", "error_code", "correlation_id"):
            self.assertNotIn(key, data)

    def test_sensitive_canaries_are_redacted_in_connected_fields(self):
        info = DiagnosticInput(
            extension_version="0.1.0",
            blender_version="5.0.1",
            blender_build="a3db93c5b259",
            os_name="Windows",
            arch="AMD64",
            capabilities=("offline_saved_result_import", "C:\\Users\\alice\\secret"),
            stage="execution",
            engine_version="C:/Users/alice/engine.exe",
            cli_version="/home/alice/bin/dissect3d",
            endpoint_kind="https://user:pass@127.0.0.1:8443",
            error_code="Bearer sk-secret-token",
            correlation_id="alice@PrivateScene.blend/123",
        )
        raw = format_diagnostic_summary(info)
        for forbidden in (
            "alice",
            "Users",
            "engine.exe",
            "Bearer",
            "sk-secret-token",
            "PrivateScene",
            "pass",
            "127.0.0.1",
        ):
            self.assertNotIn(forbidden, raw)


class UpdateHintGatingTests(unittest.TestCase):
    def test_update_available_shows_hint(self):
        self.assertTrue(should_show_update_hint({"update_status": {"check_state": "update_available"}}))

    def test_other_states_and_absent_do_not_show_hint(self):
        for info in (
            None,
            {},
            {"update_status": None},
            {"update_status": "update_available"},
            {"update_status": {}},
            {"update_status": {"check_state": "up_to_date"}},
            {"update_status": {"check_state": "disabled_dev"}},
            {"update_status": {"check_state": "error"}},
        ):
            with self.subTest(info=info):
                self.assertFalse(should_show_update_hint(info))


if __name__ == "__main__":
    unittest.main()
