#!/usr/bin/env python3
"""Serve the NEXUS LAB Godot Web export, optionally with trusted LAN TLS.

When TLS is enabled, the game is served on the HTTPS port. A deliberately tiny
HTTP bootstrap endpoint may also be opened to distribute only the public local
CA certificate and trust-install helper; it never serves game files or API data.
"""
from __future__ import annotations

import argparse
import functools
import os
import hashlib
import http.server
import html
import json
import pathlib
import ssl
import sys
import threading
import urllib.parse
import webbrowser

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_EXPORT_DIR = PROJECT_ROOT / "build" / "web"
HEALTH_PATH = "/__nexus_health"
BOOTSTRAP_HEALTH_PATH = "/__nexus_bootstrap_health"
CA_DOWNLOAD_PATH = "/nexus-lab-lan-ca.crt"
ASSET_MANIFEST = "nexus-web-assets.json"


@functools.lru_cache(maxsize=8)
def _load_asset_manifest(path: str, mtime_ns: int, size: int) -> dict[str, object]:
    try:
        value = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        files = value.get("files", {}) if isinstance(value, dict) else {}
        return files if isinstance(files, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


class GodotWebHandler(http.server.SimpleHTTPRequestHandler):
    server_version = "NEXUS-LAB-Web/2"

    def guess_type(self, path: str) -> str:
        suffix = pathlib.Path(path).suffix.lower()
        if suffix == ".wasm":
            return "application/wasm"
        if suffix == ".pck":
            return "application/octet-stream"
        if suffix in {".js", ".mjs"}:
            return "text/javascript"
        if suffix == ".webmanifest":
            return "application/manifest+json"
        return super().guess_type(path)

    def end_headers(self) -> None:
        # Game assets are safe to retain locally, but are revalidated on reload.
        # This avoids re-downloading the large PCK/WASM while still noticing a
        # changed export at the same URL. Health probes remain explicitly no-store.
        cache_control = "no-store" if getattr(self, "_nexus_no_store", False) else "private, no-cache, must-revalidate"
        self.send_header("Cache-Control", cache_control)
        etag = getattr(self, "_nexus_etag", None)
        if etag:
            self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-NEXUS-LAB-Web-Server", "1")
        # Godot Web exports that use SharedArrayBuffer require cross-origin
        # isolation. Same-origin export assets satisfy this policy.
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def send_head(self):
        """Add a stable validator and return 304 for an unchanged static file."""
        path = self.translate_path(self.path)
        try:
            stat = os.stat(path)
        except OSError:
            return super().send_head()
        if not os.path.isfile(path):
            return super().send_head()
        # Prefer the Host Kit's strong content hash. It remains stable when an
        # identical export is rebuilt with different filesystem timestamps.
        root = pathlib.Path(self.directory or os.getcwd()).resolve()
        manifest_path = root / ASSET_MANIFEST
        manifest: dict[str, object] = {}
        try:
            manifest_stat = manifest_path.stat()
            manifest = _load_asset_manifest(str(manifest_path), manifest_stat.st_mtime_ns, manifest_stat.st_size)
        except OSError:
            pass
        relative = os.path.relpath(path, root).replace(os.sep, "/")
        record = manifest.get(relative) if isinstance(manifest, dict) else None
        content_hash = record.get("sha256") if isinstance(record, dict) else None
        etag = f'"sha256-{content_hash}"' if isinstance(content_hash, str) and len(content_hash) == 64 else f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
        self._nexus_etag = etag
        supplied = self.headers.get("If-None-Match")
        if supplied:
            tags = {item.strip() for item in supplied.split(",")}
            if "*" in tags or etag in tags:
                self.send_response(304)
                self.end_headers()
                return None
            # If-None-Match takes precedence over If-Modified-Since.
            if "If-Modified-Since" in self.headers:
                del self.headers["If-Modified-Since"]
        return super().send_head()

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if urllib.parse.urlsplit(self.path).path == HEALTH_PATH:
            self._nexus_no_store = True
            bind_host, bind_port = self.server.server_address[:2]
            body = json.dumps({
                "ok": True,
                "service": "nexus-lab-web-export",
                "version": 2,
                "bind_host": str(bind_host),
                "port": int(bind_port),
                "tls": isinstance(self.connection, ssl.SSLSocket),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def log_message(self, fmt: str, *args: object) -> None:
        print("[NEXUS Web Server] " + (fmt % args), flush=True)


class WebExportServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class CertificateBootstrapHandler(http.server.BaseHTTPRequestHandler):
    """HTTP bootstrap page with only public CA/trust helper downloads."""
    server_version = "NEXUS-LAB-Certificate-Setup/1"

    def _send(self, code: int, content_type: str, body: bytes, disposition: str = "") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline';")
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path == BOOTSTRAP_HEALTH_PATH:
            host, port = self.server.server_address[:2]
            body = json.dumps({
                "ok": True,
                "service": "nexus-lab-certificate-bootstrap",
                "bind_host": host,
                "port": port,
                "ca_fingerprint": self.server.ca_fingerprint,
            }).encode()
            self._send(200, "application/json; charset=utf-8", body)
            return
        if path == CA_DOWNLOAD_PATH:
            try:
                payload = self.server.ca_file.read_bytes()
            except OSError:
                self._send(404, "text/plain; charset=utf-8", b"NEXUS LAB CA certificate is unavailable.\n")
                return
            self._send(200, "application/x-x509-ca-cert", payload,
                       'attachment; filename="NEXUS-LAB-LAN-CA.crt"')
            return
        if path in {"/", "/index.html"}:
            fingerprint = html.escape(self.server.ca_fingerprint)
            cert_link = html.escape(CA_DOWNLOAD_PATH, quote=True)
            page = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>NEXUS LAB · Secure LAN setup</title>
<style>body{{font:16px system-ui,sans-serif;max-width:760px;margin:48px auto;padding:0 20px;line-height:1.55;color:#18212b}}code{{overflow-wrap:anywhere}}a{{color:#075ca8}}li{{margin:10px 0}}.fingerprint{{padding:14px;background:#eef3f8;border-radius:8px;overflow-wrap:anywhere}}</style>
<h1>NEXUS LAB · Secure LAN setup</h1>
<p>Install the NEXUS LAB local certificate once on each computer that will join this host. This lets the browser open the game and its secure multiplayer connections over your private network.</p>
<p><a href="{cert_link}">Download NEXUS-LAB-LAN-CA.crt</a></p>
<h2>Verify this fingerprint first</h2>
<p>Compare this SHA-256 fingerprint with the one shown in the NEXUS LAB Host App on the host computer. Do not install the certificate unless they match.</p>
<div class="fingerprint"><code>{fingerprint}</code></div>
<h2>Install on Windows</h2>
<ol><li>Download the certificate.</li><li>Double-click <code>NEXUS-LAB-LAN-CA.crt</code>.</li><li>Choose <b>Install Certificate</b> → <b>Current User</b>.</li><li>Choose <b>Place all certificates in the following store</b> → <b>Trusted Root Certification Authorities</b>, then finish.</li><li>Close and reopen the browser.</li></ol>
<h2>Install on Linux (Manjaro / Arch)</h2>
<ol><li>Download the certificate.</li><li>Open a terminal in Downloads and run <code>sudo trust anchor --store NEXUS-LAB-LAN-CA.crt</code> (install <code>p11-kit</code> if the <code>trust</code> command is missing).</li><li>For Firefox, also open Settings → Privacy &amp; Security → Certificates → View Certificates → Authorities → Import; select the downloaded CA and enable trust to identify websites.</li><li>Close and reopen the browser.</li></ol>
<h2>Install on macOS</h2>
<p>Open the downloaded certificate with Keychain Access, add it to the System keychain, then set it to Always Trust. Restart the browser.</p>
<h2>Open the game</h2>
<p>After installing and trusting the certificate, open the Game Website URL configured in NEXUS LAB Host. If the game website is on GitHub Pages, enter this host computer's private LAN IPv4 address in the game's Join screen. If the game is served from the host's secure LAN URL, NEXUS LAB detects the host and joins automatically. Allow the browser's local-network permission when prompted.</p>
<p><b>Important:</b> the certificate file is public, but its fingerprint must match the value shown by the host. This setup is for a trusted private LAN only.</p>
</html>""".encode("utf-8")
            self._send(200, "text/html; charset=utf-8", page)
            return
        self._send(404, "text/plain; charset=utf-8", b"Not found. This HTTP endpoint only distributes the public NEXUS LAB CA certificate.\n")

    def log_message(self, fmt: str, *args: object) -> None:
        print("[NEXUS Certificate Setup] " + (fmt % args), flush=True)


class CertificateBootstrapServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def find_entrypoint(export_dir: pathlib.Path) -> pathlib.Path:
    index = export_dir / "index.html"
    if index.is_file():
        return index
    candidates = sorted(export_dir.glob("*.html"))
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise FileNotFoundError(
            f"No HTML export found in {export_dir}. Export the Godot Web preset first."
        )
    names = ", ".join(p.name for p in candidates)
    raise RuntimeError(
        f"More than one HTML file exists in {export_dir}: {names}. "
        "Export the Web preset to build/web/index.html."
    )


def validate_payload(entrypoint: pathlib.Path) -> list[str]:
    export_dir = entrypoint.parent
    missing = []
    if not list(export_dir.glob("*.wasm")):
        missing.append(".wasm")
    if not list(export_dir.glob("*.pck")):
        missing.append(".pck")
    if missing:
        raise FileNotFoundError(
            "The Web export is incomplete; missing " + " and ".join(missing)
            + f" file(s) in {export_dir}. Export again from Godot."
        )
    return sorted(p.name for p in export_dir.iterdir() if p.is_file())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=pathlib.Path, default=DEFAULT_EXPORT_DIR)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address; use 0.0.0.0 only for trusted LAN hosting.")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--tls-certfile", type=pathlib.Path, default=None)
    parser.add_argument("--tls-keyfile", type=pathlib.Path, default=None)
    parser.add_argument("--bootstrap-host", default="")
    parser.add_argument("--bootstrap-only", action="store_true",
                        help="Serve only the public CA setup page; do not require or serve a Godot Web export.")
    parser.add_argument("--bootstrap-port", type=int, default=8000)
    parser.add_argument("--ca-file", type=pathlib.Path, default=None)
    parser.add_argument("--ca-fingerprint", default="")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    if not 1 <= args.port <= 65535 or (args.bootstrap_host and not 1 <= args.bootstrap_port <= 65535):
        print("ERROR: port must be between 1 and 65535.", file=sys.stderr)
        return 2
    if args.bootstrap_host and not args.bootstrap_only and args.bootstrap_port == args.port:
        print("ERROR: HTTPS game and HTTP certificate bootstrap require different ports.", file=sys.stderr)
        return 2
    if args.bootstrap_only and not args.bootstrap_host:
        print("ERROR: --bootstrap-only requires --bootstrap-host.", file=sys.stderr)
        return 2
    if bool(args.tls_certfile) != bool(args.tls_keyfile):
        print("ERROR: both --tls-certfile and --tls-keyfile are required together.", file=sys.stderr)
        return 2
    if args.bootstrap_host and (not args.ca_file or not args.ca_file.is_file()):
        print("ERROR: --bootstrap-host requires an existing --ca-file.", file=sys.stderr)
        return 2

    if args.bootstrap_only:
        try:
            bootstrap_server = CertificateBootstrapServer((args.bootstrap_host, args.bootstrap_port), CertificateBootstrapHandler)
            bootstrap_server.ca_file = args.ca_file.expanduser().resolve()
            bootstrap_server.ca_fingerprint = args.ca_fingerprint or hashlib.sha256(bootstrap_server.ca_file.read_bytes()).hexdigest().upper()
        except (OSError, ValueError) as exc:
            print(f"ERROR: cannot bind LAN certificate setup server on {args.bootstrap_host}:{args.bootstrap_port}: {exc}", file=sys.stderr)
            return 2
        print("NEXUS LAB certificate setup service is ready.", flush=True)
        print(f"Setup URL: http://127.0.0.1:{bootstrap_server.server_port}/", flush=True)
        print(f"CA SHA-256 fingerprint: {bootstrap_server.ca_fingerprint}", flush=True)
        print("This service exposes only the public CA certificate and setup instructions; no game or coordinator API is served.", flush=True)
        print("Press Ctrl+C to stop.", flush=True)
        try:
            bootstrap_server.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            print("\nStopping NEXUS LAB certificate setup service…", flush=True)
        finally:
            bootstrap_server.server_close()
        return 0

    export_dir = args.directory.expanduser().resolve()
    if not export_dir.is_dir():
        print(f"ERROR: export directory does not exist: {export_dir}", file=sys.stderr)
        return 2
    try:
        entrypoint = find_entrypoint(export_dir)
        files = validate_payload(entrypoint)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    handler = functools.partial(GodotWebHandler, directory=str(export_dir))
    try:
        server = WebExportServer((args.host, args.port), handler)
        if args.tls_certfile:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(str(args.tls_certfile.expanduser().resolve()), str(args.tls_keyfile.expanduser().resolve()))
            server.socket = context.wrap_socket(server.socket, server_side=True)
    except (OSError, ssl.SSLError) as exc:
        print(f"ERROR: cannot bind secure Web export server on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 2

    bootstrap_server = None
    bootstrap_thread = None
    if args.bootstrap_host:
        try:
            bootstrap_handler = CertificateBootstrapHandler
            bootstrap_server = CertificateBootstrapServer((args.bootstrap_host, args.bootstrap_port), bootstrap_handler)
            bootstrap_server.ca_file = args.ca_file.expanduser().resolve()
            bootstrap_server.ca_fingerprint = args.ca_fingerprint or hashlib.sha256(bootstrap_server.ca_file.read_bytes()).hexdigest().upper()
            bootstrap_thread = threading.Thread(target=bootstrap_server.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True)
            bootstrap_thread.start()
        except OSError as exc:
            server.server_close()
            print(f"ERROR: cannot bind certificate setup endpoint on {args.bootstrap_host}:{args.bootstrap_port}: {exc}", file=sys.stderr)
            return 2

    scheme = "https" if args.tls_certfile else "http"
    local_url = f"{scheme}://127.0.0.1:{server.server_port}/" + urllib.parse.quote(entrypoint.name)
    total_bytes = sum(p.stat().st_size for p in export_dir.iterdir() if p.is_file())
    print("NEXUS LAB Web export server is ready.", flush=True)
    print(f"Local URL: {local_url}", flush=True)
    print(f"Export: {export_dir}", flush=True)
    print(f"Files: {len(files)} · Total: {total_bytes / (1024 * 1024):.1f} MiB", flush=True)
    if args.host in {"0.0.0.0", "::"}:
        print("LAN binding is active. Use the host computer's private LAN IP, not 0.0.0.0.", flush=True)
    else:
        print(f"Bound to {args.host} only; other computers cannot access this preview.", flush=True)
    if bootstrap_server:
        print(f"Certificate setup (public CA only): http://127.0.0.1:{bootstrap_server.server_port}/", flush=True)
        print("The setup endpoint serves only the public CA certificate; it does not serve the game or coordinator API.", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(local_url, new=2)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nStopping NEXUS LAB Web export server…", flush=True)
    finally:
        # serve_forever() has already returned (or raised KeyboardInterrupt),
        # so call server_close() directly. shutdown() here can wait forever.
        server.server_close()
        if bootstrap_server:
            bootstrap_server.shutdown()
            bootstrap_server.server_close()
        if bootstrap_thread and bootstrap_thread.is_alive():
            bootstrap_thread.join(timeout=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
