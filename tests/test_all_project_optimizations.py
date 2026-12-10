from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from devtool.android_integration import android_builder_arguments_for_tasks
from devtool.build_optimization import optimized_build_env, resolve_android_validation_policy, resolve_build_policy
from devtool.config import detect_project_kind, load_project_config
from devtool.execution import wrap_specs_for_chroot
from devtool.generic_progress import GenericProgressTracker
from devtool.models import CommandSpec, ProjectConfig
from devtool.runners import build_specs, build_validation_specs


class ProjectKindDetectionTests(unittest.TestCase):
    def test_detects_all_first_class_project_kinds(self) -> None:
        cases = {
            "node": ("package.json", "{}"),
            "rust": ("Cargo.toml", "[package]\nname='demo'\nversion='0.1.0'\n"),
            "go": ("go.mod", "module example.com/demo\n"),
            "maven": ("pom.xml", "<project/>\n"),
            "cmake": ("CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\n"),
            "meson": ("meson.build", "project('demo', 'c')\n"),
            "make": ("Makefile", "all:\n\t@true\n"),
        }
        for expected, (filename, content) in cases.items():
            with self.subTest(kind=expected), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / filename).write_text(content, encoding="utf-8")
                self.assertEqual(detect_project_kind(root), expected)
                config = load_project_config(str(root), None)
                self.assertEqual(config.kind, expected)
                self.assertEqual(Path(config.project_root), root)


