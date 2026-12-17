#!/usr/bin/env bash
set -Eeuo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
APP="$KIT_ROOT/runtime/gui/nexus-host-app/nexus-host-app"
if [[ ! -x "$APP" ]]; then
  echo "NEXUS LAB Host runtime is missing: $APP" >&2
  read -r -p "Press Enter to close..." _ || true
  exit 1
fi
exec "$APP" "$@"
