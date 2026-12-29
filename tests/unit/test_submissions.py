# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check input validation, request persistence, and recovery after a lost reply."""

from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401

from dissect3d.client.upstream import ApiError, Client, Incompatible, TransportError, encode_request
from dissect3d.core import helper, jobs, submissions
from dissect3d.core.connection import EndpointProfile, active_slot

_INS_A = "ins_" + "a" * 32
_CLI_A = "cli_" + "a" * 32
_CLI_B = "cli_" + "b" * 32
_ANCHOR_A = "11" * 32
_JOB_1 = "job_" + "1" * 32
_INP_1 = "inp_" + "2" * 32
_CORR_1 = "corr_" + "3" * 32

_PNG_BINDING = {
    "task_id": "ref.image-to-parts-count@1.0",
    "model_id": "ref.image-part-count@1.0",
    "runtime_id": "test.python-cpu@1.0",
    "variant": "cpu-ref",
    "role": "image",
    "parameters": {"num_parts": 2, "image_preparation": "none"},
}

_GLB_BINDING = {
    "task_id": "dissect3d.mesh.glb-copy@1.0",
    "model_id": "ref.whole-mesh-glb@1.0",
    "runtime_id": "test.python-cpu@1.0",
    "variant": "cpu-ref",
    "role": "mesh",
    "parameters": {},
}


class _FakeConnection:
    def __init__(self, installation_id: str, client_id: str, anchor_hex: str) -> None:
        self.installation_id = installation_id
        self.client_id = client_id
        self.anchor_sha256 = bytes.fromhex(anchor_hex)


class _FakeClient:
    """Minimal in-memory Client double exercising real read_pending/save_submission/resume_submission."""

    def __init__(
        self,
        *,
        installation_id: str = _INS_A,
        client_id: str = _CLI_A,
        anchor_hex: str = _ANCHOR_A,
    ) -> None:
        self._connection = _FakeConnection(installation_id, client_id, anchor_hex)
        self.uploads: list[tuple[bytes, str]] = []
        self.posts: list[tuple[str, bytes]] = []
        self.http_calls: int = 0
        self.submit_side_effect: object = None
        self.next_replayed: bool = False
        self.next_job_id: str = _JOB_1

    @property
    def installation_id(self) -> str:
        return self._connection.installation_id

    @property
    def client_id(self) -> str:
        return self._connection.client_id

    @property
    def trust_anchor_sha256(self) -> str:
        return self._connection.anchor_sha256.hex()

    def discover(self, kind: str, selector: str | None = None, **query: object) -> dict:
        self.http_calls += 1
        envelope = {"api_version": "1.0", "catalog_revision": "test-catalog"}
        rows = ((_PNG_BINDING, "image/png"), (_GLB_BINDING, "model/gltf-binary"))
        if kind == "models" and selector is None:
            return {**envelope, "items": [{"support_ref": binding["model_id"]} for binding, _ in rows]}
        if kind == "runtimes" and selector is None:
            return {**envelope, "items": [{"runtime_ref": _PNG_BINDING["runtime_id"]}]}
        for binding, media_type in rows:
            task_id, version = binding["task_id"].split("@")
            task = {"id": task_id, "version": version}
            model = binding["model_id"]
            if kind == "models" and selector == model:
                variant = {
                    "id": binding["variant"],
                    "runtime_refs": [binding["runtime_id"]],
                    "task_keys": [task],
                }
                return {**envelope, "item": {"support_ref": model, "declaration": {"variants": [variant]}}}
            if kind == "tasks" and selector == task_id and query == {"version": version, "support_ref": model}:
                schema_ref = {"id": f"{task_id}.input", "version": version, "sha256": "a" * 64}
                properties = {binding["role"]: {"x-media-types": [media_type]}}
                document = {"id": schema_ref["id"], "version": version, "schema": {"properties": properties}}
                detail = {
                    "support_ref": model,
                    "task": task,
                    "binding": {"input_schema": schema_ref},
                    "schemas": [{"sha256": schema_ref["sha256"], "document": document}],
                }
                return {**envelope, "item": {"task": task, "bindings": [detail]}}
        raise AssertionError(f"Unexpected discover({kind!r}, {selector!r}, {query!r})")

    def upload(self, source: Path, media_type: str) -> dict:
        self.http_calls += 1
        data = Path(source).read_bytes()
        self.uploads.append((data, media_type))
        return {
            "api_version": "1.0",
            "complete": True,
            "media_type": media_type,
            "byte_length": len(data),
            "input_id": _INP_1,
            "sha256": sha256(data).hexdigest(),
        }

    def save_submission(self, path: Path, key: str, request: bytes) -> None:
        Client.save_submission(self, path, key, request)

    def read_pending(self, path: Path) -> tuple[str, bytes]:
        return Client.read_pending(self, path)

    def resume_submission(self, path: Path) -> dict:
        return Client.resume_submission(self, path)

    def submit(self, key: str, request: bytes) -> dict:
        self.http_calls += 1
        self.posts.append((key, request))
        if self.submit_side_effect is not None:
            if isinstance(self.submit_side_effect, BaseException):
                raise self.submit_side_effect
            if callable(self.submit_side_effect):
                return self.submit_side_effect(key, request)
        return {
            "api_version": "1.0",
            "job_contract": "we-0.1",
            "accepted": True,
            "replayed": self.next_replayed,
            "retry_of": None,
            "job_id": self.next_job_id,
        }


