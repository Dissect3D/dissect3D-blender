# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check interrupted downloads, file integrity, and publishing without overwriting existing files."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401
import part_set_fixture as fixtures

from dissect3d.client.upstream import Client, ClientError, Incompatible, TransportError
from dissect3d.core.save import SaveConflictError, SaveError, SavePublishError, save
from dissect3d.importers.bundle import inspect_bundle


class _FakeHeaders:
    def __init__(self, mapping: dict[str, str | None]):
        self._items = [(k, v) for k, v in mapping.items() if v is not None]

    def get_all(self, name: str, default=None):
        lower = name.lower()
        found = [v for k, v in self._items if k.lower() == lower]
        return found if found else (default if default is not None else [])


class _FakeResponse:
    def __init__(
        self,
        status: int,
        chunks: list[bytes],
        headers: dict[str, str | None],
        *,
        fail_after: bool = False,
    ):
        self.status = status
        self._chunks = list(chunks)
        self.headers = _FakeHeaders(headers)
        self._fail_after = fail_after
        self._buffer = b""

    def read(self, size: int = -1) -> bytes:
        while not self._buffer and self._chunks:
            self._buffer = self._chunks.pop(0)
        if not self._buffer:
            if self._fail_after:
                raise TransportError("Simulated stream interruption")
            return b""
        if size < 0 or size >= len(self._buffer):
            out = self._buffer
            self._buffer = b""
            return out
        out = self._buffer[:size]
        self._buffer = self._buffer[size:]
        return out


class _FakeClient:
    def __init__(self, manifest_raw: bytes, manifest_headers: dict[str, str | None], artifact_handler):
        self.manifest_raw = manifest_raw
        self.manifest_headers = manifest_headers
        self.artifact_handler = artifact_handler
        self.artifact_calls: list[tuple[str, int, str | None]] = []

    def read_manifest(self, result_id: str):
        return self.manifest_raw, dict(self.manifest_headers)

    @contextmanager
    def read_artifact(self, artifact_id: str, *, offset: int = 0, etag: str | None = None):
        self.artifact_calls.append((artifact_id, offset, etag))
        resp = self.artifact_handler(artifact_id, offset, etag)
        if resp.status not in (200, 206) or (resp.status == 206 and (offset == 0 or etag is None)):
            raise ClientError("Unexpected Dissect3D HTTP status")
        yield resp


def _encode_manifest(doc: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(raw)),
        "X-Content-SHA256": sha256(raw).hexdigest(),
        "Transfer-Encoding": None,
        "Content-Encoding": None,
    }
    return raw, headers


