# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Keep recent jobs for each connection and track the selected job while it is visible."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from ..client.upstream import ApiError, ClientError

MAX_RECENT_JOBS = 20
UNAVAILABLE_JOB_MESSAGE = "Job is unavailable."
ACTIVE_STATES = frozenset({"queued", "running", "cancel_requested"})
TERMINAL_STATES = frozenset({"succeeded", "partial", "failed", "canceled", "interrupted"})

_JOB_ID_RE = re.compile(r"^job_[0-9a-f]{32}$")
_RECENT_FILENAME = "recent_jobs.json"


class JobUnavailableError(ClientError):
    """Raised when a job is missing or belongs to another creator without leaking metadata."""


def _validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("Invalid job identifier")
    return job_id


def is_job_unavailable(exc: BaseException) -> bool:
    """Treat missing jobs and jobs owned by another client as equally unavailable."""
    if not isinstance(exc, ApiError):
        return False
    if exc.status == 404:
        return True
    if exc.status == 403 and (exc.correlation_id is not None or exc.code != "forbidden"):
        return True
    return False


def map_job_error(exc: BaseException) -> BaseException:
    """Map foreign and missing job errors to an identical unavailable error."""
    if is_job_unavailable(exc):
        return JobUnavailableError(UNAVAILABLE_JOB_MESSAGE)
    return exc


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path.parent, 0o700)
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".tmp_", suffix=".json") as handle:
            tmp_path = Path(handle.name)
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def recent(slot: Path) -> list[str]:
    """Return deduplicated recent job IDs (most recent first) scoped to the verified slot."""
    path = slot / _RECENT_FILENAME
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    raw_ids = data.get("job_ids") if isinstance(data, dict) else None
    if not isinstance(raw_ids, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_ids:
        if isinstance(item, str) and _JOB_ID_RE.fullmatch(item) and item not in seen:
            seen.add(item)
            result.append(item)
            if len(result) >= MAX_RECENT_JOBS:
                break
    return result


def remember(slot: Path, job_id: str) -> None:
    """Atomically record a verified or successfully looked-up job ID in the slot's recent list."""
    clean_id = _validate_job_id(job_id)
    existing = [item for item in recent(slot) if item != clean_id]
    updated = [clean_id, *existing][:MAX_RECENT_JOBS]
    _atomic_write_json(slot / _RECENT_FILENAME, {"job_ids": updated})


def _copy_stage(previous: dict[str, Any] | None, key: str, default: dict[str, Any]) -> dict[str, Any]:
    if previous is not None and isinstance(previous.get(key), dict):
        return dict(previous[key])
    return dict(default)


def apply_snapshot(previous: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge an engine job snapshot into a 4-stage observation dict without reverting terminal or newer state."""
    if not isinstance(incoming, dict):
        raise ValueError("Job snapshot must be a JSON object")

    prev_rev = previous.get("snapshot_revision") if previous is not None else None
    inc_rev = incoming.get("snapshot_revision")
    prev_state = previous.get("state") if previous is not None else None
    inc_state = incoming.get("state")

    # Late poll responses must not replace a newer or terminal observation.
    if previous is not None:
        if isinstance(prev_rev, int) and isinstance(inc_rev, int) and inc_rev < prev_rev:
            return _copy_observation(previous)
        if prev_state in TERMINAL_STATES and inc_state not in TERMINAL_STATES:
            return _copy_observation(previous)

    blockers = list(incoming.get("blockers")) if isinstance(incoming.get("blockers"), list) else []
    findings = (
        list(incoming.get("validation_findings")) if isinstance(incoming.get("validation_findings"), list) else []
    )
    cancel_requested = bool(incoming.get("cancel_requested", False)) or inc_state == "cancel_requested"
    revision = inc_rev if isinstance(inc_rev, int) else (prev_rev if isinstance(prev_rev, int) else 0)
    phase = incoming.get("phase")
    progress = incoming.get("progress")
    outcome = dict(incoming["outcome"]) if isinstance(incoming.get("outcome"), dict) else incoming.get("outcome")
    result_id = incoming.get("result_id")
    if result_id is None:
        result_ids = incoming.get("result_ids")
        if isinstance(result_ids, list) and result_ids and isinstance(result_ids[0], str):
            result_id = result_ids[0]

    execution = {
        "state": inc_state,
        "phase": phase,
        "progress": progress,
        "cancel_requested": cancel_requested,
        "blockers": blockers,
        "validation_findings": findings,
        "snapshot_revision": revision,
        "outcome": outcome,
    }

    return {
        "job_id": incoming.get("job_id") or (previous.get("job_id") if previous is not None else None),
        "state": inc_state,
        "phase": phase,
        "progress": progress,
        "cancel_requested": cancel_requested,
        "blockers": list(blockers),
        "validation_findings": list(findings),
        "snapshot_revision": revision,
        "outcome": outcome,
        "result_id": result_id,
        "stale": False,
        "submission": _copy_stage(previous, "submission", {"state": "accepted"}),
        "execution": execution,
        "save": _copy_stage(previous, "save", {"state": "idle"}),
        "import": _copy_stage(previous, "import", {"state": "idle"}),
    }


def _copy_observation(obs: dict[str, Any]) -> dict[str, Any]:
    copied = dict(obs)
    for stage in ("submission", "execution", "save", "import"):
        if isinstance(obs.get(stage), dict):
            copied[stage] = dict(obs[stage])
    if isinstance(obs.get("blockers"), list):
        copied["blockers"] = list(obs["blockers"])
    if isinstance(obs.get("validation_findings"), list):
        copied["validation_findings"] = list(obs["validation_findings"])
    return copied


def mark_stale(obs: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the observation marked stale after connection loss."""
    copied = _copy_observation(obs)
    copied["stale"] = True
    return copied


@dataclass
class ObservationTracker:
    """Tracks job observation independently from connection and save lifetimes."""

    grace_seconds: float = 2.0
    base_interval: float = 0.5
    max_backoff: float = 8.0
    job_id: str | None = None
    observing: bool = False
    paused_for_visibility: bool = False
    snapshot: dict[str, Any] | None = None
    unavailable_message: str | None = None
    last_error: str | None = None
    generation: int = 0
    last_drawn_at: float | None = None
    consecutive_failures: int = 0
    next_poll_at: float = 0.0

    def start(self, job_id: str, *, now: float) -> int:
        """Start observing a job ID and return the new observation generation."""
        self.generation += 1
        self.job_id = job_id
        self.observing = True
        self.paused_for_visibility = False
        self.snapshot = None
        self.unavailable_message = None
        self.last_error = None
        self.last_drawn_at = now
        self.consecutive_failures = 0
        self.next_poll_at = now
        return self.generation

    def mark_drawn(self, *, now: float) -> None:
        """Renew visibility timestamp when the Jobs panel body is actually drawn."""
        self.last_drawn_at = now
        if self.paused_for_visibility:
            self.paused_for_visibility = False
            self.observing = True
            self.next_poll_at = now

    def is_expired(self, *, now: float) -> bool:
        """Return True when the Jobs view has missed redraws past the grace interval."""
        if not self.observing or self.last_drawn_at is None:
            return False
        return (now - self.last_drawn_at) > self.grace_seconds

    def stop(self) -> None:
        """Stop polling and invalidate pending observation callbacks without mutating engine jobs."""
        self.observing = False
        self.paused_for_visibility = False
        self.generation += 1

    def on_load_pre(self) -> None:
        """Detach observation on file load without affecting connection or independent saves."""
        self.stop()

    def on_disconnect(self) -> None:
        """Stop polling on disconnect and mark any retained observation stale."""
        self.stop()
        if self.snapshot is not None:
            self.snapshot = mark_stale(self.snapshot)

    def reset(self) -> None:
        """Reset all observation state."""
        self.stop()
        self.job_id = None
        self.snapshot = None
        self.unavailable_message = None
        self.last_error = None
        self.last_drawn_at = None
        self.consecutive_failures = 0
        self.next_poll_at = 0.0

    def record_snapshot(self, incoming: dict[str, Any], *, generation: int, now: float) -> bool:
        """Apply an incoming job snapshot if it matches the active observation generation."""
        if generation != self.generation:
            return False
        if not self.observing and self.snapshot is None:
            return False
        self.snapshot = apply_snapshot(self.snapshot, incoming)
        self.unavailable_message = None
        self.last_error = None
        self.consecutive_failures = 0
        if self.snapshot.get("state") in TERMINAL_STATES:
            self.observing = False
        else:
            self.next_poll_at = now + self.base_interval
        return True

    def record_poll_failure(
        self,
        error_message: str,
        *,
        generation: int,
        now: float,
        unavailable: bool = False,
        stop: bool = False,
    ) -> bool:
        """Record a poll error, marking retained state stale and backing off, or stopping if unavailable/fatal."""
        if generation != self.generation:
            return False
        if unavailable:
            self.unavailable_message = error_message
            self.snapshot = None
            self.last_error = None
            self.stop()
            return True
        self.last_error = error_message
        if self.snapshot is not None:
            self.snapshot = mark_stale(self.snapshot)
        if stop:
            self.stop()
            return True
        self.consecutive_failures += 1
        delay = min(self.base_interval * (2 ** min(self.consecutive_failures - 1, 6)), self.max_backoff)
        self.next_poll_at = now + delay
        return True

    def should_poll(self, *, now: float) -> bool:
        """Return True if observation is active, visible within grace, and due for a poll."""
        if not self.observing:
            return False
        if self.is_expired(now=now):
            self.stop()
            self.paused_for_visibility = True
            return False
        return now >= self.next_poll_at
