# NEXUS LAB Host App

Standalone host software for running a **private NEXUS LAB multiplayer room** on a computer in your local network. The browser game remains at <https://kzlca.github.io/nexus-lab/play/>; this repository contains only the host application, its source, tests, packaging tools, and documentation.

## Download and install

Download the matching standalone ZIP from the project's **GitHub Releases**:

- **Linux x86_64:** `NEXUS-LAB-Host-linux-x86_64.zip`
- **Windows x86_64:** `NEXUS-LAB-Host-windows-x86_64.zip`

Download the matching checksum file from the same release and verify the ZIP before installing. Choose the ready-to-run ZIP under **Release assets**; do not download GitHub's **Source code** archive by mistake.

- **Linux:** extract the ZIP, open a terminal in the extracted `NEXUS-LAB-Host` folder, and run `bash scripts/install_nexus_host_linux.sh`. Launch **NEXUS LAB Host** from your application menu. No `sudo`, Python, pip, Tkinter or OpenSSL installation is required.
- **Windows:** extract the ZIP, open the extracted `NEXUS-LAB-Host` folder and its `scripts` subfolder, then double-click `install_nexus_host_windows.bat`. Launch **NEXUS LAB Host** from the Start menu. No Python installation is required; allow firewall access on **Private networks only** if prompted.
- **macOS:** no native macOS binary is currently published.

**New users:** follow the complete [step-by-step installation guide](docs/INSTALLING-NEXUS-LAB-HOST.md), including first launch, guest certificate setup, network permissions, upgrades and safe uninstall.

The standalone Linux/Windows packages bundle the Python runtime and server dependencies. They do not contain the browser game, a Godot game export, user databases, TLS private keys, configuration, `.env` files, or session data.
## What the Host App does

The Host App starts the LAN certificate setup endpoint, HTTPS coordinator, local host worker, and loopback Host Companion. Guests open the browser game and connect to the host computer's private IPv4 address. GitHub Pages serves the static game files; it does **not** host the live room coordinator.

This is LAN/private-network hosting, not public matchmaking:

- Host and guests must be on the same trusted LAN or a private VPN that routes between them.
- Allow inbound TCP **8000** (certificate setup) and **8787** (HTTPS coordinator) on the host's private-network firewall.
- TCP **8788** and **8790** are loopback-only.
- Do not configure router port forwarding. Do not expose these services to the public Internet.
- The Host App must remain running while the room is active. Stop hosting before closing it.
- Browser screen sharing requires the user to approve the browser's screen picker; the Host App does not capture screens silently.

## Quick start: host computer

1. Download the matching release ZIP, verify its checksum, and follow the [complete installation guide](docs/INSTALLING-NEXUS-LAB-HOST.md).
2. Launch **NEXUS LAB Host** from the application menu (Linux) or Start menu (Windows).
3. Confirm the website address is `https://kzlca.github.io/nexus-lab/`.
4. Press **Start Hosting** and wait for **READY**.
5. Share the Certificate Setup URL and host's private LAN IPv4 address with guests. Before they trust the public CA certificate, compare the SHA-256 fingerprint shown by the page with the fingerprint shown in the Host App.
6. Keep the Host App open while players are connected.

## Quick start: guest computer

1. Open <https://kzlca.github.io/nexus-lab/play/>.
2. On the guest device, open the certificate setup URL provided by the host and verify the SHA-256 fingerprint out-of-band with the host.
3. Install the downloaded **public root CA certificate** into the operating system/browser's Trusted Root Authorities store. Never install or share the CA private key. Restart the browser after installation.
4. Firefox maintains its own certificate authority store in some configurations: open Settings → Privacy & Security → Certificates → View Certificates → Authorities, import the CA, and enable website identification trust.
5. Use **Join Host** and enter the host's private LAN IPv4 address, for example `192.168.88.252`. Allow Local Network Access when the browser prompts.
6. Once connected, join a workstation. Screen sharing is started by the browser's screen-sharing controls.

Only trust a certificate from a host you control on a network you trust. Never accept a certificate based only on its common name; compare the fingerprint displayed by both devices.

## Run from source (Linux and macOS)

Source mode requires CPython 3.11 or newer, pip, and Tkinter. On macOS, install a Python distribution that includes a working Tcl/Tk (the official python.org installer is a practical option). Verify Tkinter before proceeding:

```bash
python3 --version
python3 -m tkinter
```

On Manjaro/Arch, install system Python and Tkinter if needed:

```bash
sudo pacman -S --needed python tk
```

On Ubuntu/Debian:

```bash
sudo apt install python3 python3-venv python3-tk
```

Then from the repository root:

```bash
python3 -m venv .venv-host
source .venv-host/bin/activate
python -m pip install --upgrade pip
python -m pip install -r server/requirements.lock
PYTHONPATH="$PWD/server:$PWD/scripts" python scripts/nexus_host_app.py
```

Do not run source mode as root. The Host App stores settings, its database, logs, and TLS credentials in the current user's platform-specific application-data directories. Back up these directories before manually changing or removing them.

## Run from source (Windows)

Install 64-bit CPython 3.11+ with Tcl/Tk selected in the Python installer. Open PowerShell in the repository directory:

```powershell
py -3.11 -m venv .venv-host
.\.venv-host\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r server\requirements.lock
$env:PYTHONPATH = "$((Resolve-Path server).Path);$((Resolve-Path scripts).Path)"
python scripts\nexus_host_app.py
```

If PowerShell blocks activation, use the Python executable directly:

