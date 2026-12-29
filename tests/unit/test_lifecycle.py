# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check when Blender may start or stop the local engine."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401

from dissect3d.client import bootstrap
from dissect3d.client.upstream import ApiError, Client, Incompatible, TransportError, UncertainRequest
from dissect3d.core import connection, helper


class _FakeClient:
    """Minimal in-memory Client double for lifecycle unit tests."""

    def __init__(
        self,
        *,
        instance_id: str = "eng_" + "a" * 32,
        installation_id: str = "ins_" + "b" * 32,
        client_id: str = "cli_" + "c" * 32,
        info_result: dict | Exception | None = None,
        auth_status_result: dict | Exception | None = None,
        shutdown_result: dict | Exception | None = None,
        operation_result: dict | Exception | None = None,
    ) -> None:
        self.instance_id = instance_id
        self.installation_id = installation_id
        self.client_id = client_id
        self._info_result = info_result
        self._auth_status_result = auth_status_result
        self._shutdown_result = shutdown_result
        self._operation_result = operation_result
        self.shutdown_calls: list[dict] = []
        self.operation_calls: list[str] = []
        self.info_calls = 0
        self.auth_status_calls = 0

    def info(self, *, timeout=None):
        self.info_calls += 1
        if isinstance(self._info_result, Exception):
            raise self._info_result
        return self._info_result

    def auth_status(self, *, timeout=None):
        self.auth_status_calls += 1
        if isinstance(self._auth_status_result, Exception):
            raise self._auth_status_result
        return self._auth_status_result

    def shutdown(self, instance_id: str, *, key: str | None = None, check_info: bool = True, granted_operations=None):
        self.shutdown_calls.append(
            {
                "instance_id": instance_id,
                "key": key,
                "check_info": check_info,
                "granted_operations": granted_operations,
            }
        )
        if isinstance(self._shutdown_result, Exception):
            raise self._shutdown_result
        return self._shutdown_result

    def operation(self, operation_id: str, *, timeout=None):
        self.operation_calls.append(operation_id)
        if isinstance(self._operation_result, Exception):
            raise self._operation_result
        return self._operation_result


class TestShutdownRequest(unittest.TestCase):
    def test_shutdown_verifies_grant_and_sends_exact_body(self):
        client = object.__new__(Client)
        client._connection = mock.Mock(
            installation_id="ins_" + "1" * 32,
            instance_id="eng_" + "2" * 32,
            client_id="cli_" + "3" * 32,
        )
        captured: list[tuple[str, bytes, dict]] = []

        def fake_info(*, timeout=None):
            return {
                "api_version": "1.0",
                "installation_id": "ins_" + "1" * 32,
                "instance_id": "eng_" + "2" * 32,
                "required_features": [],
                "granted_operations": ["engine.shutdown"],
            }

        def fake_mutation(path, body, headers, validate):
            captured.append((path, body, headers))
            receipt = {
                "api_version": "1.0",
                "accepted": True,
                "target": {"kind": "engine", "instance_id": "eng_" + "2" * 32},
                "replayed": False,
                "operation_id": "op_" + "4" * 32,
            }
            self.assertTrue(validate(receipt, 201))
            return receipt

        client.info = fake_info
        client._mutation = fake_mutation

        res = client.shutdown("eng_" + "2" * 32, key="k-stop-1")
        self.assertEqual(res["operation_id"], "op_" + "4" * 32)
        self.assertEqual(len(captured), 1)
        path, body, headers = captured[0]
        self.assertEqual(path, "/v1/operations")
        self.assertEqual(headers["Idempotency-Key"], "k-stop-1")
        self.assertEqual(
            json.loads(body),
            {
                "api_version": "1.0",
                "kind": "engine.shutdown",
                "target": {"kind": "engine", "instance_id": "eng_" + "2" * 32},
                "options": {},
                "required_features": [],
            },
        )

    def test_shutdown_requires_grant(self):
        client = object.__new__(Client)
        client._connection = mock.Mock(
            installation_id="ins_" + "1" * 32,
            instance_id="eng_" + "2" * 32,
            client_id="cli_" + "3" * 32,
        )
        client.info = lambda *, timeout=None: {
            "api_version": "1.0",
            "installation_id": "ins_" + "1" * 32,
            "instance_id": "eng_" + "2" * 32,
            "required_features": [],
            "granted_operations": ["discovery.read"],
        }
        with self.assertRaises(ApiError) as ctx:
            client.shutdown("eng_" + "2" * 32, key="k-stop-2")
        self.assertEqual(ctx.exception.status, 403)


class TestStopLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.inst = "ins_" + "b" * 32
        self.eng = "eng_" + "a" * 32
        self.cli = "cli_" + "c" * 32
        self.op_id = "op_" + "d" * 32

    def test_confirmed_idle_proceeds_without_confirmation(self):
        client = _FakeClient(
            info_result={
                "api_version": "1.0",
                "installation_id": self.inst,
                "instance_id": self.eng,
                "required_features": [],
                "granted_operations": ["engine.shutdown"],
                "has_active_jobs": False,
            },
            shutdown_result={
                "api_version": "1.0",
                "accepted": True,
                "operation_id": self.op_id,
            },
            operation_result={"operation_id": self.op_id, "status": "succeeded"},
        )
        res = connection.stop(client, self.eng, confirmed=False)
        self.assertEqual(res["status"], "stop_requested")
        self.assertTrue(res["shutdown_committed"])
        self.assertFalse(res["process_exited"])
        self.assertEqual(len(client.shutdown_calls), 1)
        self.assertEqual(client.operation_calls, [self.op_id])

    def test_active_jobs_warns_then_sends_on_confirm(self):
        client = _FakeClient(
            info_result={
                "api_version": "1.0",
                "installation_id": self.inst,
                "instance_id": self.eng,
                "required_features": [],
                "granted_operations": ["engine.shutdown"],
                "has_active_jobs": True,
            },
            shutdown_result={
                "api_version": "1.0",
                "accepted": True,
                "operation_id": self.op_id,
            },
            operation_result={"operation_id": self.op_id, "status": "running"},
        )
        res = connection.stop(client, self.eng, confirmed=False)
        self.assertEqual(res["status"], "needs_confirmation")
        self.assertEqual(res["reason"], "active_jobs")
        self.assertEqual(res["instance_id"], self.eng)
        self.assertEqual(client.shutdown_calls, [])

        res2 = connection.stop(client, self.eng, confirmed=True)
        self.assertEqual(res2["status"], "stop_requested")
        self.assertFalse(res2["shutdown_committed"])
        self.assertFalse(res2["process_exited"])
        self.assertEqual(len(client.shutdown_calls), 1)

    def test_absent_has_active_jobs_requires_confirmation(self):
        client = _FakeClient(
            info_result={
                "api_version": "1.0",
                "installation_id": self.inst,
                "instance_id": self.eng,
                "required_features": [],
                "granted_operations": ["engine.shutdown"],
            },
        )
        res = connection.stop(client, self.eng, confirmed=False)
        self.assertEqual(res["status"], "needs_confirmation")
        self.assertEqual(res["reason"], "activity_unknown")
        self.assertEqual(client.shutdown_calls, [])

    def test_503_store_unavailable_uses_auth_status_pass(self):
        client = _FakeClient(
            info_result=ApiError(503, "store_unavailable", retryable=True),
            auth_status_result={
                "api_version": "1.0",
                "active": True,
                "installation_id": self.inst,
                "instance_id": self.eng,
                "client_id": self.cli,
                "granted_operations": ["engine.shutdown"],
            },
            shutdown_result={
                "api_version": "1.0",
                "accepted": True,
                "operation_id": self.op_id,
            },
            operation_result={"operation_id": self.op_id, "status": "queued"},
        )
        res = connection.stop(client, self.eng, confirmed=False)
        self.assertEqual(res["status"], "needs_confirmation")
        self.assertEqual(res["reason"], "activity_unknown")
        self.assertEqual(client.auth_status_calls, 1)
        self.assertEqual(client.shutdown_calls, [])

        res2 = connection.stop(client, self.eng, confirmed=True)
        self.assertEqual(res2["status"], "stop_requested")
        self.assertEqual(len(client.shutdown_calls), 1)

    def test_503_with_auth_status_failure_fails_closed(self):
        client = _FakeClient(
            info_result=ApiError(503, "store_unavailable", retryable=True),
            auth_status_result=TransportError("connection reset"),
        )
        res = connection.stop(client, self.eng, confirmed=True)
        self.assertEqual(res["status"], "failed")
        self.assertTrue(res["offer_reconnect"])
        self.assertEqual(client.shutdown_calls, [])

    def test_changed_instance_fails_closed(self):
        client = _FakeClient(
            info_result=Incompatible("Engine identity or required API features changed"),
        )
        res = connection.stop(client, self.eng, confirmed=True)
        self.assertEqual(res["status"], "failed")
        self.assertTrue(res["offer_reconnect"])
        self.assertEqual(client.shutdown_calls, [])

    def test_rejected_stop_reports_failure(self):
        client = _FakeClient(
            info_result={
                "api_version": "1.0",
                "installation_id": self.inst,
                "instance_id": self.eng,
                "required_features": [],
                "granted_operations": ["engine.shutdown"],
                "has_active_jobs": False,
            },
            shutdown_result=ApiError(409, "conflict", retryable=False, correlation_id="corr_" + "1" * 32),
        )
        res = connection.stop(client, self.eng, confirmed=True)
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["reason"], "rejected")
        self.assertFalse(res["shutdown_committed"])
        self.assertFalse(res["process_exited"])

    def test_dropped_connection_returns_stop_unconfirmed(self):
        client = _FakeClient(
            info_result={
                "api_version": "1.0",
                "installation_id": self.inst,
                "instance_id": self.eng,
                "required_features": [],
                "granted_operations": ["engine.shutdown"],
                "has_active_jobs": False,
            },
            shutdown_result=UncertainRequest("dropped"),
        )
        res = connection.stop(client, self.eng, confirmed=True)
        self.assertEqual(res["status"], "stop_unconfirmed")
        self.assertFalse(res["shutdown_committed"])
        self.assertFalse(res["process_exited"])
        self.assertTrue(res["recheck_recommended"])

    def test_dropped_connection_on_operation_poll_returns_stop_unconfirmed(self):
        client = _FakeClient(
            info_result={
                "api_version": "1.0",
                "installation_id": self.inst,
                "instance_id": self.eng,
                "required_features": [],
                "granted_operations": ["engine.shutdown"],
                "has_active_jobs": False,
            },
            shutdown_result={"api_version": "1.0", "accepted": True, "operation_id": self.op_id},
            operation_result=TransportError("eof"),
        )
        res = connection.stop(client, self.eng, confirmed=True)
        self.assertEqual(res["status"], "stop_unconfirmed")
        self.assertFalse(res["shutdown_committed"])
        self.assertFalse(res["process_exited"])
        self.assertTrue(res["recheck_recommended"])

    def test_helper_disables_autoreconnect_on_intentional_stop(self):
        session = helper.HelperSession()
        session.profile = connection.EndpointProfile(
            root=Path("/tmp/install"),
            data_root=Path("/tmp/data"),
            storage=Path("/tmp/storage"),
        )
        session.client = _FakeClient(
            info_result={
                "api_version": "1.0",
                "installation_id": self.inst,
                "instance_id": self.eng,
                "required_features": [],
                "granted_operations": ["engine.shutdown"],
                "has_active_jobs": False,
            },
            shutdown_result={"api_version": "1.0", "accepted": True, "operation_id": self.op_id},
            operation_result={"operation_id": self.op_id, "status": "succeeded"},
        )
        res = helper.dispatch("stop_engine", {"instance_id": self.eng}, session=session)
        self.assertEqual(res["status"], "stop_requested")
        self.assertTrue(session.intentional_stop)

    def test_unrecognized_required_features_fails_closed(self):
        client = _FakeClient(
            info_result={
                "api_version": "1.0",
                "installation_id": self.inst,
                "instance_id": self.eng,
                "required_features": [],
                "operations": {"required_features": ["future.feature"]},
                "granted_operations": ["engine.shutdown"],
                "has_active_jobs": False,
            },
        )
        res = connection.stop(client, self.eng, confirmed=True)
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["reason"], "unsupported")
        self.assertEqual(client.shutdown_calls, [])


