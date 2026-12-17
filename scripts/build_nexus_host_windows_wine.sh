#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
WINE_BIN="${WINE:-wine}"
WINEPATH_BIN="${WINEPATH:-winepath}"
WINDOWS_PYTHON="${NEXUS_WINE_PYTHON:-}"

if ! command -v "$WINE_BIN" >/dev/null 2>&1; then
  echo "ERROR: Wine is not installed or not on PATH." >&2
  exit 2
fi
if ! command -v "$WINEPATH_BIN" >/dev/null 2>&1; then
  echo "ERROR: winepath is required to pass the Linux project path to Windows Python." >&2
  exit 2
fi
if [[ -z "$WINDOWS_PYTHON" ]]; then
  echo "Set NEXUS_WINE_PYTHON to the Windows Python executable inside your Wine prefix." >&2
  echo 'Example: export NEXUS_WINE_PYTHON="C:\\Python311\\python.exe"' >&2
  exit 2
fi

WIN_ROOT="$("$WINEPATH_BIN" -w "$ROOT")"
WIN_SERVER_LOCK="$WIN_ROOT\\server\\requirements.lock"
WIN_BUILD_REQUIREMENTS="$WIN_ROOT\\packaging\\requirements-build.txt"
WIN_BUILDER="$WIN_ROOT\\scripts\\build_nexus_host_runtime.py"

printf 'Windows Python under Wine: %s\n' "$WINDOWS_PYTHON"
printf 'Project directory: %s\n' "$WIN_ROOT"

"$WINE_BIN" "$WINDOWS_PYTHON" -m pip install --disable-pip-version-check -r "$WIN_SERVER_LOCK" -r "$WIN_BUILD_REQUIREMENTS"
"$WINE_BIN" "$WINDOWS_PYTHON" "$WIN_BUILDER" --project-root "$WIN_ROOT" --target windows

python3 "$ROOT/scripts/build_nexus_host_bundle.py" \
  --project-root "$ROOT" \
  --target windows \
  --website-url "https://kzlca.github.io/nexus-lab/" \
  --output "$ROOT/build/host/NEXUS-LAB-Host-windows-x86_64.zip"

printf '\nWindows Host App ZIP created. Verify it with: unzip -t "%s"\n' \
  "$ROOT/build/host/NEXUS-LAB-Host-windows-x86_64.zip"
