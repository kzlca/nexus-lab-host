#!/usr/bin/env python3
"""Freeze the NEXUS LAB Host GUI and service runtime for the current OS.

Run this script with the target platform's Python interpreter. PyInstaller is
not a cross-compiler: Linux output is built with Linux Python, and Windows
output must be built with Windows Python (which can be run under Wine).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _target_system() -> str:
    system = platform.system().lower()
    if system not in {"linux", "windows"}:
        raise RuntimeError(f"Unsupported Host App build platform: {platform.system()}")
    return system


def _require_target(target: str) -> None:
    actual = _target_system()
    if target != actual:
        raise RuntimeError(
            f"Cannot build {target} binaries with this interpreter (detected {actual}). "
            "Run the Windows build using Windows CPython under Wine; do not use Linux Python for a Windows build."
        )
    machine = platform.machine().lower()
    if machine not in {"x86_64", "amd64"}:
        raise RuntimeError(f"Only x86_64 Host App builds are configured; detected {machine}.")
    if sys.version_info < (3, 11):
        raise RuntimeError("NEXUS LAB Host packaging requires Python 3.11 or newer on the build machine.")


def _run_pyinstaller(
    root: Path,
    entrypoint: Path,
    name: str,
    dist: Path,
    work: Path,
    spec: Path,
    *,
    target: str,
    collect_all: tuple[str, ...] = (),
    hidden_imports: tuple[str, ...] = (),
) -> Path:
    command = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir",
        "--name", name,
        "--distpath", str(dist),
        "--workpath", str(work),
        "--specpath", str(spec),
        "--paths", str(root / "scripts"),
        "--paths", str(root / "server"),
    ]
    if target == "windows" and name == "nexus-host-app":
        command.append("--windowed")
    for package in collect_all:
        command.extend(["--collect-all", package])
    for module in hidden_imports:
        command.extend(["--hidden-import", module])
    command.append(str(entrypoint))
    print("+", subprocess.list2cmdline(command) if os.name == "nt" else " ".join(command), flush=True)
    subprocess.run(command, cwd=root, check=True)
    result = dist / name
    executable = result / (name + (".exe" if target == "windows" else ""))
    if not executable.is_file():
        raise RuntimeError(f"PyInstaller did not produce the expected executable: {executable}")
    return result


def build_runtime(root: Path, output_root: Path, target: str) -> tuple[Path, dict[str, object]]:
    root = root.expanduser().resolve()
    output_root = output_root.expanduser().resolve()
    _require_target(target)
    try:
        import PyInstaller  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "PyInstaller is missing. Install packaging/requirements-build.txt and server/requirements.lock first."
        ) from exc

    app_entry = root / "packaging" / "entrypoints" / "nexus_host_app_entry.py"
    runtime_entry = root / "packaging" / "entrypoints" / "nexus_host_runtime.py"
    required = [
        app_entry, runtime_entry,
        root / "scripts" / "nexus_host_app.py",
        root / "scripts" / "nexus_host_process.py",
        root / "scripts" / "nexus_lan_tls.py",
        root / "scripts" / "nexus_web_host_companion.py",
        root / "scripts" / "nexus_host_service.py",
        root / "scripts" / "serve_godot_web.py",
        root / "server" / "nexus_lab" / "api.py",
        root / "server" / "nexus_lab" / "worker.py",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise FileNotFoundError("Cannot freeze Host App; required source files are missing: " + ", ".join(missing))

    output_root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"nexus-host-freeze-{target}-", dir=str(output_root.parent)) as temp:
        temp_root = Path(temp)
        dist = temp_root / "dist"
        work_root = temp_root / "work"
        spec_root = temp_root / "spec"
        dist.mkdir()
        app_dir = _run_pyinstaller(
            root, app_entry, "nexus-host-app", dist,
            work_root / "gui", spec_root / "gui", target=target,
            collect_all=("cryptography",),
            hidden_imports=("nexus_host_process", "nexus_lan_tls", "nexus_web_host_companion"),
        )
        engine_dir = _run_pyinstaller(
            root, runtime_entry, "nexus-host-runtime", dist,
            work_root / "engine", spec_root / "engine", target=target,
            collect_all=("fastapi", "uvicorn", "pydantic", "starlette", "openpyxl", "httpx", "cryptography"),
            hidden_imports=(
                "nexus_lab.api", "nexus_lab.policy", "nexus_lab.shadi", "nexus_lab.worker",
                "uvicorn.logging", "uvicorn.loops.auto", "uvicorn.protocols.http.auto",
                "uvicorn.protocols.websockets.auto", "uvicorn.lifespan.on",
            ),
        )
        staged = temp_root / "runtime"
        (staged / "gui").mkdir(parents=True)
        (staged / "engine").mkdir(parents=True)
        shutil.copytree(app_dir, staged / "gui" / "nexus-host-app")
        shutil.copytree(engine_dir, staged / "engine" / "nexus-host-runtime")

        suffix = ".exe" if target == "windows" else ""
        app_binary = staged / "gui" / "nexus-host-app" / ("nexus-host-app" + suffix)
        engine_binary = staged / "engine" / "nexus-host-runtime" / ("nexus-host-runtime" + suffix)
        for binary in (app_binary, engine_binary):
            if not binary.is_file() or binary.stat().st_size < 1024 * 100:
                raise RuntimeError(f"Frozen Host App binary is unexpectedly small or missing: {binary}")
            if target == "linux":
                binary.chmod(binary.stat().st_mode | 0o111)

        manifest: dict[str, object] = {
            "product": "NEXUS LAB Host",
            "runtime_version": "1.0.0",
            "target": target,
            "architecture": "x86_64",
            "build_python": platform.python_version(),
            "pyinstaller_version": __import__("PyInstaller").__version__,
            "components": {
                "gui": {"path": f"gui/nexus-host-app/nexus-host-app{suffix}", "sha256": _sha256(app_binary)},
                "engine": {"path": f"engine/nexus-host-runtime/nexus-host-runtime{suffix}", "sha256": _sha256(engine_binary)},
            },
        }
        (staged / "host-runtime-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

        if output_root.exists():
            shutil.rmtree(output_root)
        shutil.copytree(staged, output_root)
    return output_root, manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--target", choices=("linux", "windows"), default=_target_system())
    parser.add_argument("--output-dir", default="")
    args = parser.parse_args(argv)
    root = Path(args.project_root).expanduser().resolve()
    output = Path(args.output_dir) if args.output_dir else root / "build" / "host" / "runtime" / f"{args.target}-x86_64"
    if not output.is_absolute():
        output = root / output
    try:
        runtime, manifest = build_runtime(root, output, args.target)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(f"Frozen Host App runtime created: {runtime}")
    print(f"Target: {manifest['target']} / {manifest['architecture']}")
    print("No system Python or OpenSSL is required on the target computer.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
