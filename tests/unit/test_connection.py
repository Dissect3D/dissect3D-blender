"""Check connection identity, profile isolation, and operation permissions."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401

from dissect3d.client.upstream import Client, ClientError, Incompatible, TransportError
from dissect3d.core.connection import (
    EndpointProfile,
    active_slot,
    assess,
    connect,
    load_pin,
    new_connection_slot,
    revalidate,
)

_INSTALLATION = "ins_" + "a" * 32
_INSTALLATION_2 = "ins_" + "f" * 32
_INSTANCE = "eng_" + "b" * 32
_INSTANCE_2 = "eng_" + "e" * 32
_CLIENT = "cli_" + "c" * 32
_CLIENT_2 = "cli_" + "d" * 32
_SECRET = "9" * 64
_ANCHOR = b"test-ca-der-bytes"
_ANCHOR_SHA256 = hashlib.sha256(_ANCHOR).hexdigest()
_ANCHOR_2 = b"other-ca-der-bytes"
_ANCHOR_2_SHA256 = hashlib.sha256(_ANCHOR_2).hexdigest()


def _make_install(root: Path) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".exe" if sys.platform == "win32" else ""
    (bin_dir / f"dissect3d{suffix}").write_bytes(b"cli")
    (bin_dir / f"dissect3d-engine{suffix}").write_bytes(b"engine")
    return root


def _handoff_bytes(
    *,
    installation_id: str = _INSTALLATION,
    instance_id: str = _INSTANCE,
    client_id: str = _CLIENT,
    anchor: bytes = _ANCHOR,
    port: int = 41234,
    secret_hex: str = _SECRET,
) -> bytes:
    payload = {
        "connection_version": "1.0",
        "base_url": f"https://127.0.0.1:{port}",
        "installation_id": installation_id,
        "instance_id": instance_id,
        "client_id": client_id,
        "trust_anchor_der": list(anchor),
        "trust_anchor_sha256": list(hashlib.sha256(anchor).digest()),
        "secret_hex": secret_hex,
    }
    return json.dumps(payload).encode("utf-8")


def _full_info(
    *,
    installation_id: str = _INSTALLATION,
    instance_id: str = _INSTANCE,
    granted: list[str] | None = None,
    required_features: list[str] | None = None,
    api_version: str = "1.0",
    discovery_grant: str = "discovery.read",
    dispatch_enabled: bool = True,
) -> dict:
    if granted is None:
        granted = [
            "discovery.read",
            "inputs.create",
            "jobs.create",
            "jobs.show",
            "jobs.cancel",
            "jobs.retry",
            "results.manifest",
            "artifacts.read",
            "engine.shutdown",
        ]
    return {
        "api_version": api_version,
        "installation_id": installation_id,
        "instance_id": instance_id,
        "required_features": [] if required_features is None else required_features,
        "granted_operations": granted,
        "discovery": {
            "version": "1.0",
            "operations": ["models.list", "models.show", "runtimes.list", "runtimes.show", "tasks.list", "tasks.show"],
            "authorization_grant": discovery_grant,
            "required_features": [],
        },
        "job_execution": {
            "contract_version": "we-0.1",
            "operations": ["inputs.create", "jobs.create", "jobs.show", "jobs.cancel", "jobs.retry"],
            "dispatch_enabled": dispatch_enabled,
            "required_features": ["job_execution.we-0.1"],
        },
        "submission": {
            "version": "1.0",
            "dispatch_enabled": dispatch_enabled,
            "limits": {"input_bytes": 10_000_000},
        },
        "result_publication": {
            "contract_version": "rp-0.1",
            "operations": ["results.manifest", "artifacts.read"],
            "required_features": ["result_publication.rp-0.1"],
        },
    }


class PinnedClientTests(unittest.TestCase):
    def test_expected_pin_mismatch_fails_before_any_authenticated_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "dissect3d"
            config = Path(tmp) / "config.json"
            cases = [
                ("installation_id", (_INSTALLATION_2, _ANCHOR_SHA256, _CLIENT)),
                ("trust_anchor_sha256", (_INSTALLATION, _ANCHOR_2_SHA256, _CLIENT)),
                ("client_id", (_INSTALLATION, _ANCHOR_SHA256, _CLIENT_2)),
            ]
            for label, expected in cases:
                with (
                    self.subTest(mismatch=label),
                    mock.patch(
                        "dissect3d.client.upstream.subprocess.run",
                        return_value=subprocess.CompletedProcess([], 0, stdout=_handoff_bytes()),
                    ),
                    mock.patch("dissect3d.client.upstream.ssl.SSLContext"),
                    mock.patch("dissect3d.client.upstream.http.client.HTTPSConnection") as https_conn,
                ):
                    with self.assertRaises(Incompatible) as caught:
                        Client(cli, config, expected=expected)
                    https_conn.assert_not_called()
                    self.assertNotIn(_SECRET, str(caught.exception))

    def test_expected_pin_accepts_uppercase_hex_and_sets_offline_env_without_mutating_os_environ(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "dissect3d"
            config = Path(tmp) / "config.json"
            seen_envs: list[dict[str, str]] = []

            def fake_run(cmd, *, env, **_kwargs):
                seen_envs.append(dict(env))
                return subprocess.CompletedProcess(cmd, 0, stdout=_handoff_bytes())

            auth_status = {
                "api_version": "1.0",
                "active": True,
                "installation_id": _INSTALLATION,
                "instance_id": _INSTANCE,
                "client_id": _CLIENT,
            }
            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch("dissect3d.client.upstream.subprocess.run", side_effect=fake_run),
                mock.patch("dissect3d.client.upstream.ssl.SSLContext"),
                mock.patch.object(Client, "info", return_value=_full_info()),
                mock.patch.object(Client, "_json", return_value=auth_status),
            ):
                os.environ.pop("DISSECT3D_NO_UPDATE_CHECK", None)
                client = Client(
                    cli,
                    config,
                    expected=(_INSTALLATION, _ANCHOR_SHA256.upper(), _CLIENT),
                    online=False,
                )
                self.assertEqual(client.installation_id, _INSTALLATION)
                self.assertEqual(client.client_id, _CLIENT)
                self.assertEqual(client.trust_anchor_sha256, _ANCHOR_SHA256)
                self.assertEqual(seen_envs[0].get("DISSECT3D_NO_UPDATE_CHECK"), "1")
                self.assertNotIn("DISSECT3D_NO_UPDATE_CHECK", os.environ)
                self.assertNotIn(_SECRET, repr(client._connection))


class ConnectionSlotTests(unittest.TestCase):
    def test_no_bpy_imports_in_core_connection_or_client_upstream(self):
        for mod_name in ("dissect3d.core.connection", "dissect3d.client.upstream"):
            mod = __import__(mod_name, fromlist=["*"])
            source = Path(mod.__file__).read_text(encoding="utf-8")
            self.assertNotIn("import bpy", source)
            self.assertNotIn("from bpy", source)

    def test_enroll_persists_pin_and_resumes_interrupted_setup_in_same_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_install(Path(tmp) / "install")
            storage = Path(tmp) / "storage"
            data_root = Path(tmp) / "data"
            profile = EndpointProfile(root=root, data_root=data_root, storage=storage)

            cli_calls: list[tuple[str, ...]] = []

            def fake_run_cli(_cli, config, args, *, online, **_kwargs):
                cli_calls.append(args)
                self.assertFalse(online)
                self.assertNotIn("owner.read", " ".join(args))
                config.parent.mkdir(parents=True, exist_ok=True)
                config.write_text('{"enrolled": true}', encoding="utf-8")
                return {"ok": True}

            # Simulate interrupted setup: config exists without pin.json on first slot
            slot = active_slot(profile)
            (slot / "config.json").write_text('{"partial": true}', encoding="utf-8")

            with (
                mock.patch("dissect3d.core.connection.run_cli", side_effect=fake_run_cli),
                mock.patch("dissect3d.core.connection.configure_profile") as cfg_prof,
                mock.patch(
                    "dissect3d.core.connection.Client",
                    side_effect=[
                        ClientError("not enrolled yet"),
                        mock.MagicMock(
                            installation_id=_INSTALLATION,
                            trust_anchor_sha256=_ANCHOR_SHA256,
                            client_id=_CLIENT,
                        ),
                    ],
                ),
            ):
                client = connect(profile, online=False, enroll=True)

            self.assertEqual(client.client_id, _CLIENT)
            cfg_prof.assert_called_once()
            self.assertIn(("auth", "setup", "--execution-access"), cli_calls)
            self.assertEqual(active_slot(profile), slot)
            self.assertEqual(load_pin(slot), (_INSTALLATION, _ANCHOR_SHA256, _CLIENT))

    def test_same_pin_restart_succeeds_and_changed_pin_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_install(Path(tmp) / "install")
            storage = Path(tmp) / "storage"
            data_root = Path(tmp) / "data"
            profile = EndpointProfile(root=root, data_root=data_root, storage=storage)

            slot = active_slot(profile)
            (slot / "config.json").write_text('{"enrolled": true}', encoding="utf-8")

            # Initial connect
            auth_ok = {
                "api_version": "1.0",
                "active": True,
                "installation_id": _INSTALLATION,
                "instance_id": _INSTANCE,
                "client_id": _CLIENT,
            }
            with (
                mock.patch(
                    "dissect3d.client.upstream.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=_handoff_bytes(port=40001)),
                ),
                mock.patch("dissect3d.client.upstream.ssl.SSLContext"),
                mock.patch.object(Client, "info", return_value=_full_info(instance_id=_INSTANCE)),
                mock.patch.object(Client, "_json", return_value=auth_ok),
            ):
                client = connect(profile, online=False, enroll=False)

            self.assertEqual(load_pin(slot), (_INSTALLATION, _ANCHOR_SHA256, _CLIENT))

            # Same-pin restart (different port & instance_id) via revalidate
            auth_restarted = {**auth_ok, "instance_id": _INSTANCE_2}
            with (
                mock.patch.object(
                    client, "info", side_effect=[TransportError("idle drop"), _full_info(instance_id=_INSTANCE_2)]
                ),
                mock.patch(
                    "dissect3d.client.upstream.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        [], 0, stdout=_handoff_bytes(instance_id=_INSTANCE_2, port=40002)
                    ),
                ),
                mock.patch("dissect3d.client.upstream.ssl.SSLContext"),
                mock.patch.object(client, "_json", return_value=auth_restarted),
            ):
                info = revalidate(client)
                self.assertEqual(info["instance_id"], _INSTANCE_2)

            # Changed pin on restart fails closed with zero authenticated HTTP calls
            with (
                mock.patch(
                    "dissect3d.client.upstream.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        [], 0, stdout=_handoff_bytes(anchor=_ANCHOR_2, port=40003)
                    ),
                ),
                mock.patch("dissect3d.client.upstream.ssl.SSLContext"),
                mock.patch("dissect3d.client.upstream.http.client.HTTPSConnection") as https_conn,
            ):
                with self.assertRaises(Incompatible):
                    connect(profile, online=False, enroll=False)
                https_conn.assert_not_called()

    def test_explicit_new_connection_slot_isolates_and_preserves_prior_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_install(Path(tmp) / "install")
            profile = EndpointProfile(root=root, data_root=Path(tmp) / "data", storage=Path(tmp) / "storage")

            slot1 = active_slot(profile)
            (slot1 / "recent_jobs.json").write_text('["job_111"]', encoding="utf-8")
            (slot1 / "pin.json").write_text(
                json.dumps(
                    {
                        "installation_id": _INSTALLATION,
                        "trust_anchor_sha256": _ANCHOR_SHA256,
                        "client_id": _CLIENT,
                    }
                ),
                encoding="utf-8",
            )

            slot2 = new_connection_slot(profile)
            self.assertNotEqual(slot1, slot2)
            self.assertEqual(active_slot(profile), slot2)
            self.assertIsNone(load_pin(slot2))
            self.assertFalse((slot2 / "recent_jobs.json").exists())
            self.assertEqual(load_pin(slot1), (_INSTALLATION, _ANCHOR_SHA256, _CLIENT))
            self.assertEqual((slot1 / "recent_jobs.json").read_text(encoding="utf-8"), '["job_111"]')


class AssessTests(unittest.TestCase):
    def test_ready_needs_access_and_unsupported_including_discovery_grant(self):
        info = _full_info(granted=["jobs.show", "jobs.create"])
        self.assertEqual(assess(info, "jobs.create"), "ready")
        self.assertEqual(assess(info, "jobs.cancel"), "needs_access")
        self.assertEqual(assess(info, "models.list"), "needs_access")
        self.assertEqual(assess(info, "models.prepare"), "unsupported")
        self.assertEqual(assess(info, "owner.read"), "unsupported")
        self.assertEqual(assess(info, "owner_recovery"), "unsupported")

        info_with_discovery = _full_info(granted=["discovery.read"], discovery_grant="discovery.read")
        self.assertEqual(assess(info_with_discovery, "models.list"), "ready")

        # API version or required_features incompatibility
        self.assertEqual(assess(_full_info(api_version="2.0"), "jobs.create"), "unsupported")
        self.assertEqual(assess(_full_info(required_features=["unknown.feat"]), "jobs.create"), "unsupported")

        # auth_status active=False requires access
        self.assertEqual(assess(info, "jobs.create", {"active": False}), "needs_access")


if __name__ == "__main__":
    unittest.main()