```powershell
.\.venv-host\Scripts\python.exe -m pip install -r server\requirements.lock
$env:PYTHONPATH = "$((Resolve-Path server).Path);$((Resolve-Path scripts).Path)"
.\.venv-host\Scripts\python.exe scripts\nexus_host_app.py
```

## Build standalone packages from source

Build each native target on that target's OS. PyInstaller is not a cross-compiler.

### Linux x86_64

```bash
python3 -m venv .venv-host-build
source .venv-host-build/bin/activate
python -m pip install --upgrade pip
# Keep the hash-locked runtime requirements in their own pip transaction.
python -m pip install --require-hashes -r server/requirements.lock
# PyInstaller/cryptography build tools and pytest are pinned separately from the runtime lock.
python -m pip install -r packaging/requirements-build.txt pytest==8.4.2
python -m pytest -q \
  tests/test_nexus_host_companion_packaged.py \
  tests/test_nexus_web_host_companion.py \
  tests/test_nexus_host_app.py \
  tests/test_nexus_host_process.py \
  tests/test_nexus_lan_https.py \
  tests/test_build_nexus_host_bundle.py
python scripts/build_nexus_host_runtime.py --target linux
python scripts/build_nexus_host_bundle.py --target linux \
  --website-url 'https://kzlca.github.io/nexus-lab/'
unzip -t build/host/NEXUS-LAB-Host-linux-x86_64.zip
sha256sum build/host/NEXUS-LAB-Host-linux-x86_64.zip
```

### Windows x86_64 (native Windows Python)

```powershell
py -3.11 -m venv .venv-host-build
.\.venv-host-build\Scripts\Activate.ps1
python -m pip install --upgrade pip
# Keep the hash-locked runtime requirements in their own pip transaction.
python -m pip install --require-hashes -r server\requirements.lock
# PyInstaller/cryptography build tools and pytest are pinned separately from the runtime lock.
python -m pip install -r packaging\requirements-build.txt pytest==8.4.2
python -m pytest -q tests\test_nexus_host_companion_packaged.py tests\test_nexus_web_host_companion.py tests\test_nexus_host_app.py tests\test_nexus_host_process.py tests\test_nexus_lan_https.py tests\test_build_nexus_host_bundle.py
python scripts\build_nexus_host_runtime.py --target windows
python scripts\build_nexus_host_bundle.py --target windows --website-url "https://kzlca.github.io/nexus-lab/"
Get-FileHash build\host\NEXUS-LAB-Host-windows-x86_64.zip -Algorithm SHA256
```

Install and test the Windows package on a real Windows computer before publishing it. Confirm firewall prompts/rules, START HOSTING → READY, CA persistence after restart, guest join, workstation reservation, screen sharing in both directions, and clean shutdown.

### macOS source/build status

The current frozen package builder targets Linux and Windows only. macOS users can run the open source Host App using the source instructions above. A native macOS `.app`/`.dmg` requires a separate macOS build and acceptance test; this project does not claim that a macOS binary is available.

## Build artifacts and GitHub Releases

The Actions workflow is **manual-only**. One run builds Linux and Windows packages in parallel on their native GitHub-hosted runners. It runs the Host App tests before compiling, verifies the ZIP contents and runtime manifest, rejects obvious private-data/game-export files, and writes a SHA-256 checksum for each platform.

The workflow deliberately does **not** create a GitHub Release or rebuild packages when a version tag is pushed. This lets you test both exact artifacts before publishing them and avoids spending a second Actions run for the same binaries.

1. Open **Actions → Build NEXUS LAB Host App (manual) → Run workflow** and select `main`.
2. Choose `all` for a fresh two-platform build, or `linux` / `windows` to build only that platform. The selected value controls the matrix itself, so unselected jobs are not created.
3. Wait for the selected job(s) to finish successfully. Each successful job uploads its platform ZIP and checksum file.
4. Download the artifacts from the workflow run summary, verify the checksums, and test installation, Start Hosting, LAN guest joining, screen sharing and clean shutdown on both operating systems.
5. After both packages pass acceptance testing, create a GitHub Release manually and attach the two Host App ZIPs plus `SHA256SUMS-linux.txt` and `SHA256SUMS-windows.txt`.

GitHub Actions artifacts expire after 30 days by default in this workflow. Save the downloaded packages and checksums locally before they expire.

## Security and privacy

- Never publish `.env`, database files, user configuration, session tokens, TLS private keys, or the user's private CA directory.
- The public CA certificate may be shared to establish trust; its private key must remain only on the host.
- Do not expose ports 8000/8787 to the public Internet.
- Guest tokens are credentials. Keep them private.
- Review firewall permissions and use only a trusted LAN/private VPN.

## Troubleshooting

- **Host is not READY:** inspect the Host App's log folder and verify that ports 8000 and 8787 are available.
- **Guest cannot connect:** confirm the host's current private IPv4 address, both devices' LAN connectivity, the host firewall, and browser Local Network Access permission.
- **Certificate error:** reopen the current host's certificate setup page, compare the SHA-256 fingerprint, install that host's public CA as a trusted root, and fully restart the browser. Do not reuse a certificate from another host profile.
- **Port already in use:** close any older Host App instance cleanly before starting another.
- **No screen share:** confirm the guest is connected and approve the browser's screen picker.

See `docs/NEXUS-LAB-HOST-APP-QUICKSTART.md` and `docs/NEXUS-LAB-HOST-APP-STANDALONE-PACKAGING.md` for additional setup and architecture details.
