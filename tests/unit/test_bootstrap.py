"""Check installation discovery, executable selection, and command arguments."""

from dataclasses import FrozenInstanceError
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import extension_path  # noqa: F401

from dissect3d.client.bootstrap import (
    CliCommandError,
    CliCommandNotAllowedError,
    CliTimeoutError,
    InvalidInstallOverrideError,
    MissingInstallError,
    configure_profile,
    default_engine_data_root,
    read_install_metadata,
    resolve_install,
    run_cli,
)
from dissect3d.core.connection import EndpointProfile, resolve_install as core_resolve_install


def _make_install(root: Path, *, include_cli: bool = True, include_engine: bool = True, windows: bool = False) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".exe" if windows else ""
    if include_cli:
        (bin_dir / f"dissect3d{suffix}").write_bytes(b"cli")
    if include_engine:
        (bin_dir / f"dissect3d-engine{suffix}").write_bytes(b"engine")
    return root


class EndpointProfileTests(unittest.TestCase):
    def test_endpoint_profile_is_frozen_and_defaults_to_local_managed(self):
        profile = EndpointProfile(
            root=Path("/tmp/install"),
            data_root=Path("/tmp/data"),
            storage=Path("/tmp/storage"),
        )
        self.assertEqual(profile.kind, "local_managed")
        with self.assertRaises(FrozenInstanceError):
            profile.kind = "remote_https"  # type: ignore[misc]

    def test_core_reexports_resolve_install(self):
        self.assertIs(core_resolve_install, resolve_install)