class TestSaveBundle(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dest = self.root / "artist_dest"
        self.dest.mkdir()
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.storage = self.root / "ext_storage"
        self.storage.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _part_set_client(self, *, art_overrides=None, manifest_header_overrides=None, doc_overrides=None):
        doc = fixtures.document()
        if doc_overrides:
            doc.update(doc_overrides)
        raw, mheaders = _encode_manifest(doc)
        if manifest_header_overrides:
            mheaders.update(manifest_header_overrides)
        blobs = {fixtures.BASE_ID: fixtures.BASE_OBJ, fixtures.ARM_ID: fixtures.ARM_OBJ}

        def handler(artifact_id: str, offset: int, etag: str | None):
            data = blobs[artifact_id]
            if art_overrides is not None:
                return art_overrides(artifact_id, offset, etag)
            return _FakeResponse(
                200,
                [data],
                {
                    "Content-Type": "model/obj",
                    "Content-Length": str(len(data)),
                    "X-Content-SHA256": sha256(data).hexdigest(),
                    "Accept-Ranges": "bytes",
                    "ETag": f'"{sha256(data).hexdigest()}"',
                },
            )

        return doc, raw, _FakeClient(raw, mheaders, handler)

    def test_save_part_set_and_verify_bundle(self):
        doc, raw, client = self._part_set_client()
        manifest_path = save(
            client,
            doc["result_id"],
            self.dest,
            self.scratch,
            session_key="sess_1",
            extension_storage=self.storage,
        )
        self.assertEqual(manifest_path, self.dest / "manifest.json")
        self.assertEqual(manifest_path.read_bytes(), raw)
        self.assertEqual((self.dest / "base.obj").read_bytes(), fixtures.BASE_OBJ)
        self.assertEqual((self.dest / "arm.obj").read_bytes(), fixtures.ARM_OBJ)
        self.assertEqual(list(self.scratch.iterdir()), [])
        bundle = inspect_bundle(manifest_path)
        try:
            self.assertEqual(len(bundle.part_set.parts), 2)
        finally:
            bundle.close()

    def test_save_whole_mesh_glb_and_verify_bundle(self):
        glb = fixtures.make_glb()
        doc = fixtures.single_mesh_document(glb, whole_mesh=True)
        raw, mheaders = _encode_manifest(doc)

        def handler(artifact_id: str, offset: int, etag: str | None):
            return _FakeResponse(
                200,
                [glb],
                {
                    "Content-Type": "model/gltf-binary",
                    "Content-Length": str(len(glb)),
                    "X-Content-SHA256": sha256(glb).hexdigest(),
                    "Accept-Ranges": "bytes",
                    "ETag": f'"{sha256(glb).hexdigest()}"',
                },
            )

        client = _FakeClient(raw, mheaders, handler)
        manifest_path = save(client, doc["result_id"], self.dest, self.scratch, session_key="s1")
        self.assertEqual((self.dest / "mesh.glb").read_bytes(), glb)
        bundle = inspect_bundle(manifest_path)
        try:
            self.assertEqual(bundle.part_set.format, "glb")
        finally:
            bundle.close()

    def test_rejects_destination_inside_extension_storage(self):
        doc, _, client = self._part_set_client()
        nested = self.storage / "profiles" / "slot1"
        nested.mkdir(parents=True)
        with self.assertRaises(SaveError):
            save(client, doc["result_id"], nested, self.scratch, extension_storage=self.storage)
        with self.assertRaises(SaveError):
            save(client, doc["result_id"], self.storage, self.scratch, extension_storage=self.storage)

    def test_manifest_header_and_cap_checks(self):
        cases = [
            {"Content-Type": "text/plain"},
            {"X-Content-SHA256": "0" * 64},
            {"Content-Length": "1"},
            {"Transfer-Encoding": "chunked"},
            {"Content-Encoding": "gzip"},
        ]
        for override in cases:
            with self.subTest(override=override):
                doc, _, client = self._part_set_client(manifest_header_overrides=override)
                with self.assertRaises(ClientError):
                    save(client, doc["result_id"], self.dest, self.scratch)

        oversized = b"{" + b" " * 262_144 + b"}"
        mheaders = {
            "Content-Type": "application/json",
            "Content-Length": str(len(oversized)),
            "X-Content-SHA256": sha256(oversized).hexdigest(),
        }
        client = _FakeClient(oversized, mheaders, lambda *_: None)
        with self.assertRaises(ClientError):
            save(client, "res_" + "1" * 32, self.dest, self.scratch)

    def test_manifest_rejects_non_text_feature_and_windows_device_name_before_download(self):
        for field, value in (("required_features", [{}]), ("filename", "NUL.obj")):
            with self.subTest(field=field):
                doc = fixtures.document()
                target = doc["files"][0] if field == "filename" else doc
                target[field] = value
                raw, headers = _encode_manifest(doc)
                client = _FakeClient(raw, headers, lambda *_: self.fail("invalid manifest started a download"))
                with self.assertRaises(Incompatible):
                    save(client, doc["result_id"], self.dest, self.scratch)

    def test_artifact_byte_caps_and_manifest_invariants(self):
        glb = fixtures.make_glb()
        doc_glb = fixtures.single_mesh_document(glb, whole_mesh=True)
        doc_glb["files"][0]["byte_length"] = 1_048_577
        raw, mheaders = _encode_manifest(doc_glb)
        client = _FakeClient(raw, mheaders, lambda *_: None)
        with self.assertRaises(Incompatible):
            save(client, doc_glb["result_id"], self.dest, self.scratch)

        doc_ps = fixtures.document()
        doc_ps["files"][0]["byte_length"] = 268_435_457
        raw_ps, mh_ps = _encode_manifest(doc_ps)
        with self.assertRaises(Incompatible):
            save(_FakeClient(raw_ps, mh_ps, lambda *_: None), doc_ps["result_id"], self.dest, self.scratch)

        doc_bad_name = fixtures.document()
        doc_bad_name["files"][0]["filename"] = "../escape.obj"
        raw_bn, mh_bn = _encode_manifest(doc_bad_name)
        with self.assertRaises(Incompatible):
            save(_FakeClient(raw_bn, mh_bn, lambda *_: None), doc_bad_name["result_id"], self.dest, self.scratch)

        doc_unavail = fixtures.document()
        doc_unavail["files"][0]["availability"] = "data_deleted"
        raw_un, mh_un = _encode_manifest(doc_unavail)
        with self.assertRaises(ClientError):
            save(_FakeClient(raw_un, mh_un, lambda *_: None), doc_unavail["result_id"], self.dest, self.scratch)

    def test_interrupted_read_and_206_range_resume(self):
        attempts = {fixtures.BASE_ID: 0, fixtures.ARM_ID: 0}
        split = len(fixtures.BASE_OBJ) // 2

        def handler(artifact_id: str, offset: int, etag: str | None):
            data = fixtures.BASE_OBJ if artifact_id == fixtures.BASE_ID else fixtures.ARM_OBJ
            digest = sha256(data).hexdigest()
            qetag = f'"{digest}"'
            attempts[artifact_id] += 1
            if artifact_id == fixtures.BASE_ID and attempts[artifact_id] == 1:
                self.assertEqual(offset, 0)
                return _FakeResponse(
                    200,
                    [data[:split]],
                    {
                        "Content-Type": "model/obj",
                        "Content-Length": str(len(data)),
                        "X-Content-SHA256": digest,
                        "Accept-Ranges": "bytes",
                        "ETag": qetag,
                    },
                    fail_after=True,
                )
            if artifact_id == fixtures.BASE_ID and offset > 0:
                self.assertEqual(offset, split)
                self.assertEqual(etag, qetag)
                tail = data[offset:]
                return _FakeResponse(
                    206,
                    [tail],
                    {
                        "Content-Type": "model/obj",
                        "Content-Length": str(len(tail)),
                        "Content-Range": f"bytes {offset}-{len(data) - 1}/{len(data)}",
                        "Accept-Ranges": "bytes",
                        "ETag": qetag,
                    },
                )
            return _FakeResponse(
                200,
                [data],
                {
                    "Content-Type": "model/obj",
                    "Content-Length": str(len(data)),
                    "X-Content-SHA256": digest,
                    "Accept-Ranges": "bytes",
                    "ETag": qetag,
                },
            )

        doc, _, client = self._part_set_client(art_overrides=handler)
        with self.assertRaises(TransportError):
            save(client, doc["result_id"], self.dest, self.scratch, session_key="s_resume")
        self.assertEqual(list(self.dest.iterdir()), [])

        manifest_path = save(client, doc["result_id"], self.dest, self.scratch, session_key="s_resume")
        self.assertEqual((self.dest / "base.obj").read_bytes(), fixtures.BASE_OBJ)
        self.assertEqual(list(self.scratch.iterdir()), [])
        bundle = inspect_bundle(manifest_path)
        bundle.close()

    def test_200_replaces_prefix_and_rejects_content_range_on_200(self):
        split = len(fixtures.BASE_OBJ) // 2
        phase = {"step": 0}

        def handler(artifact_id: str, offset: int, etag: str | None):
            data = fixtures.BASE_OBJ if artifact_id == fixtures.BASE_ID else fixtures.ARM_OBJ
            digest = sha256(data).hexdigest()
            qetag = f'"{digest}"'
            if artifact_id == fixtures.BASE_ID and phase["step"] == 0:
                phase["step"] = 1
                return _FakeResponse(
                    200,
                    [data[:split]],
                    {
                        "Content-Type": "model/obj",
                        "Content-Length": str(len(data)),
                        "X-Content-SHA256": digest,
                        "Accept-Ranges": "bytes",
                        "ETag": qetag,
                    },
                    fail_after=True,
                )
            if artifact_id == fixtures.BASE_ID and phase["step"] == 1:
                phase["step"] = 2
                return _FakeResponse(
                    200,
                    [data],
                    {
                        "Content-Type": "model/obj",
                        "Content-Length": str(len(data)),
                        "Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}",
                    },
                )
            return _FakeResponse(
                200,
                [data],
                {
                    "Content-Type": "model/obj",
                    "Content-Length": str(len(data)),
                    "X-Content-SHA256": digest,
                },
            )

        doc, _, client = self._part_set_client(art_overrides=handler)
        with self.assertRaises(TransportError):
            save(client, doc["result_id"], self.dest, self.scratch, session_key="s_200")
        with self.assertRaises(ClientError):
            save(client, doc["result_id"], self.dest, self.scratch, session_key="s_200")
        self.assertEqual(list(self.dest.iterdir()), [])
        manifest_path = save(client, doc["result_id"], self.dest, self.scratch, session_key="s_200")
        self.assertEqual((self.dest / "base.obj").read_bytes(), fixtures.BASE_OBJ)
        self.assertTrue(manifest_path.is_file())

    def test_missing_accept_ranges_restarts_from_zero(self):
        split = len(fixtures.BASE_OBJ) // 2
        seen_offsets: list[int] = []

        def handler(artifact_id: str, offset: int, etag: str | None):
            data = fixtures.BASE_OBJ if artifact_id == fixtures.BASE_ID else fixtures.ARM_OBJ
            digest = sha256(data).hexdigest()
            if artifact_id == fixtures.BASE_ID:
                seen_offsets.append(offset)
                if len(seen_offsets) == 1:
                    return _FakeResponse(
                        200,
                        [data[:split]],
                        {
                            "Content-Type": "model/obj",
                            "Content-Length": str(len(data)),
                            "X-Content-SHA256": digest,
                            "ETag": f'"{digest}"',
                        },
                        fail_after=True,
                    )
            return _FakeResponse(
                200,
                [data],
                {
                    "Content-Type": "model/obj",
                    "Content-Length": str(len(data)),
                    "X-Content-SHA256": digest,
                },
            )

        doc, _, client = self._part_set_client(art_overrides=handler)
        with self.assertRaises(TransportError):
            save(client, doc["result_id"], self.dest, self.scratch, session_key="s_no_ar")
        save(client, doc["result_id"], self.dest, self.scratch, session_key="s_no_ar")
        self.assertEqual(seen_offsets, [0, 0])

    def test_malformed_content_range_and_corrupt_digest_rejected(self):
        split = len(fixtures.BASE_OBJ) // 2
        mode = {"kind": "interrupt"}

        def handler(artifact_id: str, offset: int, etag: str | None):
            data = fixtures.BASE_OBJ if artifact_id == fixtures.BASE_ID else fixtures.ARM_OBJ
            digest = sha256(data).hexdigest()
            qetag = f'"{digest}"'
            if artifact_id == fixtures.BASE_ID and mode["kind"] == "interrupt":
                mode["kind"] = "bad_range"
                return _FakeResponse(
                    200,
                    [data[:split]],
                    {
                        "Content-Type": "model/obj",
                        "Content-Length": str(len(data)),
                        "X-Content-SHA256": digest,
                        "Accept-Ranges": "bytes",
                        "ETag": qetag,
                    },
                    fail_after=True,
                )
            if artifact_id == fixtures.BASE_ID and mode["kind"] == "bad_range":
                tail = data[offset:]
                return _FakeResponse(
                    206,
                    [tail],
                    {
                        "Content-Type": "model/obj",
                        "Content-Length": str(len(tail)),
                        "Content-Range": f"bytes {offset + 1}-{len(data) - 1}/{len(data)}",
                        "Accept-Ranges": "bytes",
                        "ETag": qetag,
                    },
                )
            bad = b"X" * len(data)
            return _FakeResponse(
                200,
                [bad],
                {
                    "Content-Type": "model/obj",
                    "Content-Length": str(len(bad)),
                    "X-Content-SHA256": digest,
                },
            )

        doc, _, client = self._part_set_client(art_overrides=handler)
        with self.assertRaises(TransportError):
            save(client, doc["result_id"], self.dest, self.scratch, session_key="s_bad")
        with self.assertRaises(ClientError):
            save(client, doc["result_id"], self.dest, self.scratch, session_key="s_bad")
        self.assertEqual(list(self.dest.iterdir()), [])

        mode["kind"] = "corrupt"
        with self.assertRaises(ClientError):
            save(client, doc["result_id"], self.dest, self.scratch, session_key="s_bad")
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_existing_file_conflict_leaves_artist_files_untouched(self):
        existing = self.dest / "base.obj"
        existing.write_bytes(b"artist-owned-geometry")
        doc, _, client = self._part_set_client()
        with self.assertRaises(SaveConflictError):
            save(client, doc["result_id"], self.dest, self.scratch)
        self.assertEqual(existing.read_bytes(), b"artist-owned-geometry")
        self.assertFalse((self.dest / "arm.obj").exists())
        self.assertFalse((self.dest / "manifest.json").exists())

    def test_partial_install_failure_reports_partial_and_cleans_temp(self):
        doc, _, client = self._part_set_client()
        real_link = os.link
        calls = {"n": 0}

        def flaky_link(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("Simulated link failure on second file")
            return real_link(src, dst)

        with mock.patch("dissect3d.core.save.os.link", side_effect=flaky_link):
            with self.assertRaises(SavePublishError) as ctx:
                save(client, doc["result_id"], self.dest, self.scratch)
        self.assertTrue(ctx.exception.partial)
        self.assertEqual(ctx.exception.installed_files, ("base.obj",))
        self.assertTrue((self.dest / "base.obj").is_file())
        self.assertFalse((self.dest / "manifest.json").exists())
        leftover_temps = [p for p in self.dest.iterdir() if p.name.startswith(".dissect3d_tmp_")]
        self.assertEqual(leftover_temps, [])


class TestArtifactRequests(unittest.TestCase):
    def test_read_artifact_headers_and_206_restriction(self):
        client = object.__new__(Client)
        client._require = lambda *a, **kw: {}

        sent = []

        @contextmanager
        def fake_request(method, path, *, body=None, headers=None, timeout=None, allow_partial=False):
            sent.append((method, path, headers, allow_partial))
            yield _FakeResponse(200, [b"ok"], {"Content-Length": "2"})

        client._request = fake_request

        with client.read_artifact(fixtures.BASE_ID):
            pass
        self.assertEqual(sent[-1][2], {"Dissect3D-Artifact-Read": "single-range-v1"})
        self.assertFalse(sent[-1][3])

        with client.read_artifact(fixtures.BASE_ID, offset=10, etag='"abc"'):
            pass
        self.assertEqual(
            sent[-1][2],
            {
                "Dissect3D-Artifact-Read": "single-range-v1",
                "Range": "bytes=10-",
                "If-Range": '"abc"',
            },
        )
        self.assertTrue(sent[-1][3])


if __name__ == "__main__":
    unittest.main()
