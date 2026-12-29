# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check helper messages, nonblocking pipes, and cleanup on disconnect."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import extension_path  # noqa: F401

from dissect3d.blender.bridge import Bridge
from dissect3d.core import helper
from dissect3d.core.connection import EndpointProfile, active_slot, new_connection_slot

_SECRET = "a" * 64
_INSTALLATION = "ins_" + "1" * 32
_INSTANCE = "eng_" + "2" * 32
_CLIENT = "cli_" + "3" * 32
_ANCHOR_SHA = "4" * 64


class _FakeClient:
    def __init__(self) -> None:
        self.installation_id = _INSTALLATION
        self.instance_id = _INSTANCE
        self.client_id = _CLIENT
        self.trust_anchor_sha256 = _ANCHOR_SHA
        self.authorization = f"Bearer {_CLIENT}.{_SECRET}"

    def info(self, timeout=None):
        return {
            "api_version": "1.0",
            "engine_version": "0.1.0",
            "cli_version": "0.1.0",
            "installation_id": _INSTALLATION,
            "instance_id": _INSTANCE,
            "granted_operations": ["discovery.read", "jobs.show"],
            "has_active_jobs": False,
            "update_status": {"check_state": "up_to_date"},
            "discovery": {"version": "1.0", "operations": ["models.list"]},
            "secret_hex": _SECRET,
        }


