#!/usr/bin/env python3
"""Loopback-only NEXUS LAB Host Companion for the browser build.

This process is started by the computer owner, not by the WebAssembly game.
It launches the existing scripts/nexus_host_service.py in LAN mode and exposes
only a small, origin-checked lifecycle API to the owner's browser.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import secrets
import signal
import ssl
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nexus_host_process import component_command, is_packaged_runtime

COMPANION_VERSION = "1.1.0"
MAX_BODY_BYTES = 4096
ALLOWED_REQUEST_HEADERS = "Authorization, Content-Type"
ALLOWED_METHODS = "GET, POST, OPTIONS"


def normalize_origin(value: str) -> str:
    """Validate and normalize one exact HTTP(S) site origin. No wildcard origins."""
    raw = value.strip()
    if not raw or raw in {"*", "null"} or "*" in raw:
        raise ValueError("An exact website origin is required; wildcard and null origins are forbidden.")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Invalid website origin: {value!r}")
    if parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(f"Origin must contain only scheme, host and optional port: {value!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid origin port: {value!r}") from exc
    if port == 0:
        raise ValueError(f"Invalid origin port: {value!r}")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = (parsed.scheme == "http" and port == 80) or (parsed.scheme == "https" and port == 443)
    authority = host if port is None or default_port else f"{host}:{port}"
    return f"{parsed.scheme.lower()}://{authority}"


def is_loopback_address(value: str) -> bool:
    try:
        return ipaddress.ip_address(value.split("%", 1)[0]).is_loopback
    except ValueError:
        return False




def is_safe_lan_connect_url(value: str) -> bool:
    """Require the coordinator to advertise a literal, non-public LAN IP URL."""
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or port != 8787 or parsed.username or parsed.password:
        return False
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or not parsed.hostname:
        return False
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return False
    return address.version == 4 and address.is_private and not (
        address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast
    )


def state_summary(state_path: Path | None, process: subprocess.Popen[str] | None) -> dict[str, Any]:
    if state_path is None or not state_path.is_file():
        status = "starting" if process is not None and process.poll() is None else "stopped"
        return {"status": status, "message": "Waiting for the NEXUS LAB host supervisor…" if status == "starting" else "No hosted workspace is active."}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "starting", "message": "Reading the NEXUS LAB host supervisor state…"}
    if not isinstance(data, dict):
        return {"status": "starting", "message": "Waiting for valid host supervisor state…"}
    allowed = {
        "status", "stage", "message", "error", "health_error", "mode", "connect_url",
        "workspace_id", "admin_token", "local_control_token", "updated_at",
    }
    result = {key: data[key] for key in allowed if key in data}
    if process is not None and process.poll() is not None and result.get("status") not in {"stopped", "error"}:
        result["status"] = "error"
        result["error"] = f"The NEXUS LAB host supervisor exited unexpectedly (code {process.returncode})."
        result["message"] = "The NEXUS LAB host supervisor is no longer running."
    if result.get("status") != "ready":
        result.pop("admin_token", None)
        result.pop("local_control_token", None)
    return result


class CompanionController:
    def __init__(self, project_root: Path, origins: set[str], state_dir: Path) -> None:
        self.project_root = project_root
        self.origins = origins
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.state_dir.chmod(0o700)
        except OSError:
            pass
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.process: subprocess.Popen[str] | None = None
        self.state_path: Path | None = None
        self.log_stream = None

    def authorized(self, value: str) -> bool:
        supplied = value.removeprefix("Bearer ").strip() if value.startswith("Bearer ") else ""
        return bool(supplied) and secrets.compare_digest(supplied, self.token)

    def add_origins(self, values: list[str]) -> list[str]:
        """Add exact private-LAN website origins before a room is started."""
        if not isinstance(values, list) or not values or len(values) > 32:
            raise ValueError("origins must be a non-empty list of at most 32 exact website origins.")
        normalized = {normalize_origin(str(value)) for value in values}
        with self.lock:
            additions = normalized - self.origins
            for origin in additions:
                parsed = urlsplit(origin)
                try:
                    address = ipaddress.ip_address(parsed.hostname or "")
                except ValueError as exc:
                    raise ValueError("Additional website origins must use a private or loopback IP address.") from exc
                if not (address.is_private or address.is_loopback) or address.is_link_local or address.is_multicast or address.is_unspecified:
                    raise ValueError("Additional website origins must use a private or loopback IP address.")
                if parsed.scheme != "https" or parsed.port != 8443:
                    raise ValueError("Additional LAN website origins must use the secure NEXUS Web export port 8443.")
            if additions and self.process is not None and self.process.poll() is None:
                raise RuntimeError("Stop the hosted room before adding another browser website origin.")
            self.origins.update(additions)
            return sorted(self.origins)

    def status(self) -> dict[str, Any]:
        with self.lock:
            state = state_summary(self.state_path, self.process)
            if state.get("status") == "ready" and not is_safe_lan_connect_url(str(state.get("connect_url", ""))):
                # Never publish a public, loopback, hostname-based or malformed
                # endpoint as a LAN invitation. Ask the normal supervisor to stop.
                self.stop()
                return {
                    "status": "stopping",
                    "message": "The host did not report a private LAN IP address. NEXUS LAB is shutting it down instead of publishing an unsafe invite.",
                }
            return state

    def start(self) -> tuple[int, dict[str, Any]]:
        with self.lock:
            current = state_summary(self.state_path, self.process)
            if self.process is not None and self.process.poll() is None:
                return 200, {"ok": True, "status": current.get("status", "starting"), "message": current.get("message", "NEXUS LAB hosting is already active or starting.")}
            supervisor = self.project_root / "scripts" / "nexus_host_service.py"
            if not is_packaged_runtime() and not supervisor.is_file():
                return 500, {"ok": False, "error": f"Host supervisor not found: {supervisor}"}
            busy_ports: list[int] = []
            for port in (8787, 8788):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                        busy_ports.append(port)
                except OSError:
                    pass
            if busy_ports:
                ports = ", ".join(str(port) for port in busy_ports)
                return 409, {"ok": False, "error": f"A service is already listening on NEXUS LAB port(s) {ports}. Stop the existing NEXUS LAB host before starting browser hosting."}
            if self.log_stream:
                try:
                    self.log_stream.close()
                except OSError:
                    pass
                self.log_stream = None
            self.state_path = self.state_dir / f"host-{int(time.time() * 1000)}-{secrets.token_hex(4)}.json"
            stop_path = self.state_path.with_suffix(self.state_path.suffix + ".stop")
            try:
                stop_path.unlink(missing_ok=True)
            except OSError:
                pass
            log_path = self.state_dir / "host-companion.log"
            try:
                self.log_stream = log_path.open("a", encoding="utf-8")
                try:
                    log_path.chmod(0o600)
                except OSError:
                    pass
                env = os.environ.copy()
                env["NEXUS_WEB_ALLOWED_ORIGINS"] = ",".join(sorted(self.origins))
                env["PYTHONUNBUFFERED"] = "1"
                arguments = [
                    "--project-root", str(self.project_root),
                    "--state-file", str(self.state_path),
                    "--mode", "lan",
                ]
                command = component_command("host-service", supervisor, arguments, environ=env)
                self.process = subprocess.Popen(
                    command, cwd=str(self.project_root), env=env,
                    stdin=subprocess.DEVNULL, stdout=self.log_stream,
                    stderr=subprocess.STDOUT, text=True,
                    creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
                    start_new_session=(os.name == "posix"),
                )
            except OSError as exc:
                if self.log_stream:
                    self.log_stream.close()
                    self.log_stream = None
                self.process = None
                return 500, {"ok": False, "error": f"Could not start the host supervisor: {exc}"}
            return 202, {"ok": True, "status": "starting", "message": "Starting the NEXUS LAB LAN workspace…"}

    def stop(self) -> tuple[int, dict[str, Any]]:
        with self.lock:
            current = state_summary(self.state_path, self.process)
            if self.process is None or self.process.poll() is not None:
                return 200, {"ok": True, "status": current.get("status", "stopped"), "message": "No active host supervisor to stop."}
            assert self.state_path is not None
            stop_path = self.state_path.with_suffix(self.state_path.suffix + ".stop")
            try:
                stop_path.write_text("stop\n", encoding="utf-8")
                stop_path.chmod(0o600)
            except OSError as exc:
                return 500, {"ok": False, "error": f"Could not request host shutdown: {exc}"}
            return 202, {"ok": True, "status": "stopping", "message": "Stopping the NEXUS LAB LAN workspace safely…"}

    def shutdown(self) -> None:
        self.stop()
        with self.lock:
            process = self.process
        if process is not None and process.poll() is None:
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
        with self.lock:
            if self.log_stream:
                try:
                    self.log_stream.close()
                except OSError:
                    pass
                self.log_stream = None


class CompanionServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], controller: CompanionController) -> None:
        self.controller = controller
        super().__init__(address, CompanionHandler)


class CompanionHandler(BaseHTTPRequestHandler):
    server: CompanionServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Never log Authorization headers or request bodies; only method/path/status.
        sys.stderr.write("[NEXUS Host Companion] " + (fmt % args) + "\n")

    def _origin(self) -> str:
        return self.headers.get("Origin", "")

    def _origin_allowed(self) -> bool:
        origin = self._origin()
        return bool(origin) and origin in self.server.controller.origins

    def _request_is_local(self) -> bool:
        address = self.client_address[0]
        if not is_loopback_address(address):
            return False
        host = self.headers.get("Host", "")
        try:
            parsed = urlsplit("http://" + host)
            return parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        except ValueError:
            return False

    def _send_json(self, status: int, payload: dict[str, Any], *, include_cors: bool = True) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Vary", "Origin")
        if include_cors and self._origin_allowed():
            self.send_header("Access-Control-Allow-Origin", self._origin())
            self.send_header("Access-Control-Allow-Methods", ALLOWED_METHODS)
            self.send_header("Access-Control-Allow-Headers", ALLOWED_REQUEST_HEADERS)
            if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
                self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        self.wfile.write(body)

    def _guard(self) -> bool:
        if not self._request_is_local():
            self._send_json(403, {"ok": False, "error": "The Host Companion accepts loopback connections only."}, include_cors=False)
            return False
        if not self._origin_allowed():
            self._send_json(403, {"ok": False, "error": "This NEXUS LAB website origin is not allowed by the Host Companion."}, include_cors=False)
            return False
        return True

    def _authorized(self) -> bool:
        if not self.server.controller.authorized(self.headers.get("Authorization", "")):
            self._send_json(401, {"ok": False, "error": "Host Companion session is missing or expired."})
            return False
        return True

    def _read_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": "Request body is too large."})
            return None
        if length == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "Request body must be valid JSON."})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "Request body must be a JSON object."})
            return None
        return data

    def do_OPTIONS(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._guard():
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", self._origin())
        self.send_header("Access-Control-Allow-Methods", ALLOWED_METHODS)
        self.send_header("Access-Control-Allow-Headers", ALLOWED_REQUEST_HEADERS)
        if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Vary", "Origin")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = urlsplit(self.path).path
        if path == "/api/v1/bootstrap":
            self._send_json(200, {"ok": True, "token": self.server.controller.token, "version": COMPANION_VERSION})
            return
        if path == "/api/v1/host/status":
            if not self._authorized():
                return
            self._send_json(200, self.server.controller.status())
            return
        self._send_json(404, {"ok": False, "error": "Unknown Host Companion endpoint."})

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        if not self._authorized():
            return
        payload = self._read_json()
        if payload is None:
            return
        path = urlsplit(self.path).path
        if path == "/api/v1/origins":
            origins = payload.get("origins")
            try:
                updated = self.server.controller.add_origins(origins)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            except RuntimeError as exc:
                self._send_json(409, {"ok": False, "error": str(exc)})
                return
            self._send_json(200, {"ok": True, "origins": updated})
            return
        if path == "/api/v1/host/start":
            status, result = self.server.controller.start()
            self._send_json(status, result)
            return
        if path == "/api/v1/host/stop":
            status, result = self.server.controller.stop()
            self._send_json(status, result)
            return
        self._send_json(404, {"ok": False, "error": "Unknown Host Companion endpoint."})


def default_state_dir() -> Path:
    explicit = os.environ.get("NEXUS_WEB_COMPANION_STATE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "NEXUS LAB" / "web-host-companion"
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "nexus-lab" / "web-host-companion"


def validate_project_root(root: Path) -> None:
    """Validate the source tree or the marker shipped in a standalone kit."""
    root = root.expanduser().resolve()
    if is_packaged_runtime():
        marker = root / "server" / ".runtime-root"
        if not marker.is_file():
            raise ValueError(f"Packaged NEXUS LAB runtime marker is missing: {marker}")
        return
    if not (root / "scripts" / "nexus_host_service.py").is_file():
        raise ValueError("Project root does not contain scripts/nexus_host_service.py.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--host", default="127.0.0.1", help="Loopback only; default 127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--tls-certfile", default="", help="TLS server certificate for the browser-facing loopback API.")
    parser.add_argument("--tls-keyfile", default="", help="TLS private key for the browser-facing loopback API.")
    parser.add_argument("--allowed-origin", action="append", required=True,
                        help="Exact NEXUS website origin. Repeat for each trusted origin; no wildcards.")
    parser.add_argument("--state-dir", default=str(default_state_dir()))
    args = parser.parse_args(argv)
    try:
        if args.host != "127.0.0.1":
            raise ValueError("This Web client is configured for 127.0.0.1; Host Companion must bind to that exact loopback address.")
        if args.port != 8790:
            raise ValueError("This Web client is configured for port 8790; use the default Host Companion port.")
        if bool(args.tls_certfile) != bool(args.tls_keyfile):
            raise ValueError("Both --tls-certfile and --tls-keyfile are required together.")
        origins = {normalize_origin(value) for value in args.allowed_origin}
        root = Path(args.project_root).expanduser().resolve()
        validate_project_root(root)
        controller = CompanionController(root, origins, Path(args.state_dir).expanduser().resolve())
        server = CompanionServer((args.host, args.port), controller)
        if args.tls_certfile:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(args.tls_certfile, args.tls_keyfile)
            server.socket = context.wrap_socket(server.socket, server_side=True)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    print("NEXUS LAB Host Companion is ready.", flush=True)
    scheme = "https" if args.tls_certfile else "http"
    print(f"Loopback API: {scheme}://{args.host}:{args.port}", flush=True)
    print("Allowed website origins:", flush=True)
    for origin in sorted(origins):
        print(f"  - {origin}", flush=True)
    print("This companion does not expose its control API to other computers.", flush=True)

    stopping = threading.Event()

    def request_shutdown(_signum: int, _frame: Any) -> None:
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, request_shutdown)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        controller.shutdown()
        print("NEXUS LAB Host Companion stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
