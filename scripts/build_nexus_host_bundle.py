#!/usr/bin/env python3
"""Package a frozen, host-only NEXUS LAB Host App for Linux or Windows.

Run scripts/build_nexus_host_runtime.py first using the target platform's
Python interpreter. The resulting ZIP contains no Python source runtime,
Python installer requirement, game export (for GitHub Pages mode), database,
configuration or user/session data.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

from nexus_host_app import is_github_pages_url, normalize_website_url, website_server_port


def prepare_web_export_cache(web_dir: Path) -> str:
    """Make local-export assets use durable content-versioned cache validators."""
    worker = web_dir / "index.service.worker.js"
    manifest_path = web_dir / "nexus-web-assets.json"
    if not worker.is_file():
        raise FileNotFoundError("The Godot Web export is missing index.service.worker.js")
    digest = hashlib.sha256()
    payload_files = sorted(
        path for path in web_dir.iterdir()
        if path.is_file() and path.name not in {worker.name, manifest_path.name}
    )
    if not payload_files:
        raise ValueError("The Godot Web export contains no payload files")
    hashes: dict[str, dict[str, object]] = {}
    for asset in payload_files:
        asset_hash = hashlib.sha256()
        with asset.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                asset_hash.update(block)
        hex_hash = asset_hash.hexdigest()
        hashes[asset.name] = {"sha256": hex_hash, "size": asset.stat().st_size}
        digest.update(asset.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(hex_hash))
    fingerprint = digest.hexdigest()

    source = worker.read_text(encoding="utf-8")
    source, version_count = re.subn(
        r"const CACHE_VERSION = ['\"][^'\"]*['\"];",
        f"const CACHE_VERSION = 'nexus-{fingerprint}';",
        source, count=1,
    )
    if version_count != 1:
        raise ValueError("Could not locate Godot's CACHE_VERSION in index.service.worker.js")
    source, cache_count = re.subn(
        r"cache\.put\(event\.request, response\.clone\(\)\);",
        "try { await cache.put(event.request, response.clone()); } catch (error) { console.warn('NEXUS cache write failed:', error); }",
        source, count=1,
    )
    if cache_count == 0 and "await cache.put(event.request, response.clone());" not in source:
        raise ValueError("Could not locate the service-worker response cache write")
    worker.write_text(source, encoding="utf-8")
    hashes[worker.name] = {"sha256": hashlib.sha256(worker.read_bytes()).hexdigest(), "size": worker.stat().st_size}
    manifest_path.write_text(
        json.dumps({"fingerprint": fingerprint, "files": hashes}, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return fingerprint


def _runtime_paths(runtime: Path, target: str) -> tuple[Path, Path]:
    suffix = ".exe" if target == "windows" else ""
    gui = runtime / "gui" / "nexus-host-app" / ("nexus-host-app" + suffix)
    engine = runtime / "engine" / "nexus-host-runtime" / ("nexus-host-runtime" + suffix)
    return gui, engine


def _validate_runtime_manifest(runtime: Path, target: str, gui_binary: Path, engine_binary: Path) -> None:
    manifest_path = runtime / "host-runtime-manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Frozen Host App runtime manifest is missing: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Frozen Host App runtime manifest is invalid: {exc}") from exc
    if manifest.get("target") != target or manifest.get("architecture") != "x86_64":
        raise ValueError(
            f"Frozen Host App runtime target mismatch: expected {target}/x86_64, "
            f"got {manifest.get('target')}/{manifest.get('architecture')}."
        )
    for role, binary in (("gui", gui_binary), ("engine", engine_binary)):
        record = (manifest.get("components") or {}).get(role) or {}
        try:
            relative = Path(str(record["path"]))
            expected = str(record["sha256"]).lower()
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Runtime manifest is missing the {role} binary record.") from exc
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"Runtime manifest contains an unsafe {role} path.")
        actual_path = runtime / relative
        if actual_path.resolve() != binary.resolve():
            raise ValueError(f"Runtime manifest {role} path does not match the expected package layout.")
        digest = hashlib.sha256(actual_path.read_bytes()).hexdigest()
        if digest != expected:
            raise ValueError(f"Frozen Host App {role} binary does not match its runtime manifest SHA-256.")


def _copy_runtime(runtime: Path, destination: Path) -> int:
    if not runtime.is_dir():
        raise FileNotFoundError(f"Frozen Host App runtime is missing: {runtime}. Build it first.")
    files = sorted(runtime.rglob("*"))
    regular = [path for path in files if path.is_file()]
    if not regular:
        raise FileNotFoundError(f"Frozen Host App runtime contains no files: {runtime}")
    for path in files:
        if path.is_symlink():
            raise ValueError(f"Frozen Host App runtime contains an unsupported symbolic link: {path}")
        if path.is_dir():
            continue
        target = destination / path.relative_to(runtime)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    return len(regular)


def build_bundle(
    root: Path,
    output: Path,
    website_url: str,
    target: str = "linux",
    runtime_dir: Path | None = None,
) -> tuple[Path, str, int]:
    if target not in {"linux", "windows"}:
        raise ValueError("Host App packages support target 'linux' or 'windows'.")
    root = root.resolve()
    page_url, origin = normalize_website_url(website_url)
    local_web_export = website_server_port(page_url) is not None
    external_pages = not local_web_export and is_github_pages_url(page_url)
    if not local_web_export and not external_pages:
        raise ValueError("Host App supports either the bundled local HTTPS Web export or an HTTPS GitHub Pages URL (*.github.io).")
    if not local_web_export and page_url.split(":", 1)[0].lower() != "https":
        raise ValueError("An externally hosted game website must use HTTPS.")

    assets = [
        root / "godot" / "assets" / "branding" / "NEXUS-LAB-app-icon-concept.png",
        root / "scripts" / "start_nexus_host_linux.sh",
        root / "scripts" / "start_nexus_host_windows.bat",
        root / "scripts" / "install_nexus_host_linux.sh",
        root / "scripts" / "install_nexus_host_windows.bat",
        root / "scripts" / "install_nexus_host_windows.ps1",
    ]
    missing = [path.relative_to(root).as_posix() for path in assets if not path.is_file()]
    if missing:
        raise FileNotFoundError("Cannot build Host App; required package assets are missing: " + ", ".join(missing))

    runtime = runtime_dir or root / "build" / "host" / "runtime" / f"{target}-x86_64"
    gui_binary, engine_binary = _runtime_paths(runtime, target)
    absent = [path.relative_to(runtime).as_posix() for path in (gui_binary, engine_binary) if not path.is_file()]
    if absent:
        raise FileNotFoundError(
            "Frozen Host App binaries are missing: " + ", ".join(absent)
            + f". Run scripts/build_nexus_host_runtime.py with {target} Python first."
        )
    _validate_runtime_manifest(runtime, target, gui_binary, engine_binary)

    web_export = root / "build" / "web"
    if local_web_export:
        required_web_files = [web_export / "index.html"]
        missing_web = [str(path.relative_to(root)) for path in required_web_files if not path.is_file()]
        if not web_export.is_dir():
            missing_web.append("build/web/")
        if not list(web_export.glob("*.wasm")):
            missing_web.append("build/web/*.wasm")
        if not list(web_export.glob("*.pck")):
            missing_web.append("build/web/*.pck")
        if missing_web:
            raise FileNotFoundError(
                "The Host App is configured to serve the local Godot Web export, but it is incomplete: "
                + ", ".join(missing_web) + ". Export the Godot Web preset to build/web first."
            )
        for current, dirnames, filenames in os.walk(web_export, followlinks=False):
            current_path = Path(current)
            if any((current_path / name).is_symlink() for name in dirnames + filenames):
                raise ValueError("The build/web export contains a symbolic link; remove it before packaging.")

    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"nexus-host-kit-{target}-") as temp_name:
        staging = Path(temp_name) / "NEXUS-LAB-Host"
        staging.mkdir(parents=True)
        runtime_destination = staging / "runtime"
        runtime_count = _copy_runtime(runtime, runtime_destination)
        for source in assets:
            target_path = staging / source.relative_to(root)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target_path)
            if source.suffix == ".sh":
                target_path.chmod(target_path.stat().st_mode | 0o111)
        # The LAN supervisor uses this writable-independent directory as its
        # subprocess working directory; all server code is embedded in PyInstaller.
        (staging / "server").mkdir(parents=True)
        (staging / "server" / ".runtime-root").write_text("NEXUS LAB frozen runtime\n", encoding="utf-8")
        if (root / "LICENSE").is_file():
            shutil.copy2(root / "LICENSE", staging / "LICENSE")
        if local_web_export:
            destination = staging / "build" / "web"
            for source in sorted(web_export.rglob("*")):
                if source.is_dir():
                    continue
                if source.is_symlink() or not source.is_file():
                    raise ValueError(f"Unsupported non-regular Web export file: {source.relative_to(root)}")
                target_path = destination / source.relative_to(web_export)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target_path)
            web_fingerprint = prepare_web_export_cache(destination)
        else:
            web_fingerprint = "external-github-pages"

        defaults = {
            "website_url": page_url,
            "website_origin": origin,
            "bundle_version": "1.0.0",
            "delivery_mode": "local-web-export" if local_web_export else "github-pages",
            "target": target,
        }
        (staging / "host-defaults.json").write_text(json.dumps(defaults, indent=2) + "\n", encoding="utf-8")
        if local_web_export:
            mode_instructions = """FIRST START
