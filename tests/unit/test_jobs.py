# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check recent jobs, status updates, and polling while the Jobs panel is visible."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401

from dissect3d.blender.bridge import Bridge
from dissect3d.client.upstream import ApiError, TransportError
from dissect3d.core import helper, jobs
from dissect3d.core.connection import EndpointProfile, active_slot

_JOB_A = "job_" + "a" * 32
_JOB_B = "job_" + "b" * 32
_JOB_C = "job_" + "c" * 32
_JOB_FOREIGN = "job_" + "f" * 32
_JOB_MISSING = "job_" + "0" * 32


class RecentJobsTests(unittest.TestCase):
    def test_remember_and_recent_are_atomic_deduplicated_and_slot_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot_one = Path(tmp) / "slots" / "slot_one"
            slot_two = Path(tmp) / "slots" / "slot_two"
            slot_one.mkdir(parents=True)
            slot_two.mkdir(parents=True)

            self.assertEqual(jobs.recent(slot_one), [])

            jobs.remember(slot_one, _JOB_A)
            jobs.remember(slot_one, _JOB_B)
            jobs.remember(slot_one, _JOB_A)  # deduplicate, move to front

            self.assertEqual(jobs.recent(slot_one), [_JOB_A, _JOB_B])
            self.assertEqual(jobs.recent(slot_two), [])

            # Older entries fall off the end of the recent list.
            for idx in range(25):
                jid = f"job_{idx:032x}"
                jobs.remember(slot_one, jid)
            rec = jobs.recent(slot_one)
            self.assertEqual(len(rec), jobs.MAX_RECENT_JOBS)
            self.assertEqual(rec[0], f"job_{24:032x}")


class UnavailableErrorMappingTests(unittest.TestCase):
    def test_foreign_and_missing_map_to_identical_unavailable_message(self) -> None:
        foreign_exc = ApiError(403, "forbidden", False, "corr_" + "1" * 32)
        missing_exc = ApiError(404, "not_found", False, "corr_" + "2" * 32)

        self.assertTrue(jobs.is_job_unavailable(foreign_exc))
        self.assertTrue(jobs.is_job_unavailable(missing_exc))

        mapped_foreign = jobs.map_job_error(foreign_exc)
        mapped_missing = jobs.map_job_error(missing_exc)

        self.assertIsInstance(mapped_foreign, jobs.JobUnavailableError)
        self.assertIsInstance(mapped_missing, jobs.JobUnavailableError)
        self.assertEqual(str(mapped_foreign), str(mapped_missing))
        self.assertEqual(str(mapped_foreign), jobs.UNAVAILABLE_JOB_MESSAGE)
        self.assertNotIn(_JOB_FOREIGN, str(mapped_foreign))

    def test_local_missing_grant_is_not_mapped_to_unavailable(self) -> None:
        local_grant_exc = ApiError(403, "forbidden", False, None)
        self.assertFalse(jobs.is_job_unavailable(local_grant_exc))
        self.assertIs(jobs.map_job_error(local_grant_exc), local_grant_exc)