class InstallDiscoveryTests(unittest.TestCase):
    def test_cli_default_engine_data_is_independent_of_blender_storage(self):
        base = Path.cwd()
        for platform, env, relative in (
            ("win32", "LOCALAPPDATA", "Dissect3D/Engine"),
            ("darwin", "HOME", "Library/Application Support/Dissect3D/Engine"),
            ("linux", "XDG_DATA_HOME", "dissect3d/engine"),
        ):
            with (
                self.subTest(platform=platform),
                mock.patch("sys.platform", platform),
                mock.patch.dict(os.environ, {env: str(base)}),
            ):
                self.assertEqual(default_engine_data_root(), base / relative)

    def test_canonical_windows_install_root_with_spaces_and_unicode(self):
        with tempfile.TemporaryDirectory() as tmp:
            local_app_data = Path(tmp) / "User Data 🧪"
            install_root = _make_install(local_app_data / "Dissect3D", windows=True)
            with (
                mock.patch("dissect3d.client.bootstrap.sys.platform", "win32"),
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_data)}, clear=True),
            ):
                cli, engine = resolve_install()
            self.assertEqual(cli, install_root / "bin" / "dissect3d.exe")
            self.assertEqual(engine, install_root / "bin" / "dissect3d-engine.exe")
            self.assertTrue(cli.is_absolute())
            self.assertTrue(engine.is_absolute())

    def test_canonical_macos_and_linux_install_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "Space Base"
            mac_home = base / "mac_home"
            mac_root = _make_install(mac_home / "Library" / "Application Support" / "Dissect3D", windows=False)
            with (
                mock.patch("dissect3d.client.bootstrap.sys.platform", "darwin"),
                mock.patch.dict(os.environ, {"HOME": str(mac_home)}, clear=True),
            ):
                cli, engine = resolve_install()
            self.assertEqual(cli, mac_root / "bin" / "dissect3d")
            self.assertEqual(engine, mac_root / "bin" / "dissect3d-engine")

            linux_home = base / "linux_home"
            linux_xdg = base / "xdg_data"
            home_root = _make_install(linux_home / ".local" / "share" / "dissect3d", windows=False)
            xdg_root = _make_install(linux_xdg / "dissect3d", windows=False)

            with (
                mock.patch("dissect3d.client.bootstrap.sys.platform", "linux"),
                mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(linux_xdg), "HOME": str(linux_home)}, clear=True),
            ):
                cli, _ = resolve_install()
            self.assertEqual(cli, xdg_root / "bin" / "dissect3d")

            # Relative or empty XDG_DATA_HOME falls back to HOME/.local/share/dissect3d
            for bad_xdg in ("", "relative/xdg"):
                with (
                    mock.patch("dissect3d.client.bootstrap.sys.platform", "linux"),
                    mock.patch.dict(os.environ, {"XDG_DATA_HOME": bad_xdg, "HOME": str(linux_home)}, clear=True),
                ):
                    cli, _ = resolve_install()
                self.assertEqual(cli, home_root / "bin" / "dissect3d")

    def test_explicit_override_takes_strict_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            windows = os.name == "nt"
            canonical = _make_install(base / "canonical" / "Dissect3D", windows=windows)
            override = _make_install(base / "override install α", windows=windows)
            env = {"LOCALAPPDATA": str(base / "canonical"), "XDG_DATA_HOME": str(base / "canonical"), "HOME": str(base)}
            with mock.patch.dict(os.environ, env, clear=True):
                cli, engine = resolve_install(override)
            self.assertEqual(cli.parent.parent, override)
            self.assertNotEqual(cli.parent.parent, canonical)
            self.assertTrue(cli.is_file())
            self.assertTrue(engine.is_file())

    def test_missing_canonical_install_raises_missing_install_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_base = Path(tmp) / "empty"
            empty_base.mkdir()
            env = {"LOCALAPPDATA": str(empty_base), "XDG_DATA_HOME": str(empty_base), "HOME": str(empty_base)}
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(MissingInstallError):
                    resolve_install()

    def test_broken_override_is_distinguished_and_never_falls_back_to_canonical(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            windows = os.name == "nt"
            _make_install(base / "canonical" / "Dissect3D", windows=windows)
            _make_install(base / "canonical" / "dissect3d", windows=windows)
            _make_install(base / "canonical" / "Library" / "Application Support" / "Dissect3D", windows=windows)
            env = {
                "LOCALAPPDATA": str(base / "canonical"),
                "XDG_DATA_HOME": str(base / "canonical"),
                "HOME": str(base / "canonical"),
            }

            missing_override = base / "does-not-exist"
            relative_override = Path("relative/override")
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(InvalidInstallOverrideError):
                    resolve_install(missing_override)
                with self.assertRaises(InvalidInstallOverrideError):
                    resolve_install(relative_override)

    def test_incomplete_binary_pairs_fail_for_canonical_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            windows = os.name == "nt"
            no_engine = _make_install(base / "no_engine", include_cli=True, include_engine=False, windows=windows)
            no_cli = _make_install(base / "no_cli", include_cli=False, include_engine=True, windows=windows)

            with self.assertRaises(InvalidInstallOverrideError):
                resolve_install(no_engine)
            with self.assertRaises(InvalidInstallOverrideError):
                resolve_install(no_cli)

            canon_base = base / "canon_incomplete"
            _make_install(canon_base / "Dissect3D", include_cli=True, include_engine=False, windows=True)
            with (
                mock.patch("dissect3d.client.bootstrap.sys.platform", "win32"),
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(canon_base)}, clear=True),
            ):
                with self.assertRaises(MissingInstallError):
                    resolve_install()

    def test_install_json_metadata_is_bounded_and_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(read_install_metadata(root))

            (root / "install.json").write_text(
                json.dumps({"install_source": "installer", "version": "0.1.0"}), encoding="utf-8"
            )
            self.assertEqual(read_install_metadata(root), {"install_source": "installer", "version": "0.1.0"})

            (root / "install.json").write_text("{not json", encoding="utf-8")
            self.assertIsNone(read_install_metadata(root))

            (root / "install.json").write_text("{" + '"k":"' + ("a" * 5000) + '"}', encoding="utf-8")
            self.assertIsNone(read_install_metadata(root))

    def test_discovery_spawns_nothing_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_install(Path(tmp) / "install", windows=(os.name == "nt"))
            (root / "install.json").write_text('{"install_source":"zip"}', encoding="utf-8")
            before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
            with mock.patch("subprocess.run", side_effect=AssertionError("discovery must not spawn")):
                cli, engine = resolve_install(root)
                meta = read_install_metadata(root)
            after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
            self.assertEqual(before, after)
            self.assertTrue(cli.is_file() and engine.is_file())
            self.assertEqual(meta, {"install_source": "zip"})


