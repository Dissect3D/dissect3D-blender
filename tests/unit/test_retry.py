# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check which jobs can be retried and how interrupted retries are recovered."""

from pathlib import Path
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401

from dissect3d.client.upstream import ApiError, Client, TransportError
from dissect3d.core import helper, jobs, submissions
from dissect3d.core.connection import EndpointProfile, active_slot

_INS_A = "ins_" + "a" * 32
_CLI_A = "cli_" + "a" * 32
_ANCHOR_A = "11" * 32
_SRC_JOB = "job_" + "1" * 32
_NEW_JOB = "job_" + "2" * 32
_CORR_1 = "corr_" + "3" * 32


class _FakeConnection:
    def __init__(self, installation_id: str, client_id: str, anchor_hex: str) -> None:
        self.installation_id = installation_id
        self.client_id = client_id
        self.anchor_sha256 = bytes.fromhex(anchor_hex)


class _FakeRetryClient:
    """In-memory Client double exercising real save_submission/read_pending with retry/submit separation."""

    def __init__(
        self,
        *,
        installation_id: str = _INS_A,
        client_id: str = _CLI_A,
        anchor_hex: str = _ANCHOR_A,
    ) -> None:
        self._connection = _FakeConnection(installation_id, client_id, anchor_hex)
        self.submit_calls: list[tuple[str, bytes]] = []
        self.retry_calls: list[tuple[str, str, bytes]] = []
        self.retry_side_effect: object = None
        self.next_replayed: bool = False
        self.next_job_id: str = _NEW_JOB

    @property
    def installation_id(self) -> str:
        return self._connection.installation_id

    @property
    def client_id(self) -> str:
        return self._connection.client_id

    @property
    def trust_anchor_sha256(self) -> str:
        return self._connection.anchor_sha256.hex()

    def save_submission(self, path: Path, key: str, request: bytes) -> None:
        Client.save_submission(self, path, key, request)

    def read_pending(self, path: Path) -> tuple[str, bytes]:
        return Client.read_pending(self, path)

    def submit(self, key: str, request: bytes) -> dict:
        self.submit_calls.append((key, request))
        raise AssertionError("Linked retry must NEVER dispatch through ordinary submit()")

    def resume_submission(self, path: Path) -> dict:
        raise AssertionError("Linked retry must NEVER dispatch through ordinary resume_submission()")

    def retry(self, source: str, key: str, body: bytes) -> dict:
        self.retry_calls.append((source, key, body))
        if self.retry_side_effect is not None:
            if isinstance(self.retry_side_effect, BaseException):
                raise self.retry_side_effect
            if callable(self.retry_side_effect):
                return self.retry_side_effect(source, key, body)
        return {
            "api_version": "1.0",
            "job_contract": "we-0.1",
            "accepted": True,
            "replayed": self.next_replayed,
            "retry_of": source,
            "job_id": self.next_job_id,
        }


class RetryEligibilityTests(unittest.TestCase):
    def test_can_retry_requires_grant_and_terminal_state(self) -> None:
        self.assertFalse(submissions.can_retry(None, has_grant=True))
        self.assertFalse(submissions.can_retry({"state": "running"}, has_grant=True))
        self.assertFalse(submissions.can_retry({"state": "queued"}, has_grant=True))
        self.assertFalse(submissions.can_retry({"state": "failed"}, has_grant=False))
        self.assertTrue(submissions.can_retry({"state": "failed"}, has_grant=True))
        self.assertTrue(submissions.can_retry({"state": "canceled"}, has_grant=True))
        self.assertTrue(submissions.can_retry({"state": "succeeded"}, has_grant=True))

    def test_can_retry_excludes_both_offline_codes(self) -> None:
        for code in ("network_denied", "offline_dependency_missing"):
            with self.subTest(code=code):
                snap = {"state": "failed", "outcome": {"code": code, "retryable": True}}
                self.assertFalse(submissions.can_retry(snap, has_grant=True))

    def test_can_retry_never_infers_permission_from_outcome_retryable(self) -> None:
        snap_retryable = {"state": "failed", "outcome": {"code": "worker_crash", "retryable": True}}
        self.assertFalse(submissions.can_retry(snap_retryable, has_grant=False))
        snap_not_retryable = {"state": "failed", "outcome": {"code": "worker_crash", "retryable": False}}
        self.assertTrue(submissions.can_retry(snap_not_retryable, has_grant=True))


class ClientRetryTests(unittest.TestCase):
    def test_client_retry_posts_to_retry_route_with_contract_and_idempotency(self) -> None:
        client = object.__new__(Client)
        client._connection = _FakeConnection(_INS_A, _CLI_A, _ANCHOR_A)
        captured: list[tuple[str, bytes, dict, object]] = []

        def fake_require(group: str, op: str, *, info: dict | None = None) -> dict:
            self.assertEqual((group, op), ("job_execution", "jobs.retry"))
            return {}

        def fake_mutation(path: str, body: bytes, headers: dict, validate: object) -> dict:
            captured.append((path, body, headers, validate))
            receipt = {
                "api_version": "1.0",
                "job_contract": "we-0.1",
                "accepted": True,
                "replayed": False,
                "retry_of": _SRC_JOB,
                "job_id": _NEW_JOB,
            }
            self.assertTrue(validate(receipt, 201))
            self.assertFalse(validate({**receipt, "retry_of": None}, 201))
            return receipt

        with (
            mock.patch.object(client, "_require", side_effect=fake_require),
            mock.patch.object(client, "_mutation", side_effect=fake_mutation),
        ):
            res = client.retry(_SRC_JOB, "ret_key_1", b'{"api_version":"1.0","required_features":[]}')

        self.assertEqual(res["job_id"], _NEW_JOB)
        self.assertEqual(res["retry_of"], _SRC_JOB)
        path, body, headers, _ = captured[0]
        self.assertEqual(path, f"/v1/jobs/{_SRC_JOB}/retry")
        self.assertEqual(body, b'{"api_version":"1.0","required_features":[]}')
        self.assertEqual(headers["Dissect3D-Job-Contract"], "we-0.1")
        self.assertEqual(headers["Idempotency-Key"], "ret_key_1")