class TestStartAndAutoStart(unittest.TestCase):
    def test_should_auto_start_strict_gates(self):
        self.assertTrue(connection.should_auto_start("confirmed_stopped", auto_start_enabled=True))
        self.assertFalse(connection.should_auto_start("confirmed_stopped", auto_start_enabled=False))
        for ambiguous in ("unknown", "unavailable", "exit_3", "timeout", "missing_descriptor", "running"):
            with self.subTest(status=ambiguous):
                self.assertFalse(connection.should_auto_start(ambiguous, auto_start_enabled=True))

    def test_start_invokes_native_engine_start_without_enrollment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            bin_dir = root / "bin"
            bin_dir.mkdir(parents=True)
            cli_name, eng_name = bootstrap._binary_names()
            (bin_dir / cli_name).write_bytes(b"cli")
            (bin_dir / eng_name).write_bytes(b"eng")
            profile = connection.EndpointProfile(
                root=root,
                data_root=Path(tmp) / "data",
                storage=Path(tmp) / "storage",
            )
            calls: list[tuple[tuple[str, ...], dict[str, str]]] = []

            def fake_run(argv, *args, **kwargs):
                calls.append((tuple(argv), dict(kwargs["env"])))
                proc = mock.Mock()
                proc.returncode = 0
                proc.stdout = '{"cli_output_version":"1.0","ok":true,"data":{"started":true}}'
                return proc

            with mock.patch("subprocess.run", side_effect=fake_run):
                res = connection.start(profile, online=False)

            self.assertTrue(res["started"])
            # Starting an engine must not grant Blender access to it.
            subcommands = [c[0][3:5] for c in calls]
            self.assertIn(("engine", "start"), subcommands)
            for sc in subcommands:
                self.assertNotEqual(sc[0], "auth")
            for _, env in calls:
                self.assertEqual(env.get("DISSECT3D_NO_UPDATE_CHECK"), "1")


if __name__ == "__main__":
    unittest.main()
