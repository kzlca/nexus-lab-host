# NEXUS LAB Host App — Standalone Packaging Design

## Package contents

The Host App is built as two PyInstaller onedir applications:

- `runtime/gui/nexus-host-app/`: windowed desktop GUI.
- `runtime/engine/nexus-host-runtime/`: console runtime dispatcher for the certificate setup server, Host Companion, host supervisor, coordinator and local worker.

The GUI starts the engine with an explicit component selector. The engine starts its child roles the same way. This avoids `sys.executable` accidentally launching the GUI binary as a console service, and it avoids requiring a system Python installation on a host computer.

The package also contains a small branding asset, default website configuration, start/install scripts and a placeholder server working directory. Python modules are embedded in the frozen binaries; Python source, `requirements.lock`, virtual environments, database files, `.env`, worker credentials, user configuration, TLS keys and session data are not included.

GitHub Pages mode does not include `build/web`, the Godot `.pck` or `.wasm` files. The browser downloads the public game from GitHub Pages. Local HTTPS Web export mode remains available for a local host website and includes the complete `build/web` export.

## Runtime process chain

```text
NEXUS LAB Host GUI
  ├─ engine: web-server
  │    └─ LAN certificate setup endpoint (TCP 8000)
  └─ engine: host-companion (127.0.0.1:8790)
       └─ engine: host-service
            ├─ engine: coordinator (LAN TCP 8787)
            └─ engine: worker (loopback TCP 8788)
```

The Host Companion remains loopback-only. Exact website-origin allowlisting and TLS certificate handling remain in the existing application code. The LAN CA private key stays in the per-user configuration directory and is never packaged.

## Build platforms

PyInstaller is not a cross-compiler. Build Linux binaries with Linux Python. For Windows, run Windows CPython and PyInstaller. The Wine helper launches Windows CPython from the Linux checkout and asks it to write the Windows runtime into the shared project directory. This method must be validated on a real Windows computer before release.

## Why cryptography is bundled

TLS certificate generation uses the Python `cryptography` package instead of invoking an external `openssl` command. The Host App freezes that package into the GUI binary, so the target computer does not need a separate OpenSSL installation.

## Validation requirements before distribution

- `python -m py_compile` on changed Python modules.
- Focused Host App, companion, TLS and bundle-builder tests.
- Linux and Windows runtime manifests identify both GUI and engine executables and contain SHA-256 hashes.
- ZIP integrity check succeeds and GitHub Pages mode contains no Web export.
- On Linux and Windows: install, start Host, confirm **READY**, join from a second computer, reserve a workstation, share a screen in each direction, stop hosting, restart, and verify no coordinator/worker process is left behind.
- On Windows: verify firewall prompt/rules, windowed GUI launch, console service logs and TLS certificate persistence under a standard non-admin account.