-----------
1. Open NEXUS LAB Host and click START HOSTING. The app serves the local game
   website, starts the private LAN coordinator and worker, and starts the
   certificate setup page and loopback Host Companion.
2. On each guest device, open the Certificate Setup URL shown by the Host App,
   compare its SHA-256 fingerprint, install the public CA as a trusted root,
   and restart the browser. Firefox users must import it under Settings →
   Privacy & Security → Certificates → View Certificates → Authorities.
3. Open the Secure Game URL shown by the Host App. The browser joins the host
   from the LAN URL. Allow browser Local Network Access if prompted.

Allow inbound TCP 8000 (public CA setup), 8443 (HTTPS game) and 8787 (HTTPS
coordinator) on the host's private-network firewall. Port 8788 and 8790 remain
loopback-only. No router port forwarding is required.
"""
        else:
            mode_instructions = """FIRST START
-----------
1. Open NEXUS LAB Host from the application menu / Start Menu and click START
   HOSTING. The Host App starts the coordinator, local worker, certificate
   setup service and loopback Host Companion. GitHub Pages continues to deliver
   the game website; the Host App does not download a second game copy.
2. Open a Certificate Setup URL shown by the Host App on every guest device.
   Compare the SHA-256 fingerprint, then install the public CA as a trusted
   root. Firefox users must import it under Settings → Privacy & Security →
   Certificates → View Certificates → Authorities and enable website trust.
