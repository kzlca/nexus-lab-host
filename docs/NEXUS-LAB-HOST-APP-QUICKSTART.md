# NEXUS LAB Host App — LAN Quick Start

The standalone Host App is a separate host-only application. It starts the LAN coordinator, the host computer's local worker, the certificate setup page and the loopback Host Companion. It does not include the Godot game client or a game installer; players use the browser game.

**New to installation?** Follow the complete [NEXUS LAB Host App installation guide](INSTALLING-NEXUS-LAB-HOST.md). It shows how to verify and extract the release ZIP, install on Linux or Windows, launch for the first time, connect guests, upgrade and uninstall without deleting personal data.

## Host

1. Download the matching standalone release ZIP, verify its checksum, and extract it.
2. Follow the [complete installation guide](INSTALLING-NEXUS-LAB-HOST.md) to run the Linux installer or Windows installer batch file.
3. Open **NEXUS LAB Host** from the application menu (Linux) or Start menu (Windows).
4. Confirm the configured website URL. The published website default is `https://kzlca.github.io/nexus-lab/`.
5. Click **Start Hosting** and wait until the status is **READY**. Keep the Host App open while the room runs.
6. Open a certificate setup URL displayed by the app on every guest device. Compare its SHA-256 fingerprint with the fingerprint shown by the Host App. Install the public CA as a trusted root. Firefox users must import it under Settings → Privacy & Security → Certificates → View Certificates → Authorities and enable trust to identify websites.
7. Open the public game in the host's browser and join using the host's private LAN IPv4 address. The host can join its own room too.

## Guest

1. Visit `https://kzlca.github.io/nexus-lab/play/`.
2. Open **Join Host** and enter the host computer's private LAN IPv4 address.
3. Approve browser Local Network Access if prompted and trust the host's CA certificate as described above.
4. Once connected, sit at a workstation and use the screen-sharing controls.

## Network boundary

This build is LAN-only. Guests must be on the same trusted LAN or a private VPN that routes to the host. GitHub Pages delivers the public static game files; it does not run the room coordinator and does not expose the host computer to the Internet.

Allow inbound TCP ports `8000` (public CA setup) and `8787` (HTTPS coordinator) on the host's private-network firewall. Ports `8788` and `8790` remain loopback-only. No router port forwarding is required.

## Runtime requirements

The standalone Host App bundles its own Python runtime, Tk GUI dependencies, coordinator/worker dependencies and TLS certificate library. Target computers do not need Python, pip, Tkinter or OpenSSL installed. The host does need a supported 64-bit Linux or Windows desktop and permission to listen on the two private-network ports. When the operating system asks, allow inbound access on the trusted **Private** network only; never expose the host ports to Public networks or the Internet.

## Build standalone Host App packages

Build each target using that target's Python interpreter. A complete source checkout must contain `server/nexus_lab`, `server/requirements.lock`, the Host App scripts, and the branding image.

### Linux

```bash
cd /path/to/nexus-lab
python3 -m venv .venv-host-build
. .venv-host-build/bin/activate
python -m pip install --upgrade pip
# requirements.lock is hash-locked; install it in a separate transaction.
python -m pip install --require-hashes -r server/requirements.lock
# Install the pinned PyInstaller/cryptography build tools separately.
python -m pip install -r packaging/requirements-build.txt
python scripts/build_nexus_host_runtime.py --target linux
python scripts/build_nexus_host_bundle.py --target linux \
  --website-url 'https://kzlca.github.io/nexus-lab/'
```

Output: `build/host/NEXUS-LAB-Host-linux-x86_64.zip`.

### Windows using Wine

PyInstaller must run under a Windows Python interpreter to make Windows binaries. The build helper uses Windows CPython inside Wine; it does not try to convert Linux executables into `.exe` files.

Install a 64-bit Windows Python 3.11+ into a Wine prefix with Tcl/Tk and pip enabled. Then set `NEXUS_WINE_PYTHON` to its Windows path and run:

```bash
cd /path/to/nexus-lab
export NEXUS_WINE_PYTHON='C:\\Python311\\python.exe'
bash scripts/build_nexus_host_windows_wine.sh
```

Output: `build/host/NEXUS-LAB-Host-windows-x86_64.zip`.

Wine-based Windows builds are a compatibility experiment, not a substitute for final acceptance on real Windows. Verify the archive with `unzip -t`, then test installation, firewall permissions, hosting startup, Firefox/Chromium join and shutdown on a Windows computer before distributing it.

## Important constraints

- The Host App must be running and report **READY** before browser workstations can be reserved or screen sharing can be relayed.
- This is not public Internet matchmaking. The coordinator advertises a private LAN address only.
- Guest credentials are bearer tokens. Do not publish or share another participant's invitation.
- Browser screen sharing still requires the participant to approve the browser's screen picker. The Host App does not silently capture the desktop.
- Agent Shadi is not required to host or join the shared 3D room.