class ResourcePolicyTests(unittest.TestCase):
    def test_desktop_uses_more_parallelism_than_constrained_termux(self) -> None:
        config = ProjectConfig(repo_root=Path("/repo"), kind="rust")
        with (
            patch("devtool.build_optimization.os.cpu_count", return_value=12),
            patch("devtool.build_optimization.available_memory_mb", return_value=16000),
            patch.dict(os.environ, {"HOME": "/home/mike", "PREFIX": ""}, clear=True),
        ):
            desktop = resolve_build_policy(config, "rust")
        with (
            patch("devtool.build_optimization.os.cpu_count", return_value=12),
            patch("devtool.build_optimization.available_memory_mb", return_value=2500),
            patch.dict(os.environ, {
                "HOME": "/data/data/com.termux/files/home",
                "PREFIX": "/data/data/com.termux/files/usr",
                "TERMUX_VERSION": "0.119",
            }, clear=True),
        ):
            termux = resolve_build_policy(config, "rust")
        self.assertEqual(desktop.max_workers, 8)
        self.assertEqual(termux.max_workers, 2)
        self.assertLess(termux.max_workers, desktop.max_workers)

    def test_explicit_worker_limit_wins_and_reaches_tool_environment(self) -> None:
        config = ProjectConfig(repo_root=Path("/repo"), kind="dotnet")
        with patch.dict(os.environ, {"HOME": "/home/mike", "DEVTOOL_MAX_WORKERS": "3"}, clear=True):
            env = optimized_build_env(config, "dotnet")
        self.assertEqual(env["DEVTOOL_MAX_WORKERS"], "3")
        self.assertEqual(env["DOTNET_PROCESSOR_COUNT"], "3")
        self.assertEqual(env["NUGET_XMLDOC_MODE"], "skip")

    def test_chroot_cache_path_uses_guest_home(self) -> None:
        config = ProjectConfig(repo_root=Path("/repo"), kind="node", execution_environment="chroot")
        with (
            patch("devtool.build_optimization.os.cpu_count", return_value=8),
            patch("devtool.build_optimization.available_memory_mb", return_value=6000),
            patch.dict(os.environ, {
                "HOME": "/data/data/com.termux/files/home",
                "PREFIX": "/data/data/com.termux/files/usr",
                "TERMUX_VERSION": "0.119",
                "DEVTOOL_TERMUX_CHROOT_USER": "mike",
                "DEVTOOL_TERMUX_CHROOT_HOME": "/home/mike",
            }, clear=True),
        ):
            policy = resolve_build_policy(config, "node")
        self.assertTrue(str(policy.cache_root).startswith("/home/mike/.cache/devtool/build/repo-"))
        self.assertTrue(str(policy.cache_root).endswith("/chroot/node"))

    def test_chroot_wrapper_exports_runner_resource_environment(self) -> None:
        spec = CommandSpec(
            "build",
            ["cargo", "build"],
            env={"CARGO_BUILD_JOBS": "2", "DEVTOOL_BUILD_CACHE_ROOT": "/home/mike/.cache/devtool"},
        )
        # This is command construction, not a real privileged chroot entry.
        # Keep the broker request and real PrivilegePlan wrapping, supplying
        # only a deterministic qualification fixture at the provider boundary.
        from devtool.privilege import (
            HOST_CHROOT_ENTER, PrivilegePlan, PrivilegePolicy,
            PrivilegeProviderQualification,
        )

        def qualified(request, **kwargs):
            self.assertEqual(request.capability_id, HOST_CHROOT_ENTER)
            self.assertEqual(request.scope, "host")
            self.assertFalse(request.mutation)
            self.assertTrue(kwargs["probe"])
            return PrivilegePlan(
                request=request,
                policy=PrivilegePolicy(),
                selected_provider="sudo",
                qualification=PrivilegeProviderQualification(
                    provider="sudo", state="ready", detail="test-only provider fixture",
                    capability_id=HOST_CHROOT_ENTER,
                ),
                provider_argv_prefix=("sudo", "-n"),
            )

        with (
            patch.dict(os.environ, {"DEVTOOL_CHROOTCTL": "chrootctl"}, clear=False),
            patch("devtool.execution.resolve_privilege_plan", side_effect=qualified) as broker,
        ):
            os.environ.pop("DEVTOOL_CHROOT_SUDO", None)
            wrapped = wrap_specs_for_chroot([spec], "androidos")[0]
        broker.assert_called_once()
        self.assertEqual(wrapped.argv[:8], [
            "sudo", "-n", "chrootctl", "--name", "androidos", "exec", "--", "zsh",
        ])
        self.assertEqual(wrapped.argv[-2], "-lc")
        inner = wrapped.argv[-1]
        self.assertIn("CARGO_BUILD_JOBS=2", inner)
        self.assertIn("DEVTOOL_BUILD_CACHE_ROOT=/home/mike/.cache/devtool", inner)

        with (
            patch.dict(os.environ, {}, clear=False),
            patch("devtool.execution.resolve_privilege_plan", side_effect=PermissionError("provider denied")),
        ):
            os.environ.pop("DEVTOOL_CHROOT_SUDO", None)
            with self.assertRaisesRegex(PermissionError, "provider denied"):
                wrap_specs_for_chroot([spec], "androidos")


    def test_android_validation_defaults_to_phone_safe_profile_in_termux(self) -> None:
        config = ProjectConfig(repo_root=Path("/repo"), kind="android")
        with (
            patch("devtool.build_optimization.os.cpu_count", return_value=8),
            patch("devtool.build_optimization.memory_info_mb", return_value=(4200, 6144)),
            patch.dict(os.environ, {
                "HOME": "/data/data/com.termux/files/home",
                "PREFIX": "/data/data/com.termux/files/usr",
                "TERMUX_VERSION": "0.119",
            }, clear=True),
        ):
            policy = resolve_android_validation_policy(config)

        self.assertTrue(policy.enabled)
        self.assertGreaterEqual(policy.max_workers, 1)
        self.assertLessEqual(policy.max_workers, 8)
        self.assertEqual(policy.cpu_limit, 2)
        self.assertFalse(policy.split_gradle)
        self.assertFalse(policy.no_daemon)
        self.assertTrue(policy.low_priority)
        self.assertGreaterEqual(policy.gradle_heap_mb, 768)
        self.assertEqual(policy.memory_guard_mb, 0)

    def test_android_validation_can_disable_only_the_memory_guard(self) -> None:
        config = ProjectConfig(
            repo_root=Path("/repo"),
            kind="android",
            execution_environment="chroot",
            runner_options={"validation": {"memory_guard_mb": 0}},
        )
        with patch.dict(os.environ, {}, clear=True):
            policy = resolve_android_validation_policy(config)
        self.assertTrue(policy.enabled)
        self.assertEqual(policy.memory_guard_mb, 0)

    def test_android_validation_memory_guard_env_zero_disables_guard(self) -> None:
        config = ProjectConfig(repo_root=Path("/repo"), kind="android", execution_environment="chroot")
        with patch.dict(os.environ, {"DEVTOOL_VALIDATION_MEMORY_GUARD_MB": "0"}, clear=True):
            policy = resolve_android_validation_policy(config)
        self.assertTrue(policy.enabled)
        self.assertEqual(policy.memory_guard_mb, 0)


