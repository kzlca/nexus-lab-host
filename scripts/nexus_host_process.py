#!/usr/bin/env python3
"""Shared process/runtime helpers for source and frozen NEXUS LAB Host runs."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def is_packaged_runtime(environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get("NEXUS_PACKAGED_RUNTIME", "").strip() == "1"


def runtime_directory(environ: dict[str, str] | None = None) -> Path | None:
    env = os.environ if environ is None else environ
    if not is_packaged_runtime(env):
        return None
    value = env.get("NEXUS_RUNTIME_DIR", "").strip()
    if not value:
        raise RuntimeError("NEXUS_RUNTIME_DIR is missing from the packaged NEXUS LAB Host environment.")
    directory = Path(value).expanduser().resolve()
    if not directory.is_dir():
        raise RuntimeError(f"The packaged NEXUS LAB runtime directory is missing: {directory}")
    return directory


def runtime_executable(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    directory = runtime_directory(env)
    if directory is None:
        raise RuntimeError("The NEXUS LAB frozen runtime was requested during a source-mode run.")
    explicit = env.get("NEXUS_RUNTIME_EXECUTABLE", "").strip()
    executable = Path(explicit).expanduser().resolve() if explicit else directory / "nexus-host-runtime" / (
        "nexus-host-runtime.exe" if os.name == "nt" else "nexus-host-runtime"
    )
    if not executable.is_file():
        raise RuntimeError(f"The packaged NEXUS LAB service runtime is missing: {executable}")
    return executable


def component_command(
    component: str,
    script: Path,
    arguments: list[str],
    *,
    environ: dict[str, str] | None = None,
) -> list[str]:
    """Return a child command without relying on an installed Python interpreter."""
    env = os.environ if environ is None else environ
    if is_packaged_runtime(env):
        return [str(runtime_executable(env)), "--nexus-component", component, *arguments]
    return [sys.executable, "-u", str(script), *arguments]


def application_root(source_file: str | Path) -> Path:
    """Find the installed kit root for frozen apps, or the source root in development."""
    explicit = os.environ.get("NEXUS_INSTALL_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        # Installed layout: <kit>/runtime/gui/nexus-host-app[.exe].
        for parent in executable.parents:
            if parent.name == "runtime":
                return parent.parent
    return Path(source_file).resolve().parents[1]