class SubmissionUnitTests(unittest.TestCase):
    def test_reference_catalog_checks_variant_and_attached_input_schema_before_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "sample.png"
            source.write_bytes(b"\x89PNG\r\n\x1a\nDATA")
            client = _FakeClient()
            for binding in (dict(_PNG_BINDING, role="mesh"), dict(_PNG_BINDING, variant="other-cpu")):
                with self.subTest(binding=binding), self.assertRaises(Incompatible):
                    submissions.submit(client, root / "slot", source, binding, scratch_dir=root / "scratch")
            self.assertEqual(client.uploads, [])

    def test_typed_bytes_uploaded_for_png_and_glb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot = root / "slot"
            slot.mkdir()
            png_path = root / "sample.png"
            glb_path = root / "sample.glb"
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"PNGDATA"
            glb_bytes = b"glTF\x02\x00\x00\x00GLBDATA"
            png_path.write_bytes(png_bytes)
            glb_path.write_bytes(glb_bytes)

            client = _FakeClient()
            res_png = submissions.submit(client, slot, png_path, _PNG_BINDING, scratch_dir=root / "scratch")
            self.assertEqual(res_png["status"], "confirmed")
            self.assertFalse(res_png["replayed"])
            self.assertEqual(client.uploads[0], (png_bytes, "image/png"))

            res_glb = submissions.submit(client, slot, glb_path, _GLB_BINDING, scratch_dir=root / "scratch")
            self.assertEqual(res_glb["status"], "confirmed")
            self.assertEqual(client.uploads[1], (glb_bytes, "model/gltf-binary"))
            self.assertEqual(submissions.list_pending(slot), [])
            self.assertIn(_JOB_1, jobs.recent(slot))
            self.assertEqual(
                json.loads(client.posts[0][1]),
                {
                    "api_version": "1.0",
                    "support_ref": _PNG_BINDING["model_id"],
                    "task": {"id": "ref.image-to-parts-count", "version": "1.0"},
                    "runtime_ref": _PNG_BINDING["runtime_id"],
                    "variant": _PNG_BINDING["variant"],
                    "inputs": {"image": [{"input_id": _INP_1}]},
                    "parameters": _PNG_BINDING["parameters"],
                    "required_features": ["job_execution.we-0.1"],
                    "evaluation_consent": False,
                },
            )
            for value in ("true", True):
                binding = dict(_PNG_BINDING, evaluation_consent=value)
                submissions.submit(client, slot, png_path, binding, scratch_dir=root / "scratch")
                self.assertIs(json.loads(client.posts[-1][1])["evaluation_consent"], value is True)

    def test_wrong_client_journal_sends_zero_http_requests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot = Path(tmp) / "slot"
            pending = slot / "pending"
            pending.mkdir(parents=True)
            rec_path = pending / "rec_wrongclient.bin"

            writer = _FakeClient(client_id=_CLI_A)
            writer.save_submission(rec_path, "key_abc", encode_request({"task_id": "t"}))

            other = _FakeClient(client_id=_CLI_B)
            with self.assertRaises(Incompatible):
                other.read_pending(rec_path)
            with self.assertRaises(Incompatible):
                submissions.resume(other, slot, "rec_wrongclient")
            self.assertEqual(other.http_calls, 0)
            self.assertTrue(rec_path.is_file())

    def test_persistence_failure_sends_zero_job_posts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot = root / "slot"
            slot.mkdir()
            png_path = root / "sample.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\nDATA")

            client = _FakeClient()
            with mock.patch.object(client, "save_submission", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    submissions.submit(client, slot, png_path, _PNG_BINDING, scratch_dir=root / "scratch")
            self.assertEqual(len(client.posts), 0)

    def test_200_replay_vs_201_first_delivery_remembers_before_unlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot = root / "slot"
            slot.mkdir()
            png_path = root / "sample.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\nDATA")

            client = _FakeClient()
            client.submit_side_effect = TransportError("lost reply")
            res1 = submissions.submit(client, slot, png_path, _PNG_BINDING, scratch_dir=root / "scratch")
            self.assertEqual(res1["status"], "unresolved")
            rec_id = res1["record_id"]
            pending = submissions.list_pending(slot)
            self.assertEqual([item["record_id"] for item in pending], [rec_id])

            # Save the recovered job ID before deleting the only local recovery record.
            client.submit_side_effect = None
            client.next_replayed = True
            events: list[str] = []
            orig_remember = jobs.remember
            orig_unlink = Path.unlink

            def tracked_remember(s: Path, jid: str) -> None:
                events.append("remember")
                orig_remember(s, jid)

            def tracked_unlink(p: Path, *args: object, **kwargs: object) -> None:
                if p.name.startswith("rec_"):
                    events.append("unlink")
                orig_unlink(p, *args, **kwargs)

            with (
                mock.patch.object(jobs, "remember", side_effect=tracked_remember),
                mock.patch.object(Path, "unlink", autospec=True, side_effect=tracked_unlink),
            ):
                res2 = submissions.resume(client, slot, rec_id)

            self.assertEqual(res2["status"], "confirmed")
            self.assertTrue(res2["replayed"])
            self.assertEqual(events, ["remember", "unlink"])
            self.assertEqual(submissions.list_pending(slot), [])

            # First delivery (201) on a second unresolved record
            client.submit_side_effect = TransportError("dropped before arrival")
            res3 = submissions.submit(client, slot, png_path, _PNG_BINDING, scratch_dir=root / "scratch")
            self.assertEqual(res3["status"], "unresolved")
            client.submit_side_effect = None
            client.next_replayed = False
            res4 = submissions.resume(client, slot, res3["record_id"])
            self.assertEqual(res4["status"], "confirmed")
            self.assertFalse(res4["replayed"])

    def test_definitive_invalid_count_rejection_clears_pending_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot = root / "slot"
            slot.mkdir()
            png_path = root / "sample.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\nDATA")

            client = _FakeClient()
            client.submit_side_effect = ApiError(422, "invalid_part_count", False, _CORR_1)
            res = submissions.submit(client, slot, png_path, _PNG_BINDING, scratch_dir=root / "scratch")
            self.assertEqual(res["status"], "rejected")
            self.assertEqual(res["error_code"], "invalid_part_count")
            self.assertEqual(res["correlation_id"], _CORR_1)
            self.assertEqual(submissions.list_pending(slot), [])

    def test_403_auth_failure_on_replay_retains_pending_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot = root / "slot"
            slot.mkdir()
            png_path = root / "sample.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\nDATA")

            client = _FakeClient()
            client.submit_side_effect = TransportError("lost reply")
            res1 = submissions.submit(client, slot, png_path, _PNG_BINDING, scratch_dir=root / "scratch")
            rec_id = res1["record_id"]

            client.submit_side_effect = ApiError(403, "forbidden", False, _CORR_1)
            res2 = submissions.resume(client, slot, rec_id)
            self.assertEqual(res2["status"], "unresolved")
            self.assertEqual(res2["error_code"], "forbidden")
            self.assertEqual([item["record_id"] for item in submissions.list_pending(slot)], [rec_id])

    def test_discard_removes_record_without_engine_call_or_reupload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot = root / "slot"
            slot.mkdir()
            png_path = root / "sample.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\nDATA")

            client = _FakeClient()
            client.submit_side_effect = TransportError("lost reply")
            res = submissions.submit(client, slot, png_path, _PNG_BINDING, scratch_dir=root / "scratch")
            rec_id = res["record_id"]
            calls_before = client.http_calls
            uploads_before = len(client.uploads)

            submissions.discard(slot, rec_id)
            self.assertEqual(submissions.list_pending(slot), [])
            self.assertEqual(client.http_calls, calls_before)
            self.assertEqual(len(client.uploads), uploads_before)

    def test_confirmed_job_with_failed_local_write_remains_recoverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot = root / "slot"
            png_path = root / "sample.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\nDATA")
            client = _FakeClient()

            with mock.patch.object(submissions.jobs, "remember", side_effect=OSError("storage unavailable")):
                outcome = submissions.submit(client, slot, png_path, _PNG_BINDING, scratch_dir=root / "scratch")

            self.assertEqual(outcome["status"], "unresolved")
            record_id = outcome["record_id"]
            self.assertEqual([record["record_id"] for record in submissions.list_pending(slot)], [record_id])

            client.submit_side_effect = ApiError(409, "idempotency_conflict", False, _CORR_1)
            self.assertEqual(submissions.resume(client, slot, record_id)["status"], "unresolved")
            self.assertEqual(client.posts[0], client.posts[1])
            self.assertEqual([record["record_id"] for record in submissions.list_pending(slot)], [record_id])

    def test_path_traversal_record_id_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot = Path(tmp) / "slot"
            slot.mkdir()
            client = _FakeClient()
            for bad_id in ("../escape", "sub/rec", "sub\\rec", "", "..", "."):
                with self.subTest(bad_id=bad_id):
                    with self.assertRaises(ValueError):
                        submissions.discard(slot, bad_id)
                    with self.assertRaises(ValueError):
                        submissions.resume(client, slot, bad_id)

    def test_helper_dispatch_and_connect_pending_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_root = root / "install"
            (install_root / "bin").mkdir(parents=True)
            (install_root / "bin" / "dissect3d.exe").write_bytes(b"cli")
            (install_root / "bin" / "dissect3d").write_bytes(b"cli")
            (install_root / "bin" / "dissect3d-engine.exe").write_bytes(b"eng")
            (install_root / "bin" / "dissect3d-engine").write_bytes(b"eng")

            profile = EndpointProfile(
                root=install_root,
                data_root=root / "data",
                storage=root / "storage",
            )
            active_slot(profile)
            client = _FakeClient()
            session = helper.HelperSession(profile=profile, client=client)

            png_path = root / "sample.png"
            png_path.write_bytes(b"\x89PNG\r\n\x1a\nDATA")
            client.submit_side_effect = TransportError("lost reply")

            res = helper.dispatch("submit", {"source": str(png_path), "binding": _PNG_BINDING}, session=session)
            self.assertEqual(res["status"], "unresolved")
            rec_id = res["record_id"]

            listed = helper.dispatch("pending_records", {}, session=session)
            self.assertEqual([r["record_id"] for r in listed["records"]], [rec_id])

            client.submit_side_effect = None
            resumed = helper.dispatch("resume_submission", {"record_id": rec_id}, session=session)
            self.assertEqual(resumed["status"], "confirmed")
            self.assertEqual(helper.dispatch("pending_records", {}, session=session)["records"], [])


if __name__ == "__main__":
    unittest.main()