class ApplySnapshotTests(unittest.TestCase):
    def test_independent_four_stage_fields_preserved(self) -> None:
        initial = {
            "job_id": _JOB_A,
            "state": "queued",
            "phase": "waiting",
            "progress": 0.0,
            "cancel_requested": False,
            "blockers": [{"code": "gpu_busy", "message": "Waiting for GPU"}],
            "validation_findings": [],
            "snapshot_revision": 1,
        }
        snap1 = jobs.apply_snapshot(None, initial)
        snap1["submission"]["state"] = "confirmed"
        snap1["save"]["state"] = "saved"
        snap1["save"]["folder"] = "C:/exports/a"
        snap1["import"]["state"] = "imported"

        running = {
            "job_id": _JOB_A,
            "state": "running",
            "phase": "mesh_decode",
            "progress": 0.5,
            "cancel_requested": False,
            "blockers": [],
            "validation_findings": [{"code": "warn_mesh", "message": "Thin shell"}],
            "snapshot_revision": 2,
        }
        snap2 = jobs.apply_snapshot(snap1, running)
        self.assertEqual(snap2["state"], "running")
        self.assertEqual(snap2["phase"], "mesh_decode")
        self.assertEqual(snap2["progress"], 0.5)
        self.assertFalse(snap2["stale"])
        self.assertEqual(snap2["validation_findings"], [{"code": "warn_mesh", "message": "Thin shell"}])
        self.assertEqual(snap2["submission"], {"state": "confirmed"})
        self.assertEqual(snap2["save"], {"state": "saved", "folder": "C:/exports/a"})
        self.assertEqual(snap2["import"], {"state": "imported"})

    def test_equal_revision_refreshes_live_blockers(self) -> None:
        prev = jobs.apply_snapshot(
            None,
            {
                "job_id": _JOB_A,
                "state": "queued",
                "blockers": [{"code": "queue_ahead", "message": "Position 2"}],
                "snapshot_revision": 3,
            },
        )
        updated = jobs.apply_snapshot(
            prev,
            {
                "job_id": _JOB_A,
                "state": "queued",
                "blockers": [{"code": "queue_ahead", "message": "Position 1"}],
                "snapshot_revision": 3,
            },
        )
        self.assertEqual(updated["snapshot_revision"], 3)
        self.assertEqual(updated["blockers"], [{"code": "queue_ahead", "message": "Position 1"}])
        self.assertEqual(updated["execution"]["blockers"], [{"code": "queue_ahead", "message": "Position 1"}])

    def test_older_revision_and_terminal_non_reversion(self) -> None:
        terminal = jobs.apply_snapshot(
            None,
            {
                "job_id": _JOB_A,
                "state": "succeeded",
                "phase": "complete",
                "progress": 1.0,
                "snapshot_revision": 5,
            },
        )
        older = jobs.apply_snapshot(
            terminal,
            {
                "job_id": _JOB_A,
                "state": "running",
                "phase": "mesh_decode",
                "progress": 0.4,
                "snapshot_revision": 4,
            },
        )
        self.assertEqual(older["state"], "succeeded")
        self.assertEqual(older["snapshot_revision"], 5)

        # A newer status report cannot reopen a completed job.
        stale_non_terminal = jobs.apply_snapshot(
            terminal,
            {
                "job_id": _JOB_A,
                "state": "running",
                "snapshot_revision": 6,
            },
        )
        self.assertEqual(stale_non_terminal["state"], "succeeded")


class ObservationTrackerTests(unittest.TestCase):
    def test_visibility_grace_expiry_stops_polling(self) -> None:
        tracker = jobs.ObservationTracker(grace_seconds=2.0, base_interval=0.5)
        gen = tracker.start(_JOB_A, now=10.0)
        self.assertTrue(tracker.observing)
        self.assertTrue(tracker.should_poll(now=10.0))

        tracker.record_snapshot(
            {"job_id": _JOB_A, "state": "running", "snapshot_revision": 1}, generation=gen, now=10.0
        )
        self.assertFalse(tracker.should_poll(now=10.2))
        self.assertTrue(tracker.should_poll(now=10.6))

        # Renew visibility via draw
        tracker.mark_drawn(now=11.5)
        self.assertFalse(tracker.is_expired(now=13.0))
        self.assertTrue(tracker.should_poll(now=13.0))

        # Exceed grace interval without draw -> observation stops
        self.assertTrue(tracker.is_expired(now=13.6))
        self.assertFalse(tracker.should_poll(now=13.6))
        self.assertFalse(tracker.observing)
        tracker.mark_drawn(now=16.0)
        self.assertTrue(tracker.should_poll(now=16.0))
        self.assertNotEqual(tracker.generation, gen)
        self.assertEqual(tracker.job_id, _JOB_A)
        self.assertEqual(tracker.snapshot["state"], "running")
        self.assertFalse(tracker.should_poll(now=19.0))
        tracker.on_load_pre()
        tracker.mark_drawn(now=20.0)
        self.assertFalse(tracker.should_poll(now=20.0))

    def test_load_pre_detaches_and_invalidates_pending_callbacks(self) -> None:
        tracker = jobs.ObservationTracker(grace_seconds=2.0, base_interval=0.5)
        gen = tracker.start(_JOB_A, now=1.0)
        tracker.on_load_pre()
        self.assertFalse(tracker.observing)
        accepted = tracker.record_snapshot(
            {"job_id": _JOB_A, "state": "running", "snapshot_revision": 1},
            generation=gen,
            now=1.1,
        )
        self.assertFalse(accepted)
        self.assertIsNone(tracker.snapshot)

    def test_poll_failure_marks_stale_and_backs_off(self) -> None:
        tracker = jobs.ObservationTracker(grace_seconds=10.0, base_interval=0.5, max_backoff=4.0)
        gen = tracker.start(_JOB_A, now=1.0)
        tracker.record_snapshot({"job_id": _JOB_A, "state": "running", "snapshot_revision": 1}, generation=gen, now=1.0)
        tracker.record_poll_failure("Connection lost", generation=gen, now=2.0)
        self.assertTrue(tracker.snapshot["stale"])
        self.assertFalse(tracker.should_poll(now=2.2))
        self.assertTrue(tracker.should_poll(now=2.5))

    def test_non_retryable_poll_failure_stops_observation(self) -> None:
        tracker = jobs.ObservationTracker(grace_seconds=10.0, base_interval=0.5)
        gen = tracker.start(_JOB_A, now=1.0)
        tracker.record_snapshot({"job_id": _JOB_A, "state": "running", "snapshot_revision": 1}, generation=gen, now=1.0)
        tracker.record_poll_failure("Forbidden", generation=gen, now=2.0, stop=True)
        self.assertFalse(tracker.observing)
        self.assertTrue(tracker.snapshot["stale"])
        self.assertEqual(tracker.last_error, "Forbidden")


