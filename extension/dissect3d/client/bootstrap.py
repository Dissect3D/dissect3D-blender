# SPDX-FileCopyrightText: 2026 Patompongbig
# SPDX-License-Identifier: GPL-3.0-or-later
"""Find the local Dissect3D installation and run permitted CLI commands."""

import json
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

MAX_INSTALL_METADATA_BYTES = 4096
DEFAULT_CLI_TIMEOUT = 30.0

_ALLOWED_SUBCOMMANDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("config", "show"),
        ("config", "get"),
        ("config", "set"),
        ("config", "unset"),
        ("auth", "setup"),
        ("auth", "authorize"),
        ("auth", "verify-trust"),
        ("auth", "revoke"),
        ("auth", "status"),
        ("engine", "start"),
        ("engine", "status"),
        ("engine", "info"),
        ("engine", "stop"),
        ("engine", "check-updates"),
    }
)


class InstallDiscoveryError(RuntimeError):
    """Base error for Dissect3D installation discovery."""


class MissingInstallError(InstallDiscoveryError):
    """Raised when the canonical per-user installation is missing or incomplete."""


class InvalidInstallOverrideError(InstallDiscoveryError):
    """Raised when an explicit installation override path is invalid or incomplete."""


class CliExecutionError(RuntimeError):
    """Base error for allowlisted CLI subprocess invocations."""


class CliCommandNotAllowedError(CliExecutionError, ValueError):
    """Raised when a CLI invocation is not in the non-secret JSON allowlist."""


class CliTimeoutError(CliExecutionError):
    """Raised when a CLI subprocess exceeds its finite deadline."""


class CliProtocolError(CliExecutionError):
    """Raised when a CLI subprocess does not return a valid JSON object."""


