# Building and maintaining NEXUS LAB Host App

This document is for contributors and maintainers. End users should use the [installation guide](INSTALLING-NEXUS-LAB-HOST.md), not the source-build instructions below.

## Development setup and source mode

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

## CI builds and manual release process

## Build artifacts and GitHub Releases

The Actions workflow is **manual-only**. One run builds Linux and Windows packages in parallel on their native GitHub-hosted runners. It runs the Host App tests before compiling, verifies the ZIP contents and runtime manifest, rejects obvious private-data/game-export files, and writes a SHA-256 checksum for each platform.

The workflow deliberately does **not** create a GitHub Release or rebuild packages when a version tag is pushed. This lets you test both exact artifacts before publishing them and avoids spending a second Actions run for the same binaries.

1. Open **Actions → Build NEXUS LAB Host App (manual) → Run workflow** and select `main`.
2. Choose `all` for a fresh two-platform build, or `linux` / `windows` to build only that platform. The selected value controls the matrix itself, so unselected jobs are not created.
3. Wait for the selected job(s) to finish successfully. Each successful job uploads its platform ZIP and checksum file.
4. Download the artifacts from the workflow run summary, verify the checksums, and test installation, Start Hosting, LAN guest joining, screen sharing and clean shutdown on both operating systems.
5. After both packages pass acceptance testing, create a GitHub Release manually and attach the two Host App ZIPs plus `SHA256SUMS-linux.txt` and `SHA256SUMS-windows.txt`.

GitHub Actions artifacts expire after 30 days by default in this workflow. Save the downloaded packages and checksums locally before they expire.

## Related documentation

- [End-user installation](INSTALLING-NEXUS-LAB-HOST.md)
- [LAN quick start](NEXUS-LAB-HOST-APP-QUICKSTART.md)
- [Standalone packaging design](NEXUS-LAB-HOST-APP-STANDALONE-PACKAGING.md)
