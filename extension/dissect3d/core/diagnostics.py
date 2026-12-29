# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Redacted diagnostic summary builder free of paths, credentials, images, and scene data."""

from dataclasses import dataclass
import json
import re
from typing import Any

_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_LABEL = re.compile(r"^[A-Za-z0-9._ -]{1,64}$")
_PROFILE_ID = re.compile(r"^result_publication\.[A-Za-z0-9._-]{1,64}$")
_CORRELATION_PATTERNS = {
    "result_id": re.compile(r"^res_[0-9a-f]{32}$"),
    "job_id": re.compile(r"^job_[0-9a-f]{32}$"),
    "attempt_id": re.compile(r"^att_[0-9a-f]{32}$"),
    "publication_id": re.compile(r"^pub_[0-9a-f]{32}$"),
}


@dataclass(frozen=True)
class DiagnosticInput:
    """Allowlisted non-sensitive fields for a user-triggered diagnostic summary."""

    extension_version: str
    blender_version: str
    blender_build: str
    os_name: str
    arch: str
    capabilities: tuple[str, ...]
    stage: str
    error_category: str | None = None
    profile: str | None = None
    result_id: str | None = None
    job_id: str | None = None
    attempt_id: str | None = None
    publication_id: str | None = None
    online_access: bool | None = None
    engine_version: str | None = None
    cli_version: str | None = None
    endpoint_kind: str | None = None
    error_code: str | None = None
    correlation_id: str | None = None


def _allow(value: str | None, pattern: re.Pattern[str]) -> str | None:
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return None


def format_diagnostic_summary(info: DiagnosticInput) -> str:
    """Serialize only allowlisted non-sensitive diagnostic fields as formatted JSON."""
    payload: dict[str, Any] = {
        "extension_version": _allow(info.extension_version, _SAFE_VALUE) or "unknown",
        "blender_version": _allow(info.blender_version, _SAFE_VALUE) or "unknown",
        "blender_build": _allow(info.blender_build, _SAFE_VALUE) or "unknown",
        "os": _allow(info.os_name, _SAFE_VALUE) or "unknown",
        "arch": _allow(info.arch, _SAFE_VALUE) or "unknown",
        "capabilities": [cap for cap in info.capabilities if _allow(cap, _SAFE_VALUE)],
        "stage": _allow(info.stage, _SAFE_LABEL) or "unknown",
        "status": "error" if info.error_category else "ok",
    }
    if error_category := _allow(info.error_category, _SAFE_LABEL):
        payload["error_category"] = error_category
    if profile := _allow(info.profile, _PROFILE_ID):
        payload["profile"] = profile
    for key, pattern in _CORRELATION_PATTERNS.items():
        if safe := _allow(getattr(info, key), pattern):
            payload[key] = safe
    if isinstance(info.online_access, bool):
        payload["online_access"] = info.online_access
    for field_name in ("engine_version", "cli_version", "endpoint_kind", "error_code", "correlation_id"):
        if safe := _allow(getattr(info, field_name), _SAFE_VALUE):
            payload[field_name] = safe
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def should_show_update_hint(info: dict[str, Any] | None) -> bool:
    """Return True only when cached info.update_status.check_state is 'update_available'."""
    if not isinstance(info, dict):
        return False
    update = info.get("update_status")
    return isinstance(update, dict) and update.get("check_state") == "update_available"