class RetryPersistenceAndRecoveryTests(unittest.TestCase):
    def _make_slot(self, root: Path) -> Path:
        profile = EndpointProfile(root=root / "install", data_root=root / "data", storage=root / "storage")
        return active_slot(profile)

    def test_retry_persists_in_source_subdir_and_remembers_new_job_leaving_source_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot = self._make_slot(Path(tmp))
            jobs.remember(slot, _SRC_JOB)
            client = _FakeRetryClient()
            outcome = submissions.retry(
                client,
                slot,
                _SRC_JOB,
                snapshot={"state": "failed", "outcome": {"code": "worker_crash"}},
                has_grant=True,
            )
            self.assertEqual(outcome["status"], "confirmed")
            self.assertEqual(outcome["job_id"], _NEW_JOB)
            self.assertEqual(outcome["retry_of"], _SRC_JOB)
            self.assertEqual(len(client.retry_calls), 1)
            self.assertEqual(client.submit_calls, [])
            src, key, body = client.retry_calls[0]
            self.assertEqual(src, _SRC_JOB)
            self.assertTrue(key.startswith("ret_"))
            self.assertEqual(body, b'{"api_version":"1.0","required_features":[]}')
            recent_ids = jobs.recent(slot)
            self.assertEqual(recent_ids[0], _NEW_JOB)
            self.assertIn(_SRC_JOB, recent_ids)
            self.assertEqual(submissions.list_pending(slot), [])

    def test_lost_retry_receipt_resumes_with_same_key_never_hits_submit_or_cr_jl_05(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot = self._make_slot(Path(tmp))
            client = _FakeRetryClient()
            client.retry_side_effect = TransportError("socket dropped")

            outcome = submissions.retry(
                client,
                slot,
                _SRC_JOB,
                snapshot={"state": "failed"},
                has_grant=True,
            )
            self.assertEqual(outcome["status"], "unresolved")
            rec_id = outcome["record_id"]
            pending = submissions.list_pending(slot)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["record_id"], rec_id)
            self.assertEqual(pending[0]["source_job_id"], _SRC_JOB)
            expected_file = slot / "pending" / "retry" / _SRC_JOB / f"{rec_id}.json"
            self.assertTrue(expected_file.is_file())

            # Resume with a fresh client instance (simulating helper restart)
            client2 = _FakeRetryClient()
            client2.next_replayed = True
            resumed = submissions.resume(client2, slot, rec_id)
            self.assertEqual(resumed["status"], "confirmed")
            self.assertIs(resumed["replayed"], True)
            self.assertEqual(resumed["job_id"], _NEW_JOB)
            self.assertEqual(resumed["retry_of"], _SRC_JOB)
            self.assertEqual(client2.submit_calls, [])
            self.assertEqual(len(client2.retry_calls), 1)
            self.assertEqual(client2.retry_calls[0][0], _SRC_JOB)
            self.assertEqual(client2.retry_calls[0][1], client.retry_calls[0][1])
            self.assertEqual(client2.retry_calls[0][2], client.retry_calls[0][2])
            self.assertEqual(submissions.list_pending(slot), [])

    def test_authoritative_refusal_clears_record_without_new_key_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot = self._make_slot(Path(tmp))
            client = _FakeRetryClient()
            client.retry_side_effect = ApiError(409, "missing_prerequisites", retryable=False, correlation_id=_CORR_1)

            outcome = submissions.retry(
                client,
                slot,
                _SRC_JOB,
                snapshot={"state": "failed"},
                has_grant=True,
            )
            self.assertEqual(outcome["status"], "rejected")
            self.assertEqual(outcome["error_code"], "missing_prerequisites")
            self.assertEqual(outcome["correlation_id"], _CORR_1)
            self.assertEqual(len(client.retry_calls), 1)
            self.assertEqual(submissions.list_pending(slot), [])

    def test_helper_linked_retry_allowlisted_and_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot = self._make_slot(Path(tmp))
            with self.assertRaises(ValueError):
                submissions.discard(slot, "../escape")
            with self.assertRaises(ValueError):
                submissions.retry(_FakeRetryClient(), slot, "../job_bad", snapshot={"state": "failed"}, has_grant=True)
            session = helper.HelperSession(
                profile=EndpointProfile(
                    root=Path(tmp) / "install",
                    data_root=Path(tmp) / "data",
                    storage=Path(tmp) / "storage",
                ),
                client=_FakeRetryClient(),
            )
            res = helper.dispatch(
                "linked_retry",
                {"source": _SRC_JOB, "snapshot": {"state": "failed"}, "has_grant": True},
                session=session,
            )
            self.assertEqual(res["status"], "confirmed")
            self.assertEqual(res["retry_of"], _SRC_JOB)


if __name__ == "__main__":
    unittest.main()