class CliCommandError(CliExecutionError):
    """Raised when an allowlisted CLI command exits with a structured failure."""

    def __init__(
        self,
        *,
        returncode: int,
        category: str,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.returncode = returncode
        self.category = category
        self.error_message = message
        self.payload = payload
        super().__init__(f"Dissect3D CLI failed ({category}, exit {returncode})")


def _validate_absolute_base(raw: str | None) -> Path | None:
    """Validate an environment base path is non-empty, absolute, and free of '..'."""
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    return candidate


def _canonical_install_root() -> Path:
    """Return the platform-specific per-user install root used by Dissect3D."""
    if sys.platform == "win32":
        base = _validate_absolute_base(os.environ.get("LOCALAPPDATA"))
        if base is None:
            raise MissingInstallError("LOCALAPPDATA is missing or invalid")
        return base / "Dissect3D"
    if sys.platform == "darwin":
        base = _validate_absolute_base(os.environ.get("HOME"))
        if base is None:
            raise MissingInstallError("HOME is missing or invalid")
        return base / "Library" / "Application Support" / "Dissect3D"
    if sys.platform.startswith("linux"):
        xdg = _validate_absolute_base(os.environ.get("XDG_DATA_HOME"))
        if xdg is not None:
            return xdg / "dissect3d"
        home = _validate_absolute_base(os.environ.get("HOME"))
        if home is None:
            raise MissingInstallError("HOME is missing or invalid")
        return home / ".local" / "share" / "dissect3d"
    raise MissingInstallError("Unsupported platform for canonical Dissect3D installation")


def default_engine_data_root() -> Path:
    """Mirror the native CLI default for an independently started engine."""
    return _canonical_install_root() / ("engine" if sys.platform.startswith("linux") else "Engine")


def _binary_names() -> tuple[str, str]:
    """Return the platform-specific CLI and engine executable filenames."""
    if sys.platform == "win32":
        return ("dissect3d.exe", "dissect3d-engine.exe")
    return ("dissect3d", "dissect3d-engine")


def _resolve_binaries(install_root: Path, error_cls: type[InstallDiscoveryError]) -> tuple[Path, Path]:
    """Verify the install root directory and its matched CLI/engine sibling binaries."""
    if not install_root.is_dir():
        raise error_cls("Dissect3D installation directory does not exist")
    cli_name, engine_name = _binary_names()
    bin_dir = install_root / "bin"
    cli_path = bin_dir / cli_name
    engine_path = bin_dir / engine_name
    if not cli_path.is_file() or not engine_path.is_file():
        raise error_cls("Dissect3D installation is missing required CLI or engine binary")
    return (cli_path, engine_path)


def resolve_install(override: Path | None = None) -> tuple[Path, Path]:
    """Discover the matched (cli, engine) binaries without spawning or writing."""
    if override is not None:
        if not isinstance(override, Path) or not str(override) or not override.is_absolute() or ".." in override.parts:
            raise InvalidInstallOverrideError("Explicit installation override must be an absolute path")
        return _resolve_binaries(override, InvalidInstallOverrideError)
    return _resolve_binaries(_canonical_install_root(), MissingInstallError)


def read_install_metadata(install_root: Path) -> dict[str, Any] | None:
    """Read bounded install.json metadata if present; return None if absent or invalid."""
    receipt_path = install_root / "install.json"
    try:
        if not receipt_path.is_file():
            return None
        with receipt_path.open("rb") as handle:
            raw = handle.read(MAX_INSTALL_METADATA_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_INSTALL_METADATA_BYTES:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _validate_cli_invocation(
    cli: Path,
    config: Path,
    args: tuple[str, ...],
    timeout: float,
) -> None:
    """Validate executable, dedicated config path, finite timeout, and command allowlist."""
    if not isinstance(cli, Path) or not cli.is_absolute() or not cli.is_file():
        raise CliExecutionError("CLI path must be an existing absolute file")
    if not isinstance(config, Path) or not config.is_absolute():
        raise CliExecutionError("DISSECT3D_CONFIG_FILE path must be absolute")
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise CliExecutionError("CLI timeout must be a positive finite number")
    if not isinstance(args, tuple) or len(args) < 2 or not all(isinstance(a, str) and "\x00" not in a for a in args):
        raise CliCommandNotAllowedError("CLI command is not allowlisted")
    if (args[0], args[1]) not in _ALLOWED_SUBCOMMANDS:
        raise CliCommandNotAllowedError(f"CLI command '{args[0]} {args[1]}' is not allowlisted")


def _build_child_env(config: Path, *, online: bool) -> dict[str, str]:
    """Use the dedicated config and disable update checks when offline."""
    env = dict(os.environ)
    env["DISSECT3D_CONFIG_FILE"] = str(config)
    if online:
        env.pop("DISSECT3D_NO_UPDATE_CHECK", None)
    else:
        env["DISSECT3D_NO_UPDATE_CHECK"] = "1"
    return env


def configure_profile(
    cli: Path,
    config: Path,
    *,
    data_root: Path,
    engine_binary: Path,
    online: bool,
    timeout: float = DEFAULT_CLI_TIMEOUT,
) -> None:
    """Persist connection.data_root and connection.engine_binary on the dedicated profile."""
    if not data_root.is_absolute():
        raise CliExecutionError("connection.data_root must be an absolute path")
    if not engine_binary.is_absolute():
        raise CliExecutionError("connection.engine_binary must be an absolute path")
    run_cli(cli, config, ("config", "set", "connection.data_root", str(data_root)), online=online, timeout=timeout)
    run_cli(
        cli,
        config,
        ("config", "set", "connection.engine_binary", str(engine_binary)),
        online=online,
        timeout=timeout,
    )


def start_engine(
    cli: Path,
    config: Path,
    *,
    online: bool,
    data_root: Path | None = None,
    engine_binary: Path | None = None,
    timeout: float = DEFAULT_CLI_TIMEOUT,
) -> dict[str, Any]:
    """Invoke the native non-interactive `dissect3d engine start` command."""
    return run_cli(
        cli,
        config,
        ("engine", "start"),
        online=online,
        data_root=data_root,
        engine_binary=engine_binary,
        timeout=timeout,
    )


def run_cli(
    cli: Path,
    config: Path,
    args: tuple[str, ...],
    *,
    online: bool,
    data_root: Path | None = None,
    engine_binary: Path | None = None,
    timeout: float = DEFAULT_CLI_TIMEOUT,
) -> dict[str, Any]:
    """Invoke an allowlisted non-secret Dissect3D CLI command with --json --non-interactive."""
    _validate_cli_invocation(cli, config, args, timeout)

    if data_root is not None:
        if not data_root.is_absolute():
            raise CliExecutionError("connection.data_root must be an absolute path")
        run_cli(
            cli,
            config,
            ("config", "set", "connection.data_root", str(data_root)),
            online=online,
            timeout=timeout,
        )
    if engine_binary is not None:
        if not engine_binary.is_absolute():
            raise CliExecutionError("connection.engine_binary must be an absolute path")
        run_cli(
            cli,
            config,
            ("config", "set", "connection.engine_binary", str(engine_binary)),
            online=online,
            timeout=timeout,
        )

    argv = [str(cli), "--json", "--non-interactive", *args]
    env = _build_child_env(config, online=online)

    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            shell=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise CliTimeoutError("Dissect3D CLI command timed out") from exc
    except OSError as exc:
        raise CliExecutionError("Dissect3D CLI could not be started") from exc

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise CliProtocolError(f"Dissect3D CLI returned invalid JSON (exit {proc.returncode})") from exc

    if not isinstance(payload, dict):
        raise CliProtocolError(f"Dissect3D CLI returned non-object JSON (exit {proc.returncode})")

    if proc.returncode != 0 or payload.get("ok") is False:
        err = payload.get("error")
        category = (
            err.get("category") if isinstance(err, dict) and isinstance(err.get("category"), str) else "cli_error"
        )
        message = err.get("message") if isinstance(err, dict) and isinstance(err.get("message"), str) else ""
        raise CliCommandError(
            returncode=proc.returncode,
            category=category,
            message=message,
            payload=payload,
        )

    return payload
