#!/usr/bin/env python3
"""NEXUS LAB Host: a small desktop UI for starting a LAN room without a terminal."""
from __future__ import annotations

import json
import os
import queue
import socket
import ipaddress
import subprocess
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from nexus_web_host_companion import normalize_origin
from nexus_lan_tls import TLSMaterial, ensure_tls_material
from nexus_host_process import application_root, component_command, is_packaged_runtime

COMPANION_BASE = "https://127.0.0.1:8790"
DEFAULT_WEBSITE_URL = "https://127.0.0.1:8443/index.html"
WEB_EXPORT_PORT = 8443
CERT_BOOTSTRAP_PORT = 8000
WEB_SERVER_HEALTH_PATH = "/__nexus_health"
LAN_IPV4_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)


def normalize_website_url(value: str) -> tuple[str, str]:
    """Return a safe page URL and its exact origin for the companion allowlist."""
    raw = value.strip()
    if not raw:
        raise ValueError("Enter the NEXUS LAB website address.")
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Website address must start with http:// or https:// and include a hostname.")
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Website address cannot contain credentials or a fragment.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Website address contains an invalid port.") from exc
    origin = normalize_origin(f"{parsed.scheme.lower()}://{parsed.netloc}")
    page_url = urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path or "/", parsed.query, ""))
    return page_url, origin


def _is_lan_ipv4_address(value: str) -> str | None:
    """Return a usable RFC1918 address; reject reserved ranges like 0.0.0.0/8."""
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return None
    if not any(address in network for network in LAN_IPV4_NETWORKS):
        return None
    if address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast:
        return None
    return str(address)


def discover_lan_ipv4_addresses() -> list[str]:
    """Discover active interface IPv4 addresses, preferring physical LAN links.

    Routing a UDP socket to a documentation-only address is unreliable on hosts
    with VPN policy routing: it can select an address from a tunnel or even a
    reserved 0.0.0.0/8 mapping. Prefer the actual interface inventory from `ip`
    on Linux, and retain a conservative socket fallback on other platforms.
    """
    candidates: list[tuple[int, int, str]] = []
    rows: list[dict[str, Any]] = []

    try:
        completed = subprocess.run(
            ["ip", "-j", "-4", "addr", "show", "up", "scope", "global"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if completed.returncode == 0:
            parsed = json.loads(completed.stdout or "[]")
            if isinstance(parsed, list):
                rows = [item for item in parsed if isinstance(item, dict)]
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, TypeError):
        rows = []

    virtual_prefixes = (
        "docker", "virbr", "veth", "br-", "podman", "cni", "flannel",
        "kube", "vmnet", "vboxnet",
    )
    physical_prefixes = ("en", "eth", "wl", "wlan", "bond", "team")
    tunnel_prefixes = ("tun", "tap", "wg", "tailscale", "zt")

    for order, interface in enumerate(rows):
        name = str(interface.get("ifname", "")).lower()
        if not name or name == "lo" or name.startswith(virtual_prefixes):
            continue
        if name.startswith(physical_prefixes):
            priority = 0
        elif name.startswith(tunnel_prefixes):
            priority = 2
        else:
            priority = 1
        addr_info = interface.get("addr_info", [])
        if not isinstance(addr_info, list):
            continue
        for entry in addr_info:
            if not isinstance(entry, dict) or entry.get("family") != "inet":
                continue
            address = _is_lan_ipv4_address(str(entry.get("local", "")))
            if address:
                candidates.append((priority, order, address))

    # Fall back to hostname resolution on platforms without the Linux `ip` tool.
    # It is deliberately secondary and still passes the strict RFC1918 filter.
    if not candidates:
        try:
            for order, item in enumerate(
                socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
            ):
                address = _is_lan_ipv4_address(str(item[4][0]))
                if address:
                    candidates.append((3, order, address))
        except OSError:
            pass

    result: list[str] = []
    for _priority, _order, address in sorted(candidates):
        if address not in result:
            result.append(address)
    return result


def is_github_pages_url(page_url: str) -> bool:
    """Return True for an HTTPS GitHub Pages website URL."""
    parsed = urlsplit(page_url)
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and port in {None, 443}
        and (host == "github.io" or host.endswith(".github.io"))
    )


def website_server_port(page_url: str) -> int | None:
    """Return the managed HTTPS Web-export port for a host-local URL."""
    parsed = urlsplit(page_url)
    if parsed.scheme.lower() != "https":
        return None
    try:
        port = parsed.port or 443
    except ValueError:
        return None
    if port != WEB_EXPORT_PORT or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host in discover_lan_ipv4_addresses():
        return port
    return None


def website_origins(page_url: str) -> list[str]:
    """Build the exact origin allowlist for loopback and LAN access to this export."""
    _page, primary_origin = normalize_website_url(page_url)
    origins = {primary_origin}
    port = website_server_port(page_url)
    parsed = urlsplit(page_url)
    if port is not None:
        for address in discover_lan_ipv4_addresses():
            origins.add(normalize_origin(f"{parsed.scheme.lower()}://{address}:{port}"))
        # A LAN-configured website should still support the host's loopback test URL.
        origins.add(normalize_origin(f"{parsed.scheme.lower()}://127.0.0.1:{port}"))
    return sorted(origins)


def lan_website_urls(page_url: str) -> list[str]:
    """Return browser entry URLs for other devices on this host's private LAN."""
    if website_server_port(page_url) is None:
        return []
    parsed = urlsplit(page_url)
    port = parsed.port or WEB_EXPORT_PORT
    urls = []
    for address in discover_lan_ipv4_addresses():
        authority = f"{address}:{port}"
        urls.append(urlunsplit((parsed.scheme.lower(), authority, parsed.path or "/", parsed.query, "")))
    return urls


def app_paths() -> dict[str, Path]:
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        roaming_app_data = os.environ.get("APPDATA")
        base_root = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        config_root = Path(roaming_app_data) if roaming_app_data else Path.home() / "AppData" / "Roaming"
        base = base_root / "NEXUS LAB" / "Host App"
        config = config_root / "NEXUS LAB" / "Host App"
    else:
        data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
        config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        base = data_home / "nexus-lab" / "host-app"
        config = config_home / "nexus-lab" / "host-app"
        state_home = state_home / "nexus-lab" / "host-app"
        return {"data": base, "config": config, "state": state_home}
    return {"data": base, "config": config, "state": base / "state"}