class RunCliTests(unittest.TestCase):
    def _make_paths(self, base: Path) -> tuple[Path, Path, Path, Path]:
        install = _make_install(base / "install with space α", windows=(os.name == "nt"))
        cli = install / "bin" / ("dissect3d.exe" if os.name == "nt" else "dissect3d")
        engine = install / "bin" / ("dissect3d-engine.exe" if os.name == "nt" else "dissect3d-engine")
        config = base / "profile slot" / "client.json"
        data_root = base / "engine data"
        return cli, engine, config, data_root

    def test_offline_env_and_ambient_config_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, _, config, _ = self._make_paths(Path(tmp))
            ambient_sentinel = str(Path(tmp) / "AMBIENT_PROFILE_728.json")
            seen: dict[str, object] = {}

            def fake_run(argv, **kwargs):
                seen["argv"] = argv
                seen["env"] = kwargs["env"]
                seen["shell"] = kwargs["shell"]
                seen["timeout"] = kwargs["timeout"]
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"cli_output_version": "1.0", "ok": True, "data": {"started": True}}),
                    stderr="",
                )

            with (
                mock.patch.dict(os.environ, {"DISSECT3D_CONFIG_FILE": ambient_sentinel}, clear=False),
                mock.patch("dissect3d.client.bootstrap.subprocess.run", side_effect=fake_run),
            ):
                result = run_cli(cli, config, ("engine", "start"), online=False)
                self.assertEqual(os.environ["DISSECT3D_CONFIG_FILE"], ambient_sentinel)
                self.assertNotIn("DISSECT3D_NO_UPDATE_CHECK", os.environ)

            self.assertEqual(seen["argv"], [str(cli), "--json", "--non-interactive", "engine", "start"])
            self.assertFalse(seen["shell"])
            self.assertGreater(seen["timeout"], 0)
            child_env = seen["env"]
            assert isinstance(child_env, dict)
            self.assertEqual(child_env["DISSECT3D_CONFIG_FILE"], str(config))
            self.assertEqual(child_env["DISSECT3D_NO_UPDATE_CHECK"], "1")
            self.assertEqual(result["ok"], True)

    def test_online_true_does_not_set_no_update_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, _, config, _ = self._make_paths(Path(tmp))
            seen_env: dict[str, str] = {}

            def fake_run(argv, **kwargs):
                seen_env.update(kwargs["env"])
                return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}', stderr="")

            with (
                mock.patch.dict(os.environ, {"DISSECT3D_NO_UPDATE_CHECK": "1"}, clear=False),
                mock.patch("dissect3d.client.bootstrap.subprocess.run", side_effect=fake_run),
            ):
                run_cli(cli, config, ("engine", "check-updates"), online=True)

            self.assertNotIn("DISSECT3D_NO_UPDATE_CHECK", seen_env)

    def test_allowlist_rejects_secret_bearing_and_unknown_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, _, config, _ = self._make_paths(Path(tmp))
            disallowed = [
                (),
                ("auth",),
                ("auth", "connection"),
                ("auth", "connection", "--pipe"),
                ("jobs", "submit"),
                ("unknown", "subcmd"),
            ]
            with mock.patch("dissect3d.client.bootstrap.subprocess.run", side_effect=AssertionError("must not spawn")):
                for args in disallowed:
                    with self.assertRaises(CliCommandNotAllowedError):
                        run_cli(cli, config, args, online=False)

    def test_configure_profile_and_setup_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, engine, config, data_root = self._make_paths(Path(tmp))
            calls: list[list[str]] = []

            def fake_run(argv, **kwargs):
                calls.append(argv)
                if argv[3:5] == ["auth", "setup"] and len(calls) == 3:
                    return subprocess.CompletedProcess(
                        argv,
                        3,
                        stdout=json.dumps(
                            {
                                "ok": False,
                                "error": {"category": "engine_unavailable", "message": "not ready"},
                            }
                        ),
                        stderr="",
                    )
                return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}', stderr="")

            with mock.patch("dissect3d.client.bootstrap.subprocess.run", side_effect=fake_run):
                configure_profile(cli, config, data_root=data_root, engine_binary=engine, online=False)
                with self.assertRaises(CliCommandError) as ctx:
                    run_cli(cli, config, ("auth", "setup", "--execution-access"), online=False)
                self.assertEqual(ctx.exception.category, "engine_unavailable")
                self.assertNotIn(str(config), str(ctx.exception))

                recovered = run_cli(
                    cli,
                    config,
                    ("auth", "setup", "--execution-access"),
                    online=False,
                    data_root=data_root,
                    engine_binary=engine,
                )
                self.assertTrue(recovered["ok"])

            self.assertEqual(
                calls[0],
                [str(cli), "--json", "--non-interactive", "config", "set", "connection.data_root", str(data_root)],
            )
            self.assertEqual(
                calls[1],
                [str(cli), "--json", "--non-interactive", "config", "set", "connection.engine_binary", str(engine)],
            )

    def test_timeout_raises_cli_timeout_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli, _, config, _ = self._make_paths(Path(tmp))
            with mock.patch(
                "dissect3d.client.bootstrap.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=[str(cli)], timeout=1.0),
            ):
                with self.assertRaises(CliTimeoutError):
                    run_cli(cli, config, ("engine", "start"), online=False, timeout=1.0)


if __name__ == "__main__":
    unittest.main()
