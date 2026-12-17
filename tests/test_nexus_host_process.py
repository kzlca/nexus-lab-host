from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT / "scripts"))

from nexus_host_process import application_root, component_command, runtime_executable
import nexus_host_service


class PackagedProcessTests(unittest.TestCase):
    def test_source_mode_keeps_python_script_launch(self):
        with patch.dict(os.environ, {}, clear=True):
            command = component_command("web-server", Path("/kit/scripts/serve_godot_web.py"), ["--bootstrap-only"])
        self.assertEqual(command[1:3], ["-u", str(Path("/kit/scripts/serve_godot_web.py"))])
        self.assertEqual(command[-1], "--bootstrap-only")

    def test_packaged_mode_launches_shared_runtime_component(self):
        with tempfile.TemporaryDirectory() as temp:
            engine = Path(temp) / "runtime" / "nexus-host-runtime"
            engine.mkdir(parents=True)
            binary = engine / ("nexus-host-runtime.exe" if os.name == "nt" else "nexus-host-runtime")
            binary.write_bytes(b"fake-binary")
            env = {
                "NEXUS_PACKAGED_RUNTIME": "1",
                "NEXUS_RUNTIME_DIR": str(Path(temp) / "runtime"),
                "NEXUS_RUNTIME_EXECUTABLE": str(binary),
            }
            self.assertEqual(runtime_executable(env), binary.resolve())
            command = component_command("host-service", Path("unused.py"), ["--mode", "lan"], environ=env)
            self.assertEqual(command, [str(binary.resolve()), "--nexus-component", "host-service", "--mode", "lan"])

    def test_host_supervisor_resolves_the_shared_runtime_for_each_service(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp) / "runtime"
            name = "nexus-host-runtime.exe" if os.name == "nt" else "nexus-host-runtime"
            executable = runtime / "nexus-host-runtime" / name
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"runtime")
            self.assertEqual(
                nexus_host_service.packaged_component(runtime, "nexus-coordinator"),
                executable,
            )
            self.assertEqual(
                nexus_host_service.packaged_component(runtime, "nexus-worker"),
                executable,
            )

    def test_packaged_mode_fails_clearly_when_runtime_is_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            env = {"NEXUS_PACKAGED_RUNTIME": "1", "NEXUS_RUNTIME_DIR": str(Path(temp) / "missing")}
            with self.assertRaisesRegex(RuntimeError, "runtime directory is missing"):
                component_command("worker", Path("unused.py"), [], environ=env)

    def test_application_root_detects_installed_onedir_layout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "NEXUS LAB Host"
            exe = root / "runtime" / "gui" / "nexus-host-app" / "nexus-host-app"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"binary")
            with (
                patch("nexus_host_process.sys.frozen", True, create=True),
                patch("nexus_host_process.sys.executable", str(exe)),
                patch.dict(os.environ, {"NEXUS_INSTALL_DIR": ""}),
            ):
                self.assertEqual(application_root("/bundled/nexus_host_app.py"), root.resolve())

    def test_packaged_coordinator_enables_tls_from_host_environment(self):
        sys.path.insert(0, str(ROOT / "packaging" / "entrypoints"))
        import nexus_host_runtime as runtime_entry

        with (
            patch.dict(os.environ, {
                "NEXUS_BIND_HOST": "0.0.0.0",
                "NEXUS_PORT": "8787",
                "NEXUS_TLS_CERTFILE": "/state/server.crt",
                "NEXUS_TLS_KEYFILE": "/state/server.key",
            }, clear=True),
            patch.object(runtime_entry.uvicorn, "run") as run,
        ):
            self.assertEqual(runtime_entry.main(["--nexus-component", "coordinator"]), 0)
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["host"], "0.0.0.0")
        self.assertEqual(kwargs["port"], 8787)
        self.assertEqual(kwargs["ssl_certfile"], "/state/server.crt")
        self.assertEqual(kwargs["ssl_keyfile"], "/state/server.key")

    def test_packaged_coordinator_rejects_partial_tls_configuration(self):
        sys.path.insert(0, str(ROOT / "packaging" / "entrypoints"))
        import nexus_host_runtime as runtime_entry

        with (
            patch.dict(os.environ, {"NEXUS_TLS_CERTFILE": "/state/server.crt", "NEXUS_TLS_KEYFILE": ""}, clear=True),
            patch.object(runtime_entry.uvicorn, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "requires both NEXUS_TLS_CERTFILE"):
                runtime_entry.main(["--nexus-component", "coordinator"])
        run.assert_not_called()

    def test_host_controller_sets_packaged_paths_and_user_writable_runtime_dirs(self):
        from nexus_host_app import HostController

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "NEXUS LAB Host"
            root.mkdir()
            data = root / "user-data"
            config = root / "user-config"
            state = root / "user-state"
            controller = HostController(root)
            controller.paths = {"data": data, "config": config, "state": state}
            with patch.dict(os.environ, {"NEXUS_PACKAGED_RUNTIME": "1"}, clear=True):
                env = controller._runtime_env()
            expected_runtime = root.resolve() / "runtime" / "engine"
            self.assertEqual(env["NEXUS_INSTALL_DIR"], str(root.resolve()))
            self.assertEqual(env["NEXUS_RUNTIME_DIR"], str(expected_runtime))
            self.assertEqual(
                env["NEXUS_RUNTIME_EXECUTABLE"],
                str(expected_runtime / "nexus-host-runtime" / ("nexus-host-runtime.exe" if os.name == "nt" else "nexus-host-runtime")),
            )
            self.assertEqual(env["NEXUS_PACKAGED_RUNTIME"], "1")
            self.assertTrue(data.is_dir())
            self.assertTrue((data / "config").is_dir())
            self.assertTrue(state.is_dir())

    def test_packaged_bundle_validation_checks_runtime_and_working_directory(self):
        from nexus_host_app import HostController

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "NEXUS LAB Host"
            app_binary = root / "runtime" / "gui" / "nexus-host-app" / ("nexus-host-app.exe" if os.name == "nt" else "nexus-host-app")
            engine_binary = root / "runtime" / "engine" / "nexus-host-runtime" / ("nexus-host-runtime.exe" if os.name == "nt" else "nexus-host-runtime")
            icon = root / "godot" / "assets" / "branding" / "NEXUS-LAB-app-icon-concept.png"
            marker = root / "server" / ".runtime-root"
            for path in (app_binary, engine_binary, icon, marker):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"package-fixture")
            test_env = {"NEXUS_PACKAGED_RUNTIME": "1"}
            if os.name == "nt":
                # A real Windows process always has these per-user app-data paths.
                # Keep the test isolated without removing the variables app_paths needs.
                test_env["LOCALAPPDATA"] = str(Path(temp) / "local-app-data")
                test_env["APPDATA"] = str(Path(temp) / "roaming-app-data")
            with patch.dict(os.environ, test_env, clear=True):
                HostController(root)._validate_bundle()
                marker.unlink()
                with self.assertRaisesRegex(RuntimeError, "package is incomplete"):
                    HostController(root)._validate_bundle()

    def test_frozen_gui_bootstrap_does_not_shadow_application_module(self):
        entrypoint = ROOT / "packaging" / "entrypoints" / "nexus_host_app_entry.py"
        builder = (ROOT / "scripts" / "build_nexus_host_runtime.py").read_text(encoding="utf-8")
        source = entrypoint.read_text(encoding="utf-8")

        self.assertNotEqual(entrypoint.stem, "nexus_host_app")
        self.assertIn("from nexus_host_app import main", source)
        self.assertIn('"nexus_host_app_entry.py"', builder)


if __name__ == "__main__":
    unittest.main()