3. Guests open https://kzlca.github.io/nexus-lab/play/ and use Join Host to
   connect to the host computer's private LAN IPv4 address. Allow Local Network
   Access when prompted. The host can also open the same game page and join
   its own room to use the 3D workspace.

Allow inbound TCP 8000 (public CA setup) and 8787 (HTTPS coordinator) on the
host's private-network firewall. Port 8788 and 8790 remain loopback-only. No
router port forwarding or public internet hosting is enabled.
"""
        readme = f"""NEXUS LAB HOST APP 1.0.0 — {target.upper()} x86_64
===============================================

This is a standalone NEXUS LAB Host application. It does not include the game
client or a Godot installer. Players continue to use the browser game.

Game Website: {page_url}
Trusted website origin: {origin}
Delivery mode: {defaults['delivery_mode']}
Runtime files: {runtime_count}
Web export: {web_fingerprint}

INSTALL
-------
Linux: Extract this ZIP and run scripts/install_nexus_host_linux.sh.
Windows: Extract this ZIP and run scripts/install_nexus_host_windows.bat.

The Host App bundles its Python runtime and server dependencies. Target
computers do not need Python, pip, Tkinter, or OpenSSL installed.

{mode_instructions}

SECURITY
--------
The Host App trusts only the exact website origin configured above. Wildcard
and null origins are forbidden. The certificate setup service publishes only
the public CA certificate; the CA private key remains in the host user's
private configuration directory. Do not delete that directory after guests
have trusted the CA. Quick LAN join uses guest-role credentials only and does
not expose the host/admin token. Use NEXUS LAB only on a trusted private LAN.

TROUBLESHOOTING
---------------
- If hosting fails, open the Host App log folder from the Host App dashboard or
  inspect the per-user NEXUS LAB Host App state directory.
- Allow inbound TCP 8000 and 8787 on the host's private-network firewall.
- If a browser cannot join, verify the host IP, CA trust, Local Network Access
  permission and that the Host App reports the room as READY.
- For certificate errors, reopen the certificate setup URL, compare its SHA-256
  fingerprint with the Host App, install the CA and restart the browser.
- Stop hosting before closing the Host App so managed services shut down cleanly.
"""
        (staging / "README-HOST.txt").write_text(readme, encoding="utf-8")

        output.unlink(missing_ok=True)
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=8) as archive:
            for path in sorted(staging.rglob("*")):
                if path.is_file():
                    archive.write(path, (Path("NEXUS-LAB-Host") / path.relative_to(staging)).as_posix())
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    return output, digest, runtime_count + len(assets) + 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--target", choices=("linux", "windows"), default="linux")
    parser.add_argument("--runtime-dir", default="")
    parser.add_argument("--output", default="")
    parser.add_argument("--website-url", default="https://kzlca.github.io/nexus-lab/",
                        help="Full game website URL; defaults to the public NEXUS LAB GitHub Pages site.")
    args = parser.parse_args(argv)
    root = Path(args.project_root).expanduser().resolve()
    runtime = Path(args.runtime_dir).expanduser().resolve() if args.runtime_dir else None
    output = Path(args.output) if args.output else root / "build" / "host" / f"NEXUS-LAB-Host-{args.target}-x86_64.zip"
    if not output.is_absolute():
        output = root / output
    try:
        path, digest, count = build_bundle(root, output, args.website_url, args.target, runtime)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(f"Standalone Host App created: {path}")
    print(f"Runtime files packaged: {count}")
    print(f"SHA256: {digest}")
    print("No game export was included for GitHub Pages mode.")
    print("No databases, user configuration, .env files, virtual environments, tokens or session data were included.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