def load_config() -> dict[str, str]:
    package_defaults = application_root(__file__) / "host-defaults.json"
    try:
        defaults = json.loads(package_defaults.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        defaults = {}
    default_url = str(defaults.get("website_url") or os.environ.get("NEXUS_WEBSITE_URL") or DEFAULT_WEBSITE_URL) if isinstance(defaults, dict) else DEFAULT_WEBSITE_URL
    path = app_paths()["config"] / "settings.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    value = str(payload.get("website_url", default_url)) if isinstance(payload, dict) else default_url
    if value.rstrip("/") in {
        "http://127.0.0.1:8000/index.html", "http://localhost:8000/index.html",
        "http://127.0.0.1:8000/", "http://localhost:8000/",
    }:
        value = DEFAULT_WEBSITE_URL
    try:
        page_url, _ = normalize_website_url(value)
    except ValueError:
        page_url = DEFAULT_WEBSITE_URL
    return {"website_url": page_url}


def save_config(website_url: str) -> None:
    path = app_paths()["config"] / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"website_url": website_url}, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _json_request(
    method: str,
    url: str,
    *,
    origin: str,
    token: str = "",
    payload: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Origin": origin, "Accept": "application/json", "User-Agent": "NEXUS LAB Host/1.0"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    context = None
    ca_file = os.environ.get("NEXUS_TLS_CAFILE", "").strip()
    if url.startswith("https://") and ca_file and Path(ca_file).is_file():
        context = ssl.create_default_context(cafile=ca_file)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            raw = response.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        raw = exc.read(65536)
        try:
            message = json.loads(raw.decode("utf-8"))
        except Exception:
            message = {"error": raw.decode("utf-8", errors="replace")[:500]}
        detail = message.get("error") or message.get("detail") or f"HTTP {exc.code}"
        raise RuntimeError(str(detail)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Could not contact {url}: {exc}") from exc
    if not raw:
        return {}
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("NEXUS returned an invalid JSON response.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("NEXUS returned an unexpected response.")
    return result


class HostController:
    """Starts the loopback companion and its existing LAN supervisor."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.paths = app_paths()
        self.process: subprocess.Popen[str] | None = None
        self.log_stream = None
        self.web_process: subprocess.Popen[str] | None = None
        self.web_log_stream = None
        self.owns_web_server = False
        self.web_server_url = ""
        self.lan_web_urls: list[str] = []
        self.lan_certificate_setup_urls: list[str] = []
        self.tls_material: TLSMaterial | None = None
        self.owns_companion = False
        self.origin = ""
        self.website_url = ""
        self.companion_token = ""
        self.host_state: dict[str, Any] = {}
        self.started_host_in_attempt = False
        self.cancel = threading.Event()
        self._lock = threading.RLock()

    def _runtime_env(self) -> dict[str, str]:
        env = os.environ.copy()
        data = self.paths["data"]
        state = self.paths["state"]
        config = data / "config"
        for path in (data, state, config):
            path.mkdir(parents=True, exist_ok=True)
        env.update({
            "NEXUS_DATA_DIR": str(data / "server-data"),
            "NEXUS_CONFIG_DIR": str(config),
            "NEXUS_WEB_COMPANION_STATE_DIR": str(state / "companion"),
            "PYTHONUNBUFFERED": "1",
        })
        if is_packaged_runtime():
            runtime = self.project_root / "runtime" / "engine"
            runtime_exe = runtime / "nexus-host-runtime" / ("nexus-host-runtime.exe" if os.name == "nt" else "nexus-host-runtime")
            env.update({
                "NEXUS_INSTALL_DIR": str(self.project_root),
                "NEXUS_RUNTIME_DIR": str(runtime),
                "NEXUS_RUNTIME_EXECUTABLE": str(runtime_exe),
                "NEXUS_PACKAGED_RUNTIME": "1",
            })
        if self.tls_material:
            env.update({
                "NEXUS_TLS_CERTFILE": str(self.tls_material.server_certificate),
                "NEXUS_TLS_KEYFILE": str(self.tls_material.server_private_key),
                "NEXUS_TLS_CAFILE": str(self.tls_material.ca_certificate),
            })
        return env

    def _ensure_tls_material(self, emit, *, refresh: bool = False) -> TLSMaterial:
        if self.tls_material is not None and not refresh:
            return self.tls_material
        cert_dir = self.paths["config"] / "tls"
        self.tls_material = ensure_tls_material(cert_dir, discover_lan_ipv4_addresses())
        ca_file = str(self.tls_material.ca_certificate)
        os.environ["NEXUS_TLS_CERTFILE"] = str(self.tls_material.server_certificate)
        os.environ["NEXUS_TLS_KEYFILE"] = str(self.tls_material.server_private_key)
        os.environ["NEXUS_TLS_CAFILE"] = ca_file
        emit("Private LAN TLS certificate ready. CA SHA-256: " + self.tls_material.fingerprint_sha256)
        return self.tls_material

    def certificate_setup_url(self, *, local: bool = True) -> str:
        host = "127.0.0.1" if local else (discover_lan_ipv4_addresses() or ["127.0.0.1"])[0]
        return f"http://{host}:{CERT_BOOTSTRAP_PORT}/"

    def _validate_bundle(self) -> None:
        if is_packaged_runtime():
            required = (
                self.project_root / "runtime" / "gui" / "nexus-host-app" / ("nexus-host-app.exe" if os.name == "nt" else "nexus-host-app"),
                self.project_root / "runtime" / "engine" / "nexus-host-runtime" / ("nexus-host-runtime.exe" if os.name == "nt" else "nexus-host-runtime"),
                self.project_root / "godot" / "assets" / "branding" / "NEXUS-LAB-app-icon-concept.png",
                self.project_root / "server" / ".runtime-root",
            )
        else:
            required = (
                self.project_root / "scripts" / "nexus_web_host_companion.py",
                self.project_root / "scripts" / "nexus_host_process.py",
                self.project_root / "scripts" / "nexus_lan_tls.py",
                self.project_root / "scripts" / "serve_godot_web.py",
                self.project_root / "scripts" / "nexus_host_service.py",
                self.project_root / "server" / "nexus_lab" / "api.py",
                self.project_root / "server" / "requirements.lock",
            )
        missing = [str(path) for path in required if not path.is_file()]
        if missing:
            raise RuntimeError(
                "This Host App package is incomplete. Missing: " + ", ".join(missing)
                + ". Rebuild the Host Kit from a complete NEXUS LAB checkout."
            )

    @staticmethod
    def _web_server_health(port: int, ca_file: str = "") -> bool:
        url = f"https://127.0.0.1:{port}{WEB_SERVER_HEALTH_PATH}"
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        context = ssl.create_default_context(cafile=ca_file) if ca_file else None
        try:
            with urllib.request.urlopen(request, timeout=1.0, context=context) as response:
                if response.status != 200 or response.headers.get("X-NEXUS-LAB-Web-Server") != "1":
                    return False
                payload = json.loads(response.read(4096).decode("utf-8"))
                return (
                    isinstance(payload, dict)
                    and payload.get("ok") is True
                    and payload.get("service") == "nexus-lab-web-export"
                    and payload.get("port") == port
                    and payload.get("bind_host") in {"0.0.0.0", "::"}
                    and payload.get("tls") is True
                )
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError, ssl.SSLError):
            return False

    @staticmethod
    def _bootstrap_server_health(port: int, ca_fingerprint: str = "") -> bool:
        url = f"http://127.0.0.1:{port}/__nexus_bootstrap_health"
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=1.0) as response:
                payload = json.loads(response.read(4096).decode("utf-8"))
                return (
                    response.status == 200
                    and isinstance(payload, dict)
                    and payload.get("service") == "nexus-lab-certificate-bootstrap"
                    and payload.get("bind_host") in {"0.0.0.0", "::"}
                    and (not ca_fingerprint or payload.get("ca_fingerprint") == ca_fingerprint)
                )
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False

    def _ensure_web_server(self, page_url: str, emit) -> None:
        port = website_server_port(page_url)
        self.lan_web_urls = lan_website_urls(page_url)
        self.lan_certificate_setup_urls = [f"http://{address}:{CERT_BOOTSTRAP_PORT}/" for address in discover_lan_ipv4_addresses()]
        if port is None:
            raise RuntimeError(
                "Secure LAN hosting requires the bundled local Web export on the managed HTTPS port. "
                "External website hosting is not supported by this Host App configuration."
            )
        script = self.project_root / "scripts" / "serve_godot_web.py"
        export_dir = self.project_root / "build" / "web"
        if not is_packaged_runtime() and not script.is_file():
            raise RuntimeError(f"NEXUS LAB Web server helper is missing: {script}")
        if not export_dir.is_dir() or not (export_dir / "index.html").is_file():
            raise RuntimeError(
                f"The Godot Web export is missing at {export_dir}. Open Godot 4.7.2 and export the existing Web preset first."
            )
        if not list(export_dir.glob("*.wasm")) or not list(export_dir.glob("*.pck")):
            raise RuntimeError(
                f"The Web export at {export_dir} is incomplete. Re-export the Web preset so both .wasm and .pck files exist."
            )
        tls = self.tls_material or self._ensure_tls_material(emit)
        if self._web_server_health(port, str(tls.ca_certificate)) and self._bootstrap_server_health(CERT_BOOTSTRAP_PORT, tls.fingerprint_sha256):
            self.web_server_url = page_url
            self.owns_web_server = False
            emit(f"Using the already-running NEXUS LAB Web export server on port {port}.")
            return

        self.paths["state"].mkdir(parents=True, exist_ok=True)
        try:
            self.paths["state"].chmod(0o700)
        except OSError:
            pass
        log_path = self.paths["state"] / "web-server.log"
        self.web_log_stream = log_path.open("a", encoding="utf-8")
        try:
            log_path.chmod(0o600)
        except OSError:
            pass
        command = component_command("web-server", script, [
            "--directory", str(export_dir),
            "--host", "0.0.0.0",
            "--port", str(port),
            "--tls-certfile", str(tls.server_certificate),
            "--tls-keyfile", str(tls.server_private_key),
            "--bootstrap-host", "0.0.0.0",
            "--bootstrap-port", str(CERT_BOOTSTRAP_PORT),
            "--ca-file", str(tls.ca_certificate),
            "--ca-fingerprint", tls.fingerprint_sha256,
            "--no-browser",
        ])
        try:
            self.web_process = subprocess.Popen(
                command,
                cwd=str(self.project_root),
                env=self._runtime_env(),
                stdin=subprocess.DEVNULL,
                stdout=self.web_log_stream,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=(os.name == "posix"),
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
            )
        except OSError as exc:
            self.web_log_stream.close()
            self.web_log_stream = None
            raise RuntimeError(f"Could not start the NEXUS LAB Web export server: {exc}") from exc

        self.owns_web_server = True
        emit("Starting the NEXUS LAB game website for this computer and the local network…")
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not self.cancel.is_set():
                if self.web_process.poll() is not None:
                    code = self.web_process.returncode
                    raise RuntimeError(
                        f"The NEXUS LAB Web server exited during startup (code {code}). "
                        f"Port {port} (HTTPS game) or {CERT_BOOTSTRAP_PORT} (certificate setup) may already be in use. "
                        "Stop any old Host App, Host Companion or manually running preview and retry."
                    )
                tls = self.tls_material or self._ensure_tls_material(emit)
                if self._web_server_health(port, str(tls.ca_certificate)) and self._bootstrap_server_health(CERT_BOOTSTRAP_PORT, tls.fingerprint_sha256):
                    self.web_server_url = page_url
                    if self.lan_web_urls:
                        emit("Secure game website ready. LAN address: " + " | ".join(self.lan_web_urls))
                    else:
                        emit("Secure game website ready on this computer. No private LAN IPv4 address was detected.")
                    if self.lan_certificate_setup_urls:
                        emit("One-time certificate setup for guests: " + " | ".join(self.lan_certificate_setup_urls))
                    emit("CA SHA-256 fingerprint: " + tls.fingerprint_sha256)
                    return
                time.sleep(0.25)
            if self.cancel.is_set():
                raise RuntimeError("Hosting was cancelled while the game website was starting.")
            raise RuntimeError(
                f"The NEXUS LAB Web server did not become ready on port {port}. "
                f"Check {log_path} for details."
            )
        except Exception:
            self._stop_web_server()
            raise

    def _ensure_certificate_bootstrap_server(self, emit) -> None:
        """Serve only the public CA setup page when GitHub Pages serves the game."""
        tls = self.tls_material or self._ensure_tls_material(emit)
        addresses = discover_lan_ipv4_addresses()
        self.lan_web_urls = []
        self.lan_certificate_setup_urls = [
            f"http://{address}:{CERT_BOOTSTRAP_PORT}/" for address in addresses
        ]
        if not addresses:
            raise RuntimeError("No private LAN IPv4 address was detected. Connect this computer to the office/home network and retry.")

        if self._bootstrap_server_health(CERT_BOOTSTRAP_PORT, tls.fingerprint_sha256):
            self.owns_web_server = False
            emit("Using the already-running NEXUS LAB certificate setup service with the current CA fingerprint.")
            return

        script = self.project_root / "scripts" / "serve_godot_web.py"
        if not is_packaged_runtime() and not script.is_file():
            raise RuntimeError(f"NEXUS LAB certificate setup helper is missing: {script}")
        self.paths["state"].mkdir(parents=True, exist_ok=True)
        try:
            self.paths["state"].chmod(0o700)
        except OSError:
            pass
        log_path = self.paths["state"] / "certificate-bootstrap.log"
        self.web_log_stream = log_path.open("a", encoding="utf-8")
        try:
            log_path.chmod(0o600)
        except OSError:
            pass
        command = component_command("web-server", script, [
            "--bootstrap-only",
            "--bootstrap-host", "0.0.0.0",
            "--bootstrap-port", str(CERT_BOOTSTRAP_PORT),
            "--ca-file", str(tls.ca_certificate),
            "--ca-fingerprint", tls.fingerprint_sha256,
        ])
        try:
            self.web_process = subprocess.Popen(
                command,
                cwd=str(self.project_root),
                env=self._runtime_env(),
                stdin=subprocess.DEVNULL,
                stdout=self.web_log_stream,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=(os.name == "posix"),
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
            )
        except OSError as exc:
            self.web_log_stream.close()
            self.web_log_stream = None
            raise RuntimeError(f"Could not start the NEXUS LAB certificate setup service: {exc}") from exc

        self.owns_web_server = True
        emit("Starting the LAN certificate setup page. The game itself will be delivered by GitHub Pages.")
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not self.cancel.is_set():
            if self.web_process.poll() is not None:
                raise RuntimeError(
                    f"The certificate setup service exited during startup (code {self.web_process.returncode}). "
                    f"Port {CERT_BOOTSTRAP_PORT} may already be in use. Check {log_path}."
                )
            if self._bootstrap_server_health(CERT_BOOTSTRAP_PORT, tls.fingerprint_sha256):
                emit("Certificate setup page ready: " + " | ".join(self.lan_certificate_setup_urls))
                emit("CA SHA-256 fingerprint: " + tls.fingerprint_sha256)
                return
            time.sleep(0.25)
        if self.cancel.is_set():
            raise RuntimeError("Hosting was cancelled while certificate setup was starting.")
        raise RuntimeError(f"The certificate setup page did not become ready on port {CERT_BOOTSTRAP_PORT}. Check {log_path}.")

    def _stop_web_server(self) -> None:
        process = self.web_process
        self.web_process = None
        if self.owns_web_server and process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            except OSError:
                pass
        self.owns_web_server = False
        if self.web_log_stream:
            try:
                self.web_log_stream.close()
            except OSError:
                pass
            self.web_log_stream = None
        self.web_server_url = ""
        self.lan_web_urls = []
        self.lan_certificate_setup_urls = []

    def _bootstrap_existing(self, origin: str) -> dict[str, Any] | None:
        try:
            return _json_request("GET", COMPANION_BASE + "/api/v1/bootstrap", origin=origin, timeout=1.5)
        except RuntimeError as exc:
            message = str(exc)
            if "403" in message or "not allowed" in message.lower():
                raise RuntimeError(
                    "A Host Companion is already running but does not trust this website address. "
                    "Stop the old companion, then start NEXUS LAB Host again."
                ) from exc
            # A previous release used plain HTTP on the same loopback port. A
            # TLS request to that listener fails before an HTTP response exists;
            # detect the occupied port and explain the upgrade step clearly.
            try:
                with socket.create_connection(("127.0.0.1", 8790), timeout=0.35):
                    raise RuntimeError(
                        "An older HTTP-only NEXUS LAB Host Companion is still using port 8790. "
                        "Close the previous Host App completely, then start this updated version again."
                    ) from exc
            except OSError:
                pass
            return None

    def _ensure_companion(self, origin: str, emit, *, allowed_origins: list[str] | None = None) -> None:
        trusted_origins = sorted(set(allowed_origins or [origin]) | {origin})
        existing = self._bootstrap_existing(origin)
        if existing and existing.get("token"):
            self.companion_token = str(existing["token"])
            self.owns_companion = False
            try:
                update = _json_request(
                    "POST", COMPANION_BASE + "/api/v1/origins",
                    origin=origin, token=self.companion_token,
                    payload={"origins": trusted_origins}, timeout=5,
                )
            except RuntimeError as exc:
                raise RuntimeError(
                    "An older NEXUS LAB Host Companion is already running and cannot add the LAN website address. "
                    "Stop hosting and close the old Host App/Companion, then start this updated Host App. Details: " + str(exc)
                ) from exc
            if update.get("ok") is not True:
                raise RuntimeError(str(update.get("error") or "The Host Companion could not update its trusted LAN website origins."))
            emit("Connected to the existing NEXUS LAB Host Companion and updated its exact website allowlist.")
            return

        self._validate_bundle()
        companion = self.project_root / "scripts" / "nexus_web_host_companion.py"
        # A first launch has no XDG state directory yet. Prepare the writable
        # per-user runtime directories before opening the Host App log file.
        runtime_env = self._runtime_env()
        self.paths["state"].mkdir(parents=True, exist_ok=True)
        try:
            self.paths["state"].chmod(0o700)
        except OSError:
            pass
        log_path = self.paths["state"] / "host-app.log"
        self.log_stream = log_path.open("a", encoding="utf-8")
        try:
            log_path.chmod(0o600)
        except OSError:
            pass
        companion_arguments = [
            "--project-root", str(self.project_root),
            "--state-dir", str(self.paths["state"] / "companion"),
            "--tls-certfile", str(self.tls_material.server_certificate),
            "--tls-keyfile", str(self.tls_material.server_private_key),
            *[value for origin_value in trusted_origins for value in ("--allowed-origin", origin_value)],
        ]
        command = component_command("host-companion", companion, companion_arguments)
        try:
            self.process = subprocess.Popen(
                command,
                cwd=str(self.project_root),
                env=runtime_env,
                stdin=subprocess.DEVNULL,
                stdout=self.log_stream,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=(os.name == "posix"),
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
            )
        except OSError as exc:
            if self.log_stream:
                self.log_stream.close()
                self.log_stream = None
            raise RuntimeError(f"Could not start the NEXUS LAB Host Companion: {exc}") from exc
        self.owns_companion = True
        emit("Starting the local Host Companion…")
        deadline = time.monotonic() + 20.0
        last_error = "The Host Companion did not respond yet."
        while time.monotonic() < deadline and not self.cancel.is_set():
            if self.process.poll() is not None:
                raise RuntimeError(f"Host Companion exited during startup (code {self.process.returncode}). Check its log.")
            try:
                data = _json_request("GET", COMPANION_BASE + "/api/v1/bootstrap", origin=origin, timeout=1.5)
                token = str(data.get("token", ""))
                if token:
                    self.companion_token = token
                    return
            except RuntimeError as exc:
                last_error = str(exc)
            time.sleep(0.35)
        if self.cancel.is_set():
            raise RuntimeError("Hosting was cancelled.")
        raise RuntimeError(last_error)

    def start_hosting(self, website_url: str, emit) -> dict[str, Any]:
        page_url, origin = normalize_website_url(website_url)
        self.website_url = page_url
        self.origin = origin
        self.cancel.clear()
        self._validate_bundle()
        local_web_export = website_server_port(page_url) is not None
        if not local_web_export and not is_github_pages_url(page_url):
            raise RuntimeError(
                "External game hosting currently supports HTTPS GitHub Pages URLs (*.github.io). "
                "Use https://<owner>.github.io/<site>/, or select the bundled local Web export."
            )
        if not local_web_export and urlsplit(page_url).scheme.lower() != "https":
            raise RuntimeError("An externally hosted game website must use HTTPS.")
        self._ensure_tls_material(emit, refresh=True)
        if local_web_export:
            self._ensure_web_server(page_url, emit)
        else:
            self._ensure_certificate_bootstrap_server(emit)
        if self.cancel.is_set():
            raise RuntimeError("Hosting was cancelled.")
        self._ensure_companion(origin, emit, allowed_origins=website_origins(page_url))
        status = _json_request(
            "GET", COMPANION_BASE + "/api/v1/host/status",
            origin=origin, token=self.companion_token,
        )
        state = str(status.get("status", ""))
        if state not in {"ready", "starting", "stopping"}:
            result = _json_request(
                "POST", COMPANION_BASE + "/api/v1/host/start",
                origin=origin, token=self.companion_token, payload={},
            )
            emit(str(result.get("message", "Starting the NEXUS LAB LAN workspace…")))

        deadline = time.monotonic() + 20 * 60
        while time.monotonic() < deadline and not self.cancel.is_set():
            status = _json_request(
                "GET", COMPANION_BASE + "/api/v1/host/status",
                origin=origin, token=self.companion_token, timeout=5.0,
            )
            state = str(status.get("status", ""))
            message = str(status.get("message") or state or "Starting NEXUS LAB…")
            emit(message)
            if state == "ready":
                connect_url = str(status.get("connect_url", "")).rstrip("/")
                workspace_id = str(status.get("workspace_id", "main"))
                admin_token = str(status.get("admin_token", ""))
                if not connect_url or not workspace_id or len(admin_token) < 32:
                    raise RuntimeError("Host is marked ready but its connection details are incomplete.")
                self.host_state = {
                    "connect_url": connect_url,
                    "workspace_id": workspace_id,
                    "admin_token": admin_token,
                }
                return status
            if state == "error":
                raise RuntimeError(str(status.get("error") or message))
            if state == "stopped":
                raise RuntimeError(str(status.get("error") or "The NEXUS LAB host stopped before becoming ready."))
            time.sleep(1.0)
        if self.cancel.is_set():
            raise RuntimeError("Hosting was cancelled.")
        raise RuntimeError("NEXUS LAB did not become ready within 20 minutes. Check the Host App log.")

    def create_guest_invite(self, display_name: str, target: str = "lan") -> str:
        name = display_name.strip()
        if not name or len(name) > 80:
            raise ValueError("Guest name must contain 1–80 characters.")
        if not self.host_state:
            raise RuntimeError("Start hosting before creating a guest invitation.")
        if target not in {"lan", "local"}:
            raise ValueError("Invitation target must be 'lan' or 'local'.")
        base = str(self.host_state["connect_url"]) if target == "lan" else "https://127.0.0.1:8787"
        admin = str(self.host_state["admin_token"])
        workspace = str(self.host_state["workspace_id"])
        created = _json_request(
            "POST", base + "/api/users", origin=self.origin, token=admin,
            payload={"display_name": name, "role": "worker"}, timeout=15,
        )
        user_id = str(created.get("id", ""))
        guest_token = str(created.get("token", ""))
        if not user_id or len(guest_token) < 24:
            raise RuntimeError("NEXUS did not return a valid guest account. No invitation was created.")
        try:
            _json_request(
                "POST", base + f"/api/workspaces/{workspace}/members",
                origin=self.origin, token=admin, payload={"user_id": user_id}, timeout=15,
            )
        except Exception as exc:
            raise RuntimeError(
                "The guest account was created, but workspace membership failed. "
                "Do not share an invitation yet; retry with a new guest name. Details: " + str(exc)
            ) from exc
        return f"NEXUS1|{base}|{workspace}|{guest_token}"

    def cleanup_failed_start(self) -> None:
        """Release only services started by this failed attempt; never stop an older room."""
        self.cancel.set()
        if self.started_host_in_attempt and self.companion_token and self.origin:
            try:
                _json_request(
                    "POST", COMPANION_BASE + "/api/v1/host/stop",
                    origin=self.origin, token=self.companion_token, payload={}, timeout=10,
                )
            except RuntimeError:
                pass
        if self.owns_companion and self.process is not None and self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
            except OSError:
                pass
        self.process = None if self.owns_companion else self.process
        if self.owns_companion and self.log_stream:
            try:
                self.log_stream.close()
            except OSError:
                pass
            self.log_stream = None
        self.owns_companion = False
        self._stop_web_server()
        self.host_state.clear()
        self.companion_token = ""
        self.started_host_in_attempt = False

    def stop_hosting(self, emit=None) -> None:
        self.cancel.set()
        if self.companion_token and self.origin:
            try:
                _json_request(
                    "POST", COMPANION_BASE + "/api/v1/host/stop",
                    origin=self.origin, token=self.companion_token, payload={}, timeout=10,
                )
            except RuntimeError:
                pass
        if self.owns_companion and self.process is not None and self.process.poll() is None:
            try:
                self.process.terminate()
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
            except OSError:
                pass
        if self.log_stream:
            try:
                self.log_stream.close()
            except OSError:
                pass
            self.log_stream = None
        if self.owns_companion:
            self.process = None
        self.owns_companion = False
        self._stop_web_server()
        self.host_state.clear()
        self.companion_token = ""
        self.started_host_in_attempt = False


class HostApp:
    """Polished NEXUS LAB local host dashboard; guests join through the LAN URL."""

    BG = "#071421"
    PANEL = "#10243A"
    PANEL_ALT = "#132B43"
    LINE = "#25445F"
    TEXT = "#EAF4FB"
    MUTED = "#9AB0C3"
    CYAN = "#42C7E8"
    BLUE = "#287BC4"
    GREEN = "#52D69A"
    AMBER = "#F4C36A"
    RED = "#F07B86"

    def __init__(self, root, controller: HostController) -> None:
        import tkinter as tk

        self.tk = tk
        self.root = root
        self.controller = controller
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.busy = False
        self.ready = False
        self.logo_image = None
        self._guest_urls: list[str] = []
        self._setup_urls: list[str] = []
        self._fingerprint = ""
        self.service_cards: list[Any] = []
        self._service_columns = 0
        self._service_mode = "offline"
        self._badge_base_color = self.MUTED
        self._motion_phase = False
        self._animation_after_id = None
        self.content_canvas = None
        self.scroll_content = None

        self.root.title("NEXUS LAB · Local Host Server")
        # Keep Start/Stop in a fixed footer; only the information panels scroll.
        self.root.geometry("1020x760")
        self.root.minsize(720, 520)
        self.root.configure(bg=self.BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._load_branding()
        self._build_dashboard()
        self.root.after(150, self._drain_events)
        self.root.after(650, self._animate_dashboard)

    def _load_branding(self) -> None:
        try:
            icon_path = self.controller.project_root / "godot" / "assets" / "branding" / "NEXUS-LAB-app-icon-concept.png"
            if icon_path.is_file():
                self.logo_image = self.tk.PhotoImage(file=str(icon_path)).subsample(16, 16)
                self.root.iconphoto(True, self.logo_image)
        except Exception:
            self.logo_image = None

    def _label(self, parent, text: str, *, size: int = 10, color: str | None = None,
               weight: str = "normal", wrap: int = 0, bg: str | None = None, **kwargs):
        return self.tk.Label(
            parent, text=text, bg=bg or self.PANEL, fg=color or self.TEXT,
            font=("Segoe UI", size, weight), wraplength=wrap,
            justify="left", anchor="w", **kwargs,
        )

    def _card(self, parent, *, padding: int = 18, bg: str | None = None):
        frame = self.tk.Frame(parent, bg=bg or self.PANEL, highlightthickness=1,
                              highlightbackground=self.LINE, bd=0)
        frame.pack_propagate(True)
        inner = self.tk.Frame(frame, bg=bg or self.PANEL)
        inner.pack(fill="both", expand=True, padx=padding, pady=padding)
        return frame, inner

    def _button(self, parent, text: str, command, *, primary: bool = False,
                color: str | None = None, width: int = 0, state: str = "normal"):
        fill = color or (self.BLUE if primary else self.PANEL_ALT)
        active = self.CYAN if primary else self.LINE
        button = self.tk.Button(
            parent, text=text, command=command, state=state,
            bg=fill, fg="#FFFFFF" if primary else self.TEXT,
            activebackground=active, activeforeground="#FFFFFF",
            disabledforeground="#647A8E", relief="flat", bd=0,
            highlightthickness=0, padx=16, pady=10,
            font=("Segoe UI", 10, "bold"), cursor="hand2", width=width,
        )
        return button

    def _section_title(self, parent, title: str, detail: str = "") -> None:
        self._label(parent, title, size=13, weight="bold").pack(anchor="w")
        if detail:
            self._label(parent, detail, size=9, color=self.MUTED, wrap=900).pack(anchor="w", pady=(4, 0))

    def _build_dashboard(self) -> None:
        tk = self.tk
        outer = tk.Frame(self.root, bg=self.BG)
        outer.pack(fill="both", expand=True, padx=18, pady=12)

        # Brand / identity header remains visible while the dashboard body scrolls.
        header = tk.Frame(outer, bg=self.BG)
        header.pack(fill="x", pady=(0, 10))
        if self.logo_image is not None:
            tk.Label(header, image=self.logo_image, bg=self.BG, bd=0).pack(side="left", padx=(0, 14))
        brand = tk.Frame(header, bg=self.BG)
        brand.pack(side="left", fill="y", expand=True)
        self._label(brand, "NEXUS LAB", size=24, color=self.TEXT, weight="bold", bg=self.BG).pack(anchor="w")
        self._label(brand, "LOCAL HOST SERVER  /  PRIVATE NETWORK OPERATIONS", size=9,
                    color=self.CYAN, weight="bold", bg=self.BG).pack(anchor="w", pady=(2, 4))
        self._label(brand, "Run the room locally. Guests open the game website, then join using this host's LAN IP.",
                    size=9, color=self.MUTED, bg=self.BG, wrap=600).pack(anchor="w")
        status_box = tk.Frame(header, bg=self.PANEL_ALT, highlightthickness=1, highlightbackground=self.LINE)
        status_box.pack(side="right", anchor="n", padx=(10, 0), pady=6)
        self.status_badge_var = tk.StringVar(value="○  OFFLINE")
        self.status_badge = tk.Label(status_box, textvariable=self.status_badge_var,
                                     bg=self.PANEL_ALT, fg=self.MUTED,
                                     font=("Segoe UI", 9, "bold"), padx=13, pady=9)
        self.status_badge.pack()

        separator = tk.Frame(outer, bg=self.LINE, height=1)
        separator.pack(fill="x", pady=(0, 9))

        # Only the information area scrolls. Hosting controls stay pinned at the
        # bottom of the window, including on short laptop displays.
        scroll_shell = tk.Frame(outer, bg=self.BG)
        scroll_shell.pack(fill="both", expand=True)
        self.content_canvas = tk.Canvas(scroll_shell, bg=self.BG, highlightthickness=0, bd=0)
        scrollbar = tk.Scrollbar(scroll_shell, orient="vertical", command=self.content_canvas.yview,
                                 bg=self.PANEL, troughcolor=self.BG, activebackground=self.CYAN)
        self.content_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.content_canvas.pack(side="left", fill="both", expand=True)
        self.scroll_content = tk.Frame(self.content_canvas, bg=self.BG)
        self._scroll_window_id = self.content_canvas.create_window(
            (0, 0), window=self.scroll_content, anchor="nw"
        )
        self.scroll_content.bind(
            "<Configure>",
            lambda _event: self.content_canvas.configure(scrollregion=self.content_canvas.bbox("all")),
        )
        self.content_canvas.bind(
            "<Configure>",
            lambda event: self.content_canvas.itemconfigure(self._scroll_window_id, width=event.width),
        )
        self.root.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self.root.bind_all("<Button-4>", self._on_mousewheel_linux, add="+")
        self.root.bind_all("<Button-5>", self._on_mousewheel_linux, add="+")
        self.root.bind("<Configure>", self._on_dashboard_resize, add="+")
        body = self.scroll_content

        # Service overview reflows from three columns to two or one as the window narrows.
        service_row = tk.Frame(body, bg=self.BG)
        service_row.pack(fill="x", pady=(0, 10))
        self.service_vars: dict[str, Any] = {}
        self.service_labels: dict[str, Any] = {}
        self.service_cards.clear()
        self._service_columns = 0
        services = [
            ("web", "GAME WEBSITE", "GitHub Pages or local HTTPS export"),
            ("room", "ROOM COORDINATOR", "Room API + WebSockets · TCP 8787"),
            ("companion", "HOST COMPANION", "Local control only · 127.0.0.1:8790"),
        ]
        self.service_row = service_row
        for key, title, detail in services:
            card = tk.Frame(service_row, bg=self.PANEL, highlightthickness=1, highlightbackground=self.LINE)
            self.service_cards.append(card)
            card.grid_propagate(True)
            card_body = tk.Frame(card, bg=self.PANEL)
            card_body.pack(fill="both", expand=True, padx=13, pady=10)
            self._label(card_body, title, size=9, color=self.CYAN, weight="bold").pack(anchor="w")
            var = tk.StringVar(value="○  OFFLINE")
            label = tk.Label(card_body, textvariable=var, bg=self.PANEL, fg=self.MUTED,
                             font=("Segoe UI", 10, "bold"))
            label.pack(anchor="w", pady=(6, 3))
            self._label(card_body, detail, size=8, color=self.MUTED).pack(anchor="w")
            self.service_vars[key] = var
            self.service_labels[key] = label
        self.service_row.bind("<Configure>", self._layout_service_cards, add="+")

        # Main connection panel.
        connection_card, connection = self._card(body, padding=16)
        connection_card.pack(fill="x", pady=(0, 10))
        self._section_title(connection, "GUEST CONNECTION", "Every player opens the configured game website. First-time devices must trust this host's CA certificate, then enter the host LAN IP in the game.")

        self._label(connection, "GAME WEBSITE URL · OPEN THIS ON EVERY PLAYER DEVICE", size=8,
                    color=self.CYAN, weight="bold").pack(anchor="w", pady=(12, 5))
        guest_row = tk.Frame(connection, bg=self.PANEL)
        guest_row.pack(fill="x")
        self.guest_url_var = tk.StringVar(value="Start hosting to discover your secure LAN address.")
        guest_entry = tk.Entry(guest_row, textvariable=self.guest_url_var, state="readonly",
                               readonlybackground="#0A1A2B", fg=self.TEXT, insertbackground=self.TEXT,
                               relief="flat", bd=0, font=("Consolas", 9), highlightthickness=1,
                               highlightbackground=self.LINE, highlightcolor=self.CYAN)
        guest_entry.pack(side="left", fill="x", expand=True, ipady=8)
        self.copy_guest_button = self._button(guest_row, "COPY URL", self._copy_guest_url, state="disabled")
        self.copy_guest_button.pack(side="left", padx=(8, 0))
        self.guest_alternates_var = tk.StringVar(value="")
        self.guest_alternates_label = self._label(connection, "", size=8, color=self.MUTED, wrap=900)
        self.guest_alternates_label.pack(anchor="w", pady=(4, 0))

        self._label(connection, "ONE-TIME CERTIFICATE SETUP · NEW DEVICES ONLY", size=8,
                    color=self.CYAN, weight="bold").pack(anchor="w", pady=(11, 5))
        setup_row = tk.Frame(connection, bg=self.PANEL)
        setup_row.pack(fill="x")
        self.setup_url_var = tk.StringVar(value="The certificate setup address appears when hosting starts.")
        tk.Entry(setup_row, textvariable=self.setup_url_var, state="readonly",
                 readonlybackground="#0A1A2B", fg=self.TEXT, relief="flat", bd=0,
                 font=("Consolas", 9), highlightthickness=1,
                 highlightbackground=self.LINE, highlightcolor=self.CYAN).pack(
                     side="left", fill="x", expand=True, ipady=7)
        self.copy_setup_button = self._button(setup_row, "COPY SETUP URL", self._copy_setup_url, state="disabled")
        self.copy_setup_button.pack(side="left", padx=(8, 0))

        fingerprint_row = tk.Frame(connection, bg=self.PANEL)
        fingerprint_row.pack(fill="x", pady=(7, 0))
        self.fingerprint_var = tk.StringVar(value="SHA-256 CA fingerprint will appear after startup.")
        tk.Entry(fingerprint_row, textvariable=self.fingerprint_var, state="readonly",
                 readonlybackground="#0A1A2B", fg=self.TEXT, relief="flat", bd=0,
                 font=("Consolas", 8), highlightthickness=1,
                 highlightbackground=self.LINE, highlightcolor=self.CYAN).pack(
                     side="left", fill="x", expand=True, ipady=7)
        self.copy_fingerprint_button = self._button(fingerprint_row, "COPY FINGERPRINT", self._copy_fingerprint, state="disabled")
        self.copy_fingerprint_button.pack(side="left", padx=(8, 0))

        instructions_card, instructions = self._card(body, padding=13, bg=self.PANEL_ALT)
        instructions_card.pack(fill="x", pady=(0, 10))
        self._label(instructions, "FIRST-TIME DEVICE TRUST", size=9, color=self.CYAN, weight="bold", bg=self.PANEL_ALT).pack(anchor="w")
        trust_text = (
            "1  Open the certificate setup URL on each device and compare its SHA-256 fingerprint with this dashboard.\n"
            "2  Download and install the public NEXUS LAB CA certificate as a trusted root. In Firefox, also import it under "
            "Settings → Privacy & Security → Certificates → View Certificates → Authorities, then restart Firefox.\n"
            "3  Open the Game Website URL. For GitHub Pages, enter this host's private LAN IP in the game's Join screen; for a locally served game URL, the host is detected automatically. Allow the browser's local-network permission if prompted."
        )
        self.trust_label = self._label(instructions, trust_text, size=9, color=self.TEXT,
                                       wrap=920, bg=self.PANEL_ALT)
        self.trust_label.pack(anchor="w", pady=(6, 0))

        # Host endpoint configuration is retained from the previous Host App.
        settings_card, settings = self._card(body, padding=12)
        settings_card.pack(fill="x", pady=(0, 10))
        self._label(settings, "GAME WEBSITE · GITHUB PAGES OR LOCAL EXPORT", size=9, color=self.CYAN, weight="bold").pack(anchor="w")
        config = load_config()
        self.website_var = tk.StringVar(value=config["website_url"])
        website_row = tk.Frame(settings, bg=self.PANEL)
        website_row.pack(fill="x", pady=(7, 0))
        tk.Entry(website_row, textvariable=self.website_var, bg="#0A1A2B", fg=self.TEXT,
                 insertbackground=self.TEXT, relief="flat", bd=0, font=("Consolas", 9),
                 highlightthickness=1, highlightbackground=self.LINE, highlightcolor=self.CYAN).pack(
                     side="left", fill="x", expand=True, ipady=7)
        self.open_game_button = self._button(website_row, "OPEN GAME WEBSITE", self._open_website, state="disabled")
        self.open_game_button.pack(side="left", padx=(8, 0))
        self.open_setup_button = self._button(website_row, "OPEN SETUP", self._open_certificate_setup, state="disabled")
        self.open_setup_button.pack(side="left", padx=(6, 0))

        # Sticky host controls / status footer. This area never scrolls away.
        footer = tk.Frame(outer, bg=self.BG, highlightthickness=0)
        footer.pack(fill="x", pady=(8, 0))
        action_row = tk.Frame(footer, bg=self.BG)
        action_row.pack(fill="x", pady=(0, 5))
        self.start_button = self._button(action_row, "▶  START HOSTING", self._start, primary=True)
        self.start_button.pack(side="left", fill="x", expand=True)
        self.stop_button = self._button(action_row, "■  STOP HOSTING", self._stop, color="#7A3445", state="disabled")
        self.stop_button.pack(side="left", fill="x", expand=True, padx=(8, 0))

        self.status_var = tk.StringVar(value="Offline · Start Hosting to bring the local room online.")
        self.status_text = tk.Label(footer, textvariable=self.status_var, bg=self.BG, fg=self.MUTED,
                                    font=("Segoe UI", 9), justify="left", anchor="w", wraplength=940)
        self.status_text.pack(fill="x", pady=(2, 4))
        security = (
            "PRIVATE LAN ONLY  ·  Anyone who can reach this host on the trusted local network can join without an invitation code. "
            "Allow inbound TCP 8000 (certificate setup) and TCP 8787 (room API/WebSockets) in the host firewall; local website mode also uses TCP 8443. "
            "Do not use on public or untrusted Wi-Fi. No router port forwarding is required."
        )
        self.security_label = self._label(footer, security, size=8, color=self.AMBER, bg=self.BG, wrap=940)
        self.security_label.pack(anchor="w")
        self._set_service_state(False)
        self._layout_service_cards()
        self._on_dashboard_resize()

    def _on_mousewheel(self, event):
        if self.content_canvas is None:
            return
        delta = int(getattr(event, "delta", 0) or 0)
        if delta:
            units = -1 if delta > 0 else 1
            self.content_canvas.yview_scroll(units, "units")
        return "break"

    def _on_mousewheel_linux(self, event):
        if self.content_canvas is None:
            return
        number = int(getattr(event, "num", 0) or 0)
        if number == 4:
            self.content_canvas.yview_scroll(-1, "units")
        elif number == 5:
            self.content_canvas.yview_scroll(1, "units")
        return "break"

    def _layout_service_cards(self, _event=None) -> None:
        if not self.service_cards:
            return
        width = self.service_row.winfo_width() if hasattr(self, "service_row") else 0
        if width <= 1:
            width = self.content_canvas.winfo_width() if self.content_canvas is not None else 1020
        columns = 3 if width >= 1120 else (2 if width >= 760 else 1)
        if columns == self._service_columns:
            return
        self._service_columns = columns
        for column in range(3):
            self.service_row.grid_columnconfigure(column, weight=1 if column < columns else 0, uniform="service")
        for index, card in enumerate(self.service_cards):
            card.grid_forget()
            row, column = divmod(index, columns)
            padx = (0, 7) if column < columns - 1 else (0, 0)
            card.grid(row=row, column=column, sticky="nsew", padx=padx,
                      pady=(0, 5) if columns == 1 else (0, 0))

    def _on_dashboard_resize(self, event=None) -> None:
        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        try:
            width = max(420, self.root.winfo_width() - 100)
            if hasattr(self, "trust_label"):
                self.trust_label.configure(wraplength=width)
            if hasattr(self, "guest_alternates_label"):
                self.guest_alternates_label.configure(wraplength=width)
            if hasattr(self, "status_text"):
                self.status_text.configure(wraplength=width)
            if hasattr(self, "security_label"):
                self.security_label.configure(wraplength=width)
            self._layout_service_cards()
        except Exception:
            # Ignore geometry callbacks while Tk is creating or destroying widgets.
            pass

    @staticmethod
    def _blend_hex(first: str, second: str, amount: float) -> str:
        amount = max(0.0, min(1.0, amount))
        values_a = tuple(int(first[index:index + 2], 16) for index in (1, 3, 5))
        values_b = tuple(int(second[index:index + 2], 16) for index in (1, 3, 5))
        values = tuple(round(a + (b - a) * amount) for a, b in zip(values_a, values_b))
        return "#%02X%02X%02X" % values

    def _animate_dashboard(self) -> None:
        try:
            if not self.root.winfo_exists():
                return
            self._motion_phase = not self._motion_phase
            if self._service_mode in ("online", "starting"):
                mix = 0.18 if self._motion_phase else 0.42
                color = self._blend_hex(self._badge_base_color, self.BG, mix)
                self.status_badge.configure(fg=color)
                for label in self.service_labels.values():
                    label.configure(fg=color)
                if self._service_mode == "starting":
                    self.status_badge_var.set("◌  STARTING" if self._motion_phase else "◍  STARTING")
            else:
                self.status_badge.configure(fg=self._badge_base_color)
            self._animation_after_id = self.root.after(720, self._animate_dashboard)
        except Exception:
            self._animation_after_id = None

    @staticmethod
    def _lan_website_hint(page_url: str) -> str:
        urls = lan_website_urls(page_url)
        if urls:
            return "Secure HTTPS website address for guests on this Wi-Fi: " + "  |  ".join(urls)
        if website_server_port(page_url) is not None:
            return "LAN website address will appear when the host starts."
        return "Using an externally hosted website; the Host App will not start a local game web server."

    def _set_status(self, message: str, tone: str = "normal") -> None:
        self.status_var.set(message)
        colors = {"normal": self.MUTED, "good": self.GREEN, "warn": self.AMBER, "error": self.RED}
        self.status_text.configure(fg=colors.get(tone, self.MUTED))

    def _set_badge(self, text: str, color: str) -> None:
        self.status_badge_var.set(text)
        self._badge_base_color = color
        self.status_badge.configure(fg=color)

    def _set_service_state(self, online: bool, starting: bool = False) -> None:
        if online:
            text, color = "●  ONLINE", self.GREEN
            self._service_mode = "online"
        elif starting:
            text, color = "◌  STARTING", self.AMBER
            self._service_mode = "starting"
        else:
            text, color = "○  OFFLINE", self.MUTED
            self._service_mode = "offline"
        for key in self.service_vars:
            self.service_vars[key].set(text)
            self.service_labels[key].configure(fg=color)

    def _copy_text(self, value: str, label: str) -> None:
        if not value:
            self._set_status(f"{label} is not available yet. Start hosting first.", "warn")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            self.root.update_idletasks()
        except Exception as exc:
            self._set_status(f"Could not copy {label.lower()}: {exc}", "error")
            return
        self._set_status(f"{label} copied to the clipboard.", "good")

    def _copy_guest_url(self) -> None:
        self._copy_text(self._guest_urls[0] if self._guest_urls else "", "Guest URL")

    def _copy_setup_url(self) -> None:
        self._copy_text(self._setup_urls[0] if self._setup_urls else "", "Certificate setup URL")

    def _copy_fingerprint(self) -> None:
        self._copy_text(self._fingerprint, "CA fingerprint")

    def _apply_host_addresses(self) -> None:
        self._guest_urls = list(self.controller.lan_web_urls)
        external_pages = is_github_pages_url(self.controller.website_url)
        if external_pages and not self._guest_urls:
            self._guest_urls = [self.controller.website_url]
        self._setup_urls = list(self.controller.lan_certificate_setup_urls)
        self._fingerprint = self.controller.tls_material.fingerprint_sha256 if self.controller.tls_material else ""
        self.guest_url_var.set(self._guest_urls[0] if self._guest_urls else "No private LAN IPv4 address detected.")
        self.setup_url_var.set(self._setup_urls[0] if self._setup_urls else "No certificate setup address detected.")
        self.fingerprint_var.set(self._fingerprint or "Fingerprint unavailable.")
        if len(self.controller.lan_web_urls) > 1:
            extra = "Additional local game URLs: " + "   ·   ".join(self.controller.lan_web_urls[1:])
        elif external_pages:
            connect_url = str(self.controller.host_state.get("connect_url", ""))
            host_ip = urlsplit(connect_url).hostname or "the host's LAN IP"
            extra = f"All players open this GitHub Pages link, install the CA once, then enter {host_ip} in the game's Join screen."
        elif self._guest_urls:
            extra = "Share this secure LAN game URL with guests on the same trusted network; it joins the host automatically."
        else:
            extra = "Check that this computer has an active private LAN connection."
        self.guest_alternates_var.set(extra)
        self.guest_alternates_label.configure(text=extra)
        for button in (self.copy_guest_button, self.copy_setup_button, self.copy_fingerprint_button,
                       self.open_game_button, self.open_setup_button):
            button.configure(state="normal" if self.ready else "disabled")

    def _start(self) -> None:
        if self.busy or self.ready:
            return
        try:
            page_url, _ = normalize_website_url(self.website_var.get())
            save_config(page_url)
        except ValueError as exc:
            self._set_status(str(exc), "error")
            return
        self.busy = True
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self._set_badge("◌  STARTING", self.AMBER)
        self._set_service_state(False, starting=True)
        self._set_status("Starting the room coordinator, secure LAN certificate service and Host Companion…", "warn")
        threading.Thread(target=self._start_worker, args=(page_url,), daemon=True).start()

    def _start_worker(self, page_url: str) -> None:
        try:
            state = self.controller.start_hosting(page_url, lambda message: self.events.put(("status", message)))
            self.events.put(("ready", state))
        except Exception as exc:
            self.controller.cleanup_failed_start()
            self.events.put(("error", str(exc)))

    def _stop(self) -> None:
        if self.busy and not self.ready:
            self.controller.cancel.set()
        self.busy = True
        self.stop_button.configure(state="disabled")
        self._set_badge("◌  STOPPING", self.AMBER)
        self._set_status("Stopping NEXUS LAB room services and closing the hosted room…", "warn")
        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self) -> None:
        self.controller.stop_hosting(lambda message: self.events.put(("status", message)))
        self.events.put(("stopped", None))

    def _open_website(self) -> None:
        if not self.ready:
            self._set_status("Start hosting before opening the configured game website.", "warn")
            return
        try:
            page_url, _ = normalize_website_url(self.website_var.get())
            webbrowser.open(page_url)
        except ValueError as exc:
            self._set_status(str(exc), "error")

    def _open_certificate_setup(self) -> None:
        if not self.ready:
            self._set_status("Start hosting before opening certificate setup.", "warn")
            return
        webbrowser.open(self.controller.certificate_setup_url(local=True))

    def _drain_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "status":
                    self._set_status(str(payload), "warn" if not self.ready else "good")
                elif event == "ready":
                    self.busy = False
                    self.ready = True
                    self.start_button.configure(state="disabled")
                    self.stop_button.configure(state="normal")
                    self._set_badge("●  HOST ONLINE", self.GREEN)
                    self._set_service_state(True)
                    self._apply_host_addresses()
                    if not self._guest_urls:
                        self._set_status("Host services are online, but no private LAN address was detected. Check the active network interface.", "warn")
                    elif is_github_pages_url(self.controller.website_url):
                        self._set_status("NEXUS LAB is online. Players can open the GitHub Pages game link and join using this host's LAN IP.", "good")
                    else:
                        self._set_status("NEXUS LAB is online. Guests can open the secure LAN game URL; no invitation code is needed.", "good")
                    # Preserve the established first-run CA bootstrap workflow.
                    self._open_certificate_setup()
                elif event == "error":
                    self.busy = False
                    self.ready = False
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    self._set_badge("●  ATTENTION", self.RED)
                    self._set_service_state(False)
                    self._apply_host_addresses()
                    self._set_status("NEXUS LAB could not start: " + str(payload), "error")
                elif event == "stopped":
                    self.busy = False
                    self.ready = False
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    self._set_badge("○  OFFLINE", self.MUTED)
                    self._set_service_state(False)
                    for button in (self.copy_guest_button, self.copy_setup_button, self.copy_fingerprint_button,
                                   self.open_game_button, self.open_setup_button):
                        button.configure(state="disabled")
                    self._set_status("NEXUS LAB is offline. The managed host services have been stopped.")
        except queue.Empty:
            pass
        self.root.after(150, self._drain_events)

    def _on_close(self) -> None:
        from tkinter import messagebox
        if self.ready or self.busy:
            if not messagebox.askyesno("Stop NEXUS LAB Host?", "Close the Host App and stop the local hosted room?"):
                return
            self._stop()
            self.root.after(250, self._wait_close)
            return
        self.root.destroy()

    def _wait_close(self) -> None:
        if self.busy:
            self.root.after(200, self._wait_close)
        else:
            self.root.destroy()


def main() -> int:
    try:
        import tkinter as tk
        from tkinter import messagebox
    except Exception as exc:
        print(
            "NEXUS LAB Host could not load its desktop GUI components. "
            "For a source run, install Python 3 with Tk support; for a packaged run, rebuild the Host App. " + str(exc),
            file=sys.stderr,
        )
        return 2

    root = application_root(__file__)
    if getattr(sys, "frozen", False):
        runtime = root / "runtime" / "engine"
        executable = runtime / "nexus-host-runtime" / ("nexus-host-runtime.exe" if os.name == "nt" else "nexus-host-runtime")
        os.environ.update({
            "NEXUS_INSTALL_DIR": str(root),
            "NEXUS_RUNTIME_DIR": str(runtime),
            "NEXUS_RUNTIME_EXECUTABLE": str(executable),
            "NEXUS_PACKAGED_RUNTIME": "1",
        })
    try:
        controller = HostController(root)
        app_root = tk.Tk()
        HostApp(app_root, controller)
        app_root.mainloop()
        return 0
    except Exception as exc:
        messagebox.showerror("NEXUS LAB Host", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