class HelperDispatchTests(unittest.TestCase):
    def test_allowlist_rejects_unknown_operation(self) -> None:
        session = helper.HelperSession()
        resp = helper.handle_frame(session, {"id": 1, "op": "exec_shell", "params": {}})
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["error"]["category"], "invalid_request")

    def test_connect_returns_sanitized_status_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            (root / "bin").mkdir(parents=True)
            suffix = ".exe" if sys.platform == "win32" else ""
            (root / "bin" / f"dissect3d{suffix}").write_bytes(b"cli")
            (root / "bin" / f"dissect3d-engine{suffix}").write_bytes(b"engine")
            storage = Path(tmp) / "storage"
            data_root = Path(tmp) / "data"

            fake_client = _FakeClient()
            session = helper.HelperSession()
            with mock.patch.object(helper, "connect", return_value=fake_client):
                resp = helper.handle_frame(
                    session,
                    {
                        "id": 7,
                        "op": "connect",
                        "params": {
                            "root": str(root),
                            "data_root": str(data_root),
                            "storage": str(storage),
                            "online": False,
                            "enroll": True,
                        },
                    },
                )

            self.assertTrue(resp["ok"])
            self.assertEqual(resp["id"], 7)
            data = resp["data"]
            self.assertTrue(data["connected"])
            self.assertEqual(data["installation_id"], _INSTALLATION)
            self.assertEqual(data["instance_id"], _INSTANCE)
            self.assertEqual(data["client_id"], _CLIENT)
            self.assertEqual(data["trust_anchor_sha256"], _ANCHOR_SHA)
            self.assertEqual(data["engine_version"], "0.1.0")
            self.assertEqual(data["has_active_jobs"], False)
            self.assertEqual(data["update_status"], {"check_state": "up_to_date"})

            serialized = json.dumps(resp)
            for forbidden in (_SECRET, "Bearer ", "secret_hex", "trust_anchor_der", "authorization"):
                self.assertNotIn(forbidden, serialized)

    def test_connected_session_keeps_its_slot_when_another_blender_changes_the_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = EndpointProfile(root, root / "data", root / "storage")
            original = active_slot(profile)
            session = helper.HelperSession()
            with (
                mock.patch.object(helper, "_build_profile", return_value=profile),
                mock.patch.object(helper, "connect", return_value=_FakeClient()),
            ):
                helper.dispatch("connect", {}, session=session)
            new = new_connection_slot(profile)
            self.assertNotEqual(original, new)
            with mock.patch.object(helper, "recent", return_value=[]) as recent:
                helper.dispatch("recent_jobs", {}, session=session)
                recent.assert_called_once_with(original)

    def test_new_connection_allocates_fresh_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "install"
            (root / "bin").mkdir(parents=True)
            suffix = ".exe" if sys.platform == "win32" else ""
            (root / "bin" / f"dissect3d{suffix}").write_bytes(b"cli")
            (root / "bin" / f"dissect3d-engine{suffix}").write_bytes(b"engine")
            storage = Path(tmp) / "storage"
            data_root = Path(tmp) / "data"

            fake_client = _FakeClient()
            session = helper.HelperSession()
            with (
                mock.patch.object(helper, "new_connection_slot", wraps=new_connection_slot) as mock_slot,
                mock.patch.object(helper, "connect", return_value=fake_client),
            ):
                resp = helper.handle_frame(
                    session,
                    {
                        "id": 9,
                        "op": "new_connection",
                        "params": {
                            "root": str(root),
                            "data_root": str(data_root),
                            "storage": str(storage),
                            "online": False,
                        },
                    },
                )
            self.assertTrue(resp["ok"])
            mock_slot.assert_called_once()
            profile_arg = mock_slot.call_args[0][0]
            self.assertIsInstance(profile_arg, EndpointProfile)

    def test_helper_launches_isolated_and_imports_no_bpy(self) -> None:
        helper_path = Path(helper.__file__).resolve()
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", str(helper_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=tempfile.gettempdir(),
        )
        self.addCleanup(proc.__exit__, None, None, None)
        try:
            assert proc.stdin is not None and proc.stdout is not None
            req = json.dumps({"id": 1, "op": "unknown_op", "params": {}}).encode("utf-8") + b"\n"
            proc.stdin.write(req)
            proc.stdin.flush()
            line = proc.stdout.readline()
            resp = json.loads(line.decode("utf-8"))
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["id"], 1)
            proc.stdin.close()
            rc = proc.wait(timeout=3.0)
            self.assertEqual(rc, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


class BridgeNonblockingTests(unittest.TestCase):
    def test_one_persistent_timer_with_stable_identity(self) -> None:
        bridge = Bridge()
        with mock.patch("dissect3d.blender.bridge.bpy") as bpy:
            timers = bpy.app.timers
            registered = {}
            timers.is_registered.side_effect = lambda fn: id(fn) in registered
            timers.register.side_effect = lambda fn, **kw: registered.update({id(fn): kw})
            timers.unregister.side_effect = lambda fn: registered.pop(id(fn))
            bridge._ensure_timer()
            bridge.on_load_pre()
            bridge._ensure_timer()
            timers.register.assert_called_once()
            self.assertTrue(registered[id(bridge._timer_callback)]["persistent"])
            bridge.close()
            self.assertFalse(registered)

    def test_fragmented_stdout_and_coalesced_polls_zero_threads(self) -> None:
        script = (
            "import json, sys, time\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    resp = {'id': req['id'], 'ok': True, 'data': {'op': req['op'], 'echo': req['params']}}\n"
            "    payload = json.dumps(resp) + '\\n'\n"
            "    mid = len(payload) // 2\n"
            "    sys.stdout.write(payload[:mid]); sys.stdout.flush()\n"
            "    time.sleep(0.02)\n"
            "    sys.stdout.write(payload[mid:]); sys.stdout.flush()\n"
        )
        results: list[dict] = []
        threads_before = threading.active_count()
        bridge = Bridge(
            command_factory=lambda: [sys.executable, "-u", "-c", script],
            on_response=lambda req_id, op, ok, data: results.append({"id": req_id, "op": op, "ok": ok, "data": data}),
        )
        try:
            id1 = bridge.request("connect", marker="first")
            id2 = bridge.request("status", coalesce=True, seq=1)
            id3 = bridge.request("status", coalesce=True, seq=2)
            self.assertEqual(id2, id3)

            deadline = time.monotonic() + 5.0
            while len(results) < 2 and time.monotonic() < deadline:
                bridge.tick()
                time.sleep(0.005)

            self.assertEqual(threading.active_count(), threads_before)
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0]["id"], id1)
            self.assertEqual(results[1]["id"], id2)
            self.assertEqual(results[1]["data"]["echo"]["seq"], 2)
        finally:
            proc = bridge._proc
            bridge.close()
            if proc is not None:
                proc.wait(timeout=2.0)

    def test_close_terminates_stalled_child_promptly(self) -> None:
        helper_path = Path(helper.__file__).resolve()
        # The child must stay alive until Blender closes the input pipe.
        stalled_script = (
            "import os, sys, threading, time\n"
            "def watch():\n"
            "    sys.stdin.buffer.read()\n"
            "    os._exit(0)\n"
            "t = threading.Thread(target=watch, daemon=True)\n"
            "t.start()\n"
            "time.sleep(30)\n"
        )
        bridge = Bridge(command_factory=lambda: [sys.executable, "-u", "-c", stalled_script])
        req_id = bridge.request("connect")
        self.assertGreater(req_id, 0)
        bridge.tick()
        proc = bridge._proc
        self.assertIsNotNone(proc)
        t0 = time.monotonic()
        bridge.close()
        rc = proc.wait(timeout=2.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 2.0)
        self.assertIsNone(bridge._proc)

        # The packaged helper must also exit on EOF.
        real_proc = subprocess.Popen(
            [sys.executable, "-I", "-B", str(helper_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(real_proc.__exit__, None, None, None)
        try:
            assert real_proc.stdin is not None
            real_proc.stdin.close()
            self.assertEqual(real_proc.wait(timeout=2.0), 0)
        finally:
            if real_proc.poll() is None:
                real_proc.kill()
                real_proc.wait(timeout=2.0)

    def test_large_backpressure_write_does_not_block(self) -> None:
        script = (
            "import json, sys, time\n"
            "time.sleep(0.05)\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    resp = {'id': req['id'], 'ok': True, 'data': {'size': len(req['params']['pad'])}}\n"
            "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        results: list[dict] = []
        bridge = Bridge(
            command_factory=lambda: [sys.executable, "-u", "-c", script],
            on_response=lambda req_id, op, ok, data: results.append(data),
        )
        try:
            # 120 KiB payload (> 64 KiB Windows pipe buffer)
            bridge.request("connect", pad="x" * 120_000)
            t0 = time.monotonic()
            bridge.tick()
            tick_elapsed = time.monotonic() - t0
            self.assertLess(tick_elapsed, 0.2)

            deadline = time.monotonic() + 5.0
            while not results and time.monotonic() < deadline:
                bridge.tick()
                time.sleep(0.005)
            self.assertEqual(results, [{"size": 120_000}])
        finally:
            proc = bridge._proc
            bridge.close()
            if proc is not None:
                proc.wait(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
