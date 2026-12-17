#!/usr/bin/env bash
set -Eeuo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
KIT_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
APP_SOURCE="$KIT_ROOT/runtime/gui/nexus-host-app/nexus-host-app"
ENGINE_SOURCE="$KIT_ROOT/runtime/engine/nexus-host-runtime/nexus-host-runtime"
if [[ ! -x "$APP_SOURCE" || ! -x "$ENGINE_SOURCE" ]]; then
  echo "This is not a complete standalone Linux Host App package." >&2
  echo "Build the Linux runtime first, then rebuild the Host App ZIP." >&2
  exit 1
fi
TARGET="$HOME/.local/opt/nexus-lab-host"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$TARGET" "$APPS"
cp -a "$KIT_ROOT/." "$TARGET/"
chmod +x "$TARGET/scripts/start_nexus_host_linux.sh" "$TARGET/scripts/install_nexus_host_linux.sh"
chmod +x "$TARGET/runtime/gui/nexus-host-app/nexus-host-app" "$TARGET/runtime/engine/nexus-host-runtime/nexus-host-runtime"
cat > "$APPS/nexus-lab-host.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=NEXUS LAB Host
Comment=Start a NEXUS LAB room on your local network
Exec="$TARGET/scripts/start_nexus_host_linux.sh"
Terminal=false
Categories=Network;Game;
EOF
chmod 644 "$APPS/nexus-lab-host.desktop"
echo "Installed standalone NEXUS LAB Host. Open it from your application menu."
echo "Files: $TARGET"
echo "No system Python, pip, Tkinter or OpenSSL installation is required."
