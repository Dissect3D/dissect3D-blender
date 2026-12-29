# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Locate a local Dissect3D installation and connect to its engine."""

from .bootstrap import (
    CliCommandError,
    CliCommandNotAllowedError,
    CliExecutionError,
    CliProtocolError,
    CliTimeoutError,
    InvalidInstallOverrideError,
    InstallDiscoveryError,
    MissingInstallError,
    configure_profile,
    read_install_metadata,
    resolve_install,
    run_cli,
)
from .upstream import (
    ApiError,
    Client,
    ClientError,
    Incompatible,
    TransportError,
    UncertainRequest,
    encode_request,
)

__all__ = [
    "ApiError",
    "Client",
    "ClientError",
    "CliCommandError",
    "CliCommandNotAllowedError",
    "CliExecutionError",
    "CliProtocolError",
    "CliTimeoutError",
    "Incompatible",
    "InvalidInstallOverrideError",
    "InstallDiscoveryError",
    "MissingInstallError",
    "TransportError",
    "UncertainRequest",
    "configure_profile",
    "encode_request",
    "read_install_metadata",
    "resolve_install",
    "run_cli",
]