class FirstClassRunnerPlanningTests(unittest.TestCase):
    def test_node_uses_incremental_install_and_package_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(json.dumps({
                "name": "demo",
                "scripts": {"build": "vite build", "test": "vitest run", "lint": "eslint ."},
            }), encoding="utf-8")
            (root / "package-lock.json").write_text("{}", encoding="utf-8")
            config = ProjectConfig(repo_root=root, project_root=str(root), kind="node")
            specs = build_validation_specs(config)
        self.assertEqual([spec.name for spec in specs], ["restore", "build", "test", "lint"])
        self.assertEqual(specs[0].argv[0:2], ["npm", "install"])
        self.assertIn("--prefer-offline", specs[0].argv)
        self.assertEqual(specs[1].argv, ["npm", "run", "build"])
        self.assertTrue(all(spec.metadata["validation_scope"] == "node-incremental" for spec in specs))

    def test_rust_coalesces_build_and_test_and_preserves_incremental_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp, "DEVTOOL_MAX_WORKERS": "2"}, clear=False):
            root = Path(tmp)
            (root / "Cargo.toml").write_text("[package]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8")
            (root / "Cargo.lock").write_text("", encoding="utf-8")
            config = ProjectConfig(repo_root=root, project_root=str(root), kind="rust")
            specs = build_validation_specs(config)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].name, "cargo-validation")
        self.assertEqual(specs[0].argv[0:3], ["cargo", "test", "--all-targets"])
        self.assertIn("--locked", specs[0].argv)
        self.assertEqual(specs[0].env["CARGO_BUILD_JOBS"], "2")
        self.assertEqual(specs[0].env["CARGO_INCREMENTAL"], "1")

    def test_go_validation_preserves_real_build_then_structured_tests_and_vet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp, "DEVTOOL_MAX_WORKERS": "3"}, clear=False):
            root = Path(tmp)
            (root / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
            config = ProjectConfig(repo_root=root, project_root=str(root), kind="go")
            specs = build_validation_specs(config)
        self.assertEqual([spec.name for spec in specs], ["restore", "build", "test", "lint"])
        self.assertEqual(specs[0].argv, ["go", "mod", "download"])
        self.assertEqual(specs[1].argv[0:2], ["sh", "-c"])
        self.assertIn("go build -p", specs[1].argv[2])
        self.assertIn("DEVTOOL_GO_ARTIFACT_V2", specs[1].argv[2])
        self.assertTrue(specs[1].metadata["collect_artifacts"])
        self.assertTrue(specs[1].metadata["verify_artifacts"])
        self.assertEqual(specs[2].argv, ["go", "test", "-json", "-p", "3", "./..."])
        self.assertEqual(specs[2].metadata["progress_parser"], "go-test-json")
        self.assertEqual(specs[3].argv, ["go", "vet", "./..."])
        self.assertEqual(specs[2].env["GOMAXPROCS"], "3")

    def test_maven_uses_one_verify_reactor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp, "DEVTOOL_MAX_WORKERS": "2"}, clear=False):
            root = Path(tmp)
            (root / "pom.xml").write_text("<project/>\n", encoding="utf-8")
            config = ProjectConfig(repo_root=root, project_root=str(root), kind="maven")
            specs = build_validation_specs(config)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].name, "maven-validation")
        self.assertEqual(specs[0].argv[-1], "verify")
        self.assertIn("--no-transfer-progress", specs[0].argv)
        self.assertIn("2", specs[0].argv)

    def test_cmake_cold_and_warm_validation_reuse_build_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp, "DEVTOOL_MAX_WORKERS": "2"}, clear=False):
            root = Path(tmp)
            (root / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\n", encoding="utf-8")
            config = ProjectConfig(repo_root=root, project_root=str(root), kind="cmake")
            cold = build_validation_specs(config)
            build_dir = root / ".devtool" / "build" / "cmake"
            build_dir.mkdir(parents=True)
            (build_dir / "CMakeCache.txt").write_text("", encoding="utf-8")
            (build_dir / "CMakeFiles").mkdir()
            warm = build_validation_specs(config)
        self.assertEqual([spec.name for spec in cold], ["configure", "build", "test"])
        self.assertEqual([spec.name for spec in warm], ["build", "test"])
        self.assertIn("--parallel", warm[0].argv)
        self.assertIn("2", warm[0].argv)

    def test_meson_cold_and_warm_validation_reuse_ninja_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp, "DEVTOOL_MAX_WORKERS": "2"}, clear=False):
            root = Path(tmp)
            (root / "meson.build").write_text("project('demo', 'c')\n", encoding="utf-8")
            config = ProjectConfig(repo_root=root, project_root=str(root), kind="meson")
            cold = build_validation_specs(config)
            build_dir = root / ".devtool" / "build" / "meson"
            build_dir.mkdir(parents=True)
            (build_dir / "build.ninja").write_text("", encoding="utf-8")
            (build_dir / "meson-private").mkdir()
            (build_dir / "meson-private" / "coredata.dat").write_text("", encoding="utf-8")
            warm = build_validation_specs(config)
        self.assertEqual([spec.name for spec in cold], ["configure", "build", "test"])
        self.assertEqual([spec.name for spec in warm], ["build", "test"])
        self.assertEqual(warm[0].argv[-2:], ["-j", "2"])

    def test_make_uses_bounded_parallelism_and_detected_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp, "DEVTOOL_MAX_WORKERS": "2"}, clear=False):
            root = Path(tmp)
            (root / "Makefile").write_text("all:\n\t@true\ntest:\n\t@true\nlint:\n\t@true\n", encoding="utf-8")
            config = ProjectConfig(repo_root=root, project_root=str(root), kind="make")
            specs = build_validation_specs(config)
        self.assertEqual([spec.name for spec in specs], ["build", "test", "lint"])
        self.assertEqual(specs[0].argv, ["make", "-j", "2"])
        self.assertEqual(specs[1].argv[-1], "test")

    def test_python_does_not_recreate_an_existing_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            python = root / ".devtool" / "venvs" / "python" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("", encoding="utf-8")
            config = ProjectConfig(
                repo_root=root,
                project_root=str(root),
                kind="python",
                runner_options={"python": {"manager": "venv", "environment": ".devtool/venvs/python"}},
            )
            specs = build_specs(config, "restore")
        self.assertEqual([spec.name for spec in specs], ["restore:project", "python-environment"])
        self.assertNotEqual(specs[0].argv[2:4], ["venv", str(python.parent.parent)])
        self.assertEqual(specs[0].metadata["manager"], "venv")
        self.assertIn("environment_fingerprint", specs[1].metadata)

    def test_python_implicit_environment_is_outside_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(repo_root=root, project_root=str(root), kind="python", runner_options={"python": {"manager": "venv"}})
                specs = build_specs(config, "restore")
        self.assertIn(str(Path(xdg) / "python" / "venvs"), " ".join(specs[0].argv))
        self.assertNotIn(str(root / ".devtool" / "venvs"), " ".join(specs[0].argv))

    def test_python_venv_restore_installs_pytest_when_not_declared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_demo.py").write_text("def test_demo(): pass\n", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(repo_root=root, project_root=str(root), kind="python", runner_options={"python": {"manager": "venv"}})
                specs = build_specs(config, "restore")
        self.assertTrue(any(spec.argv[-1] == "pytest" and spec.argv[-4:-1] == ["-m", "pip", "install"] for spec in specs))

    def test_python_uv_restore_installs_pytest_when_not_declared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "uv.lock").write_text("", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_demo.py").write_text("def test_demo(): pass\n", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(repo_root=root, project_root=str(root), kind="python", runner_options={"python": {"manager": "auto"}})
                specs = build_specs(config, "restore")
        self.assertTrue(
            any(
                spec.name == "restore:test-tools"
                and spec.argv[:5] == ["uv", "pip", "install", "--python", str(Path(spec.argv[4]))]
                and spec.argv[-1] == "pytest"
                for spec in specs
            )
        )

    def test_python_native_termux_test_isolation_uses_prefix_tmp_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp)
            root = outer / "repo"
            root.mkdir()
            prefix = outer / "termux-prefix"
            (prefix / "tmp").mkdir(parents=True)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_demo.py").write_text("def test_demo(): pass\n", encoding="utf-8")
            config = ProjectConfig(
                repo_root=root,
                project_root=str(root),
                kind="python",
                execution_environment="native-termux",
                runner_options={"python": {"manager": "venv", "environment": str(outer / "venv")}},
            )
            with (
                patch.dict(os.environ, {"PREFIX": str(prefix)}, clear=False),
                patch("devtool.project_runners.detect_current_environment", return_value="native-termux"),
            ):
                spec = build_specs(config, "test")[0]

        self.assertEqual(Path(spec.env["TMPDIR"]), prefix / "tmp")
        self.assertTrue(Path(spec.env["HOME"]).is_relative_to(prefix / "tmp"))
        self.assertFalse(Path(spec.env["HOME"]).is_relative_to(root))

    def test_python_uv_restore_installs_pexpect_for_pty_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "uv.lock").write_text("", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_tty.py").write_text(
                "def test_tty():\n    import pexpect\n    assert pexpect is not None\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(
                    repo_root=root,
                    project_root=str(root),
                    kind="python",
                    runner_options={"python": {"manager": "auto"}},
                )
                specs = build_specs(config, "restore")

        self.assertTrue(
            any(
                spec.name == "restore:test-tools"
                and spec.argv[-1] == "pexpect"
                for spec in specs
            )
        )

    def test_python_venv_restore_installs_pexpect_for_pty_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_tty.py").write_text("import pexpect\n", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(
                    repo_root=root,
                    project_root=str(root),
                    kind="python",
                    runner_options={"python": {"manager": "venv"}},
                )
                specs = build_specs(config, "restore")

        self.assertTrue(
            any(
                spec.name == "restore:test-tools"
                and spec.argv[-1] == "pexpect"
                for spec in specs
            )
        )

    def test_python_venv_restore_installs_httpx_for_fastapi_testclient(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text(
                "[project]\nname='demo'\nversion='0.1'\ndependencies=['fastapi>=0.115']\n",
                encoding="utf-8",
            )
            (root / "tests").mkdir()
            (root / "tests" / "test_web.py").write_text(
                "from fastapi.testclient import TestClient\n\ndef test_client_symbol(): assert TestClient is not None\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(
                    repo_root=root,
                    project_root=str(root),
                    kind="python",
                    runner_options={"python": {"manager": "venv"}},
                )
                specs = build_specs(config, "restore")

        httpx = next(spec for spec in specs if spec.argv[-1] == "httpx")
        self.assertEqual(httpx.name, "restore:test-tools")
        self.assertEqual(httpx.argv[-4:], ["-m", "pip", "install", "httpx"])

    def test_python_venv_validation_bootstraps_pypa_build_frontend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text(
                "[build-system]\nrequires=['setuptools>=68','wheel']\nbuild-backend='setuptools.build_meta'\n"
                "[project]\nname='demo'\nversion='0.1'\n",
                encoding="utf-8",
            )
            (root / "tests").mkdir()
            (root / "tests" / "test_demo.py").write_text("def test_demo(): pass\n", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(
                    repo_root=root,
                    project_root=str(root),
                    kind="python",
                    runner_options={"python": {"manager": "venv", "environment": str(root / ".devtool" / "venv")}},
                )
                specs = build_validation_specs(config, skip_test=True)

        frontend = next(spec for spec in specs if spec.name == "build-frontend")
        self.assertEqual(frontend.argv[-4:], ["-m", "pip", "install", "build"])
        self.assertTrue(frontend.metadata["implicit_environment_bootstrap"])
        names = [spec.name for spec in specs]
        self.assertLess(names.index("build-frontend"), names.index("build"))

    def test_python_venv_validation_build_frontend_respects_offline_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text(
                "[build-system]\nrequires=['setuptools>=68','wheel']\nbuild-backend='setuptools.build_meta'\n"
                "[project]\nname='demo'\nversion='0.1'\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(
                    repo_root=root,
                    project_root=str(root),
                    kind="python",
                    runner_options={"python": {"manager": "venv", "offline": True, "environment": str(root / ".devtool" / "venv")}},
                )
                specs = build_validation_specs(config, skip_test=True)

        frontend = next(spec for spec in specs if spec.name == "build-frontend")
        self.assertEqual(frontend.argv[-5:], ["-m", "pip", "install", "--no-index", "build"])

    def test_python_isolation_preserves_existing_user_pip_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            pip_config = Path(home) / ".config" / "pip" / "pip.conf"
            pip_config.parent.mkdir(parents=True)
            pip_config.write_text("[global]\nextra-index-url = https://example.invalid/simple\n", encoding="utf-8")
            config = ProjectConfig(
                repo_root=root,
                project_root=str(root),
                kind="python",
                runner_options={"python": {"manager": "venv", "isolation": True}},
            )
            with patch.dict(
                os.environ,
                {"HOME": home, "DEVTOOL_XDG_DIR": xdg, "PIP_CONFIG_FILE": ""},
                clear=False,
            ):
                spec = build_specs(config, "test")[0]

        self.assertEqual(spec.env["PIP_CONFIG_FILE"], str(pip_config))
        self.assertNotEqual(spec.env["HOME"], home)

    def test_python_isolation_keeps_explicit_pip_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            explicit = str(Path(home) / "custom-pip.conf")
            config = ProjectConfig(
                repo_root=root,
                project_root=str(root),
                kind="python",
                runner_options={"python": {"manager": "venv", "isolation": True}},
            )
            with patch.dict(
                os.environ,
                {"HOME": home, "DEVTOOL_XDG_DIR": xdg, "PIP_CONFIG_FILE": explicit},
                clear=False,
            ):
                spec = build_specs(config, "test")[0]

        self.assertEqual(spec.env["PIP_CONFIG_FILE"], explicit)

    def test_python_uv_build_uses_native_uv_frontend_without_python_build_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text(
                "[build-system]\nrequires=['setuptools>=68','wheel']\nbuild-backend='setuptools.build_meta'\n"
                "[project]\nname='demo'\nversion='0.1'\n",
                encoding="utf-8",
            )
            (root / "uv.lock").write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(
                    repo_root=root,
                    project_root=str(root),
                    kind="python",
                    runner_options={"python": {"manager": "auto"}},
                )
                build = next(spec for spec in build_specs(config, "build") if spec.name == "build")

        self.assertEqual(build.argv[:2], ["uv", "build"])
        self.assertIn("--out-dir", build.argv)
        self.assertNotIn("-m", build.argv)
        self.assertNotIn("build", build.argv[2:])

    def test_python_uv_build_threads_offline_mode_to_native_uv_frontend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "uv.lock").write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(
                    repo_root=root,
                    project_root=str(root),
                    kind="python",
                    runner_options={"python": {"manager": "auto", "offline": True}},
                )
                build = next(spec for spec in build_specs(config, "build") if spec.name == "build")

        self.assertEqual(build.argv[:2], ["uv", "build"])
        self.assertIn("--offline", build.argv)

    def test_python_uv_dependency_check_uses_uv_pip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "uv.lock").write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(repo_root=root, project_root=str(root), kind="python", runner_options={"python": {"manager": "auto"}})
                specs = build_validation_specs(config, skip_test=True, skip_build=True)
        check = next(spec for spec in specs if spec.name == "dependency-check")
        self.assertEqual(check.argv[:4], ["uv", "pip", "check", "--python"])

    def test_python_venv_restore_installs_pytest_asyncio_for_asyncio_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_demo.py").write_text(
                "import pytest\n\n@pytest.mark.asyncio\nasync def test_demo(): pass\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(repo_root=root, project_root=str(root), kind="python", runner_options={"python": {"manager": "venv"}})
                specs = build_specs(config, "restore")
        self.assertTrue(any(spec.argv[-1] == "pytest-asyncio" and spec.argv[-4:-1] == ["-m", "pip", "install"] for spec in specs))

    def test_python_hatch_restore_ignores_stale_venv_environment_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[tool.hatch]\n", encoding="utf-8")
            stale = root / ".devtool" / "venvs" / "python"
            config = ProjectConfig(
                repo_root=root,
                project_root=str(root),
                kind="python",
                runner_options={"python": {"manager": "hatch", "environment": ".devtool/venvs/python"}},
            )
            specs = build_specs(config, "restore")
        self.assertEqual(specs[0].argv[:3], [sys.executable, "-m", "devtool.python_support"])
        self.assertNotIn(str(stale), " ".join(specs[-1].argv))

    def test_python_skip_restore_bootstraps_missing_venv_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_demo.py").write_text("def test_demo(): pass\n", encoding="utf-8")
            config = ProjectConfig(
                repo_root=root,
                project_root=str(root),
                kind="python",
                runner_options={"python": {"manager": "venv", "environment": ".devtool/venvs/python"}},
            )
            specs = build_validation_specs(config, skip_restore=True)
        names = [spec.name for spec in specs]
        self.assertIn("venv", names)
        self.assertIn("python-environment", names)
        self.assertLess(names.index("python-environment"), names.index("test"))
        bootstrap = next(spec for spec in specs if spec.name == "venv")
        self.assertTrue(bootstrap.metadata["implicit_environment_bootstrap"])
        self.assertEqual(bootstrap.argv[1:4], ["-m", "devtool.python_support", "ensure-venv"])

    def test_python_venv_restore_uses_pip_checked_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as xdg:
            root = Path(tmp)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            with patch.dict(os.environ, {"DEVTOOL_XDG_DIR": xdg}, clear=False):
                config = ProjectConfig(repo_root=root, project_root=str(root), kind="python", runner_options={"python": {"manager": "venv"}})
                specs = build_specs(config, "restore")
        bootstrap = specs[0]
        self.assertEqual(bootstrap.name, "venv")
        self.assertEqual(bootstrap.argv[1:4], ["-m", "devtool.python_support", "ensure-venv"])

    def test_python_venv_restore_repairs_existing_environment_without_pip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / ".devtool" / "venvs" / "python"
            python = env / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            python.chmod(0o755)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            config = ProjectConfig(
                repo_root=root,
                project_root=str(root),
                kind="python",
                runner_options={"python": {"manager": "venv", "environment": str(env)}},
            )
            specs = build_specs(config, "restore")
        bootstrap = specs[0]
        self.assertEqual(bootstrap.name, "venv")
        self.assertEqual(bootstrap.argv[1:4], ["-m", "devtool.python_support", "ensure-venv"])

    def test_python_skip_restore_refreshes_missing_asyncio_validator_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / ".devtool" / "venvs" / "python"
            bin_dir = env / "bin"
            bin_dir.mkdir(parents=True)
            python = bin_dir / "python"
            python.write_text(
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'import pytest_asyncio'*) exit 1 ;;\n"
                "  *'import pytest'*) exit 0 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            python.chmod(0o755)
            (root / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1'\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_demo.py").write_text(
                "import pytest\n\n@pytest.mark.asyncio\nasync def test_demo(): pass\n",
                encoding="utf-8",
            )
            config = ProjectConfig(
                repo_root=root,
                project_root=str(root),
                kind="python",
                runner_options={"python": {"manager": "venv", "environment": str(env)}},
            )
            specs = build_validation_specs(config, skip_restore=True)
        names = [spec.name for spec in specs]
        self.assertIn("restore:test-tools", names)
        self.assertIn("restore:project", names)
        self.assertLess(names.index("restore:test-tools"), names.index("test"))
        self.assertLess(names.index("restore:project"), names.index("test"))
        self.assertTrue(any(spec.argv[-1] == "pytest-asyncio" and spec.metadata["implicit_environment_bootstrap"] for spec in specs))

    def test_android_gradle_receives_environment_aware_worker_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp, "DEVTOOL_MAX_WORKERS": "2"}, clear=False):
            root = Path(tmp)
            (root / "settings.gradle").write_text("rootProject.name='demo'\n", encoding="utf-8")
            (root / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
            config = ProjectConfig(repo_root=root, project_root=str(root), kind="gradle")
            argv = android_builder_arguments_for_tasks(config, ["build"], scan_artifacts=False)
        index = argv.index("--max-workers")
        # The inherited setting is a ceiling, not permission to exceed the
        # detected CPU/resource-profile bound (a one-core Termux guest may
        # safely clamp the effective worker count to one).
        effective = int(argv[index + 1])
        self.assertGreaterEqual(effective, 1)
        self.assertLessEqual(effective, 2)


class CrossFrontendProgressTests(unittest.TestCase):
    def test_generic_build_progress_exposes_completed_and_total(self) -> None:
        tracker = GenericProgressTracker(["ninja"], "/repo", "build", Console(force_terminal=False))
        tracker.update_from_line("[37/124] Building CXX object demo.o")
        snapshot = tracker.snapshot()
        self.assertEqual(snapshot["completed"], 37)
        self.assertEqual(snapshot["total"], 124)
        self.assertAlmostEqual(snapshot["percent"], 37 * 100 / 124)

    def test_maven_reactor_progress_exposes_total(self) -> None:
        tracker = GenericProgressTracker(["mvn"], "/repo", "build", Console(force_terminal=False))
        tracker.update_from_line("[INFO] Building module-api 2/7")
        snapshot = tracker.snapshot()
        self.assertEqual((snapshot["completed"], snapshot["total"]), (2, 7))


if __name__ == "__main__":
    unittest.main()