class BridgeCloseListenerTests(unittest.TestCase):
    def test_close_notifies_disconnect_listeners_once(self) -> None:
        events: list[str | None] = []
        b = Bridge()
        b.add_listener(on_disconnect=events.append)
        fake_proc = mock.MagicMock()
        fake_proc.stdin = mock.MagicMock()
        fake_proc.stdout = mock.MagicMock()
        b._proc = fake_proc

        b.close()
        b.close()  # second close on already-closed bridge must not duplicate

        self.assertEqual(events, [None])
        fake_proc.stdin.close.assert_called_once()
        fake_proc.stdout.close.assert_called_once()


class HelperJobDispatchTests(unittest.TestCase):
    def test_helper_job_revalidates_on_transport_error_and_remembers_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = EndpointProfile(
                root=Path(tmp) / "install",
                data_root=Path(tmp) / "data",
                storage=Path(tmp) / "storage",
            )
            fake_client = mock.MagicMock()
            fake_client.job.side_effect = [
                TransportError("dropped"),
                {"job_id": _JOB_A, "state": "running", "snapshot_revision": 1},
            ]
            session = helper.HelperSession(profile=profile, client=fake_client)

            with mock.patch.object(helper, "revalidate", return_value={"api_version": "1.0"}) as mock_reval:
                resp = helper.handle_frame(session, {"id": 1, "op": "job", "params": {"job_id": _JOB_A}})

            self.assertTrue(resp["ok"])
            self.assertEqual(resp["data"]["job_id"], _JOB_A)
            mock_reval.assert_called_once_with(fake_client)
            self.assertEqual(jobs.recent(active_slot(profile)), [_JOB_A])

            recent_resp = helper.handle_frame(session, {"id": 2, "op": "recent_jobs", "params": {}})
            self.assertTrue(recent_resp["ok"])
            self.assertEqual(recent_resp["data"]["job_ids"], [_JOB_A])

    def test_helper_job_foreign_and_missing_do_not_remember_and_return_identical_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = EndpointProfile(
                root=Path(tmp) / "install",
                data_root=Path(tmp) / "data",
                storage=Path(tmp) / "storage",
            )
            fake_client = mock.MagicMock()
            fake_client.job.side_effect = [
                ApiError(403, "forbidden", False, "corr_" + "1" * 32),
                ApiError(404, "not_found", False, "corr_" + "2" * 32),
            ]
            session = helper.HelperSession(profile=profile, client=fake_client)

            resp_403 = helper.handle_frame(session, {"id": 1, "op": "job", "params": {"job_id": _JOB_FOREIGN}})
            resp_404 = helper.handle_frame(session, {"id": 2, "op": "job", "params": {"job_id": _JOB_MISSING}})

            self.assertFalse(resp_403["ok"])
            self.assertFalse(resp_404["ok"])
            self.assertEqual(resp_403["error"], resp_404["error"])
            self.assertNotIn(_JOB_FOREIGN, json.dumps(resp_403))
            self.assertEqual(jobs.recent(active_slot(profile)), [])

    def test_helper_cancel_never_replays_on_transport_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = EndpointProfile(
                root=Path(tmp) / "install",
                data_root=Path(tmp) / "data",
                storage=Path(tmp) / "storage",
            )
            fake_client = mock.MagicMock()
            fake_client.cancel.side_effect = TransportError("dropped")
            session = helper.HelperSession(profile=profile, client=fake_client)

            with mock.patch.object(helper, "revalidate") as mock_reval:
                resp = helper.handle_frame(session, {"id": 1, "op": "cancel_job", "params": {"job_id": _JOB_A}})

            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error"]["category"], "transport")
            mock_reval.assert_not_called()
            fake_client.cancel.assert_called_once_with(_JOB_A)


if __name__ == "__main__":
    unittest.main()
