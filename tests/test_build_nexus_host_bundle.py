from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from build_nexus_host_bundle import build_bundle  # noqa: E402


class HostBundleBuilderTests(unittest.TestCase):
    def make_source(self, root: Path, target: str = "linux") -> Path:
        assets = [
            "godot/assets/branding/NEXUS-LAB-app-icon-concept.png",
            "scripts/start_nexus_host_linux.sh",
            "scripts/start_nexus_host_windows.bat",
            "scripts/install_nexus_host_linux.sh",
            "scripts/install_nexus_host_windows.bat",
            "scripts/install_nexus_host_windows.ps1",
        ]
        for relative in assets:
            target_path = root / relative
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(b"test-branding" if relative.endswith(".png") else b"launcher fixture\n")
        runtime = root / "build" / "host" / "runtime" / f"{target}-x86_64"
        suffix = ".exe" if target == "windows" else ""
        gui = runtime / "gui" / "nexus-host-app"
        engine = runtime / "engine" / "nexus-host-runtime"
        gui.mkdir(parents=True)
        engine.mkdir(parents=True)
        (gui / ("nexus-host-app" + suffix)).write_bytes(b"fake gui executable")
        (engine / ("nexus-host-runtime" + suffix)).write_bytes(b"fake service executable")
        (gui / "_internal").mkdir()
        (gui / "_internal" / "libpython-runtime.bin").write_bytes(b"bundled gui python")
        (engine / "_internal").mkdir()
        (engine / "_internal" / "libpython-runtime.bin").write_bytes(b"bundled engine python")
        app_binary = gui / ("nexus-host-app" + suffix)
        engine_binary = engine / ("nexus-host-runtime" + suffix)
        manifest = {
            "target": target,
            "architecture": "x86_64",
            "components": {
                "gui": {"path": f"gui/nexus-host-app/nexus-host-app{suffix}", "sha256": hashlib.sha256(app_binary.read_bytes()).hexdigest()},
                "engine": {"path": f"engine/nexus-host-runtime/nexus-host-runtime{suffix}", "sha256": hashlib.sha256(engine_binary.read_bytes()).hexdigest()},
            },
        }
        (runtime / "host-runtime-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return runtime

    def test_github_pages_bundle_is_standalone_and_omits_game_and_python_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "source"
            root.mkdir()
            runtime = self.make_source(root)
            output = Path(temp) / "out" / "host-linux.zip"
            path, digest, count = build_bundle(root, output, "https://kzlca.github.io/nexus-lab/", "linux", runtime)
            self.assertTrue(path.is_file())
            self.assertEqual(len(digest), 64)
            self.assertGreater(count, 5)
            with zipfile.ZipFile(path) as archive:
                names = set(archive.namelist())
                self.assertIn("NEXUS-LAB-Host/runtime/gui/nexus-host-app/nexus-host-app", names)
                self.assertIn("NEXUS-LAB-Host/runtime/engine/nexus-host-runtime/nexus-host-runtime", names)
                self.assertIn("NEXUS-LAB-Host/godot/assets/branding/NEXUS-LAB-app-icon-concept.png", names)
                self.assertIn("NEXUS-LAB-Host/server/.runtime-root", names)
                self.assertIn("NEXUS-LAB-Host/scripts/install_nexus_host_linux.sh", names)
                self.assertFalse(any(name.endswith(".py") for name in names))
                self.assertFalse(any("requirements.lock" in name for name in names))
                self.assertFalse(any("/build/web/" in name for name in names))
                defaults = json.loads(archive.read("NEXUS-LAB-Host/host-defaults.json"))
                self.assertEqual(defaults["website_origin"], "https://kzlca.github.io")
                self.assertEqual(defaults["delivery_mode"], "github-pages")
                readme = archive.read("NEXUS-LAB-Host/README-HOST.txt").decode("utf-8")
                self.assertIn("do not need Python, pip, Tkinter, or OpenSSL", readme)

    def test_windows_bundle_uses_exe_runtime_names(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "source"
            root.mkdir()
            runtime = self.make_source(root, "windows")
            output = Path(temp) / "out" / "host-windows.zip"
            build_bundle(root, output, "https://kzlca.github.io/nexus-lab/", "windows", runtime)
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertIn("NEXUS-LAB-Host/runtime/gui/nexus-host-app/nexus-host-app.exe", names)
                self.assertIn("NEXUS-LAB-Host/runtime/engine/nexus-host-runtime/nexus-host-runtime.exe", names)
                self.assertFalse(any(name.endswith("/nexus-host-app") for name in names))

    def test_local_website_bundle_contains_web_export_but_versions_its_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "source"
            root.mkdir()
            runtime = self.make_source(root)
            web = root / "build" / "web"
            web.mkdir(parents=True)
            (web / "index.html").write_text("<html>game</html>", encoding="utf-8")
            (web / "NEXUS.wasm").write_bytes(b"wasm-payload")
            (web / "NEXUS.pck").write_bytes(b"pck-payload")
            (web / "index.service.worker.js").write_text(
                "const CACHE_VERSION = 'fixture-v1';\ncache.put(event.request, response.clone());\n",
                encoding="utf-8",
            )
            output = Path(temp) / "out" / "host-local.zip"
            build_bundle(root, output, "https://127.0.0.1:8443/index.html", "linux", runtime)
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertIn("NEXUS-LAB-Host/build/web/NEXUS.wasm", names)
                worker = archive.read("NEXUS-LAB-Host/build/web/index.service.worker.js").decode("utf-8")
                self.assertIn("await cache.put(event.request, response.clone())", worker)
                self.assertIn("NEXUS-LAB-Host/build/web/nexus-web-assets.json", names)

    def test_builder_refuses_a_runtime_target_mismatch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "source"
            root.mkdir()
            runtime = self.make_source(root, "linux")
            manifest_path = runtime / "host-runtime-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["target"] = "windows"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "target mismatch"):
                build_bundle(root, Path(temp) / "out.zip", "https://kzlca.github.io/nexus-lab/", "linux", runtime)

    def test_builder_refuses_a_runtime_binary_hash_mismatch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "source"
            root.mkdir()
            runtime = self.make_source(root)
            (runtime / "engine" / "nexus-host-runtime" / "nexus-host-runtime").write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                build_bundle(root, Path(temp) / "out.zip", "https://kzlca.github.io/nexus-lab/", "linux", runtime)

    def test_builder_refuses_a_missing_runtime_binary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "source"
            root.mkdir()
            runtime = self.make_source(root)
            (runtime / "engine" / "nexus-host-runtime" / "nexus-host-runtime").unlink()
            with self.assertRaisesRegex(FileNotFoundError, "Frozen Host App binaries are missing"):
                build_bundle(root, Path(temp) / "out.zip", "https://kzlca.github.io/nexus-lab/", "linux", runtime)


if __name__ == "__main__":
    unittest.main()
