#!/usr/bin/env python3
"""NEXUS LAB in-game host supervisor. Started and controlled by the Godot client."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import queue
import re
import secrets
import shutil
import signal
import ssl
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

STOP = False
PROCESSES: list[subprocess.Popen] = []


def set_stop(*_args: object) -> None:
    global STOP
    STOP = True


class HostStopRequested(Exception):
    """Internal control-flow exception for a user-requested startup cancellation."""


class HostServiceAlreadyRunning(RuntimeError):
    """Raised when another NEXUS LAB host supervisor owns the singleton lock."""


def check_stop_requested(stop_path: Path) -> None:
    if STOP or stop_path.exists():
        raise HostStopRequested()


def write_state(path: Path, *, reset: bool = False, **values: Any) -> None:
    """Atomically update host state, optionally starting a completely new session."""
    path.parent.mkdir(parents=True, exist_ok=True)
    current: dict[str, Any] = {}
    if not reset and path.is_file():
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            current = {}
    current.update(values)
    current["updated_at"] = time.time()
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
    try:
        temp.chmod(0o600)
    except OSError:
        pass
    temp.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def run_checked(
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    state: Path,
    label: str,
    *,
    stop_path: Path | None = None,
) -> None:
    """Run a setup command without making the supervisor unresponsive to Stop."""
    write_state(state, status="starting", stage=label, message=label)
    if STOP or (stop_path and stop_path.exists()):
        raise HostStopRequested()
    process = subprocess.Popen(
        command, cwd=str(cwd), env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=(os.name == "posix"),
    )
    PROCESSES.append(process)
    deadline = time.monotonic() + 900
    output = ""
    while True:
        if STOP or (stop_path and stop_path.exists()):
            terminate_process(process)
            raise HostStopRequested()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            terminate_process(process)
            raise RuntimeError(f"{label} timed out after 900 seconds.")
        try:
            output, _ = process.communicate(timeout=min(0.5, remaining))
            break
        except subprocess.TimeoutExpired:
            continue
    if process.returncode != 0:
        tail = (output or "")[-5000:]
        raise RuntimeError(f"{label} failed (exit {process.returncode}).\n{tail}")


def _probe_error(exc: BaseException) -> str:
    """Turn common network failures into actionable, non-secret diagnostics."""
    if isinstance(exc, urllib.error.HTTPError):
        code = int(exc.code)
        try:
            body = exc.read(512).decode("utf-8", errors="replace").strip()
        except Exception:
            body = ""
        if code == 530:
            label = "Cloudflare HTTP 530: the requested tunnel hostname is not currently routable"
        elif code == 502:
            label = "HTTP 502: Cloudflare could not reach the active tunnel origin"
        else:
            label = f"HTTP {code} from the health endpoint"
        return f"{label}" + (f" ({body[:180]})" if body else "")

    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, socket.gaierror):
        return f"DNS resolution failed: {reason}"
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return f"Connection timed out: {reason}"
    if isinstance(reason, ConnectionRefusedError):
        return f"Connection refused: the local origin or tunnel endpoint is not accepting connections ({reason})"
    if isinstance(reason, OSError) and getattr(reason, "errno", None) == 111:
        return f"Connection refused: the local origin or tunnel endpoint is not accepting connections ({reason})"
    if isinstance(reason, OSError) and getattr(reason, "errno", None) in {101, 113}:
        return f"Network unreachable: {reason}"
    return f"Network probe failed ({type(reason).__name__}): {reason}"


def probe_http(
    url: str,
    *,
    timeout: float = 3.0,
    expected_service: str = "",
) -> tuple[bool, str]:
    """Probe an endpoint and optionally validate its NEXUS LAB health payload."""
    request = urllib.request.Request(url, headers={"User-Agent": "NEXUS LAB/1.0"})
    context = None
    if url.startswith("https://127.0.0.1:") or url.startswith("https://localhost:"):
        ca_file = os.environ.get("NEXUS_TLS_CAFILE", "").strip()
        if ca_file and Path(ca_file).is_file():
            context = ssl.create_default_context(cafile=ca_file)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            if response.status != 200:
                return False, f"HTTP {response.status} from the health endpoint"
            if expected_service:
                try:
                    payload = json.loads(response.read(65536).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    return False, f"Health endpoint returned invalid JSON: {exc}"
                if not isinstance(payload, dict) or payload.get("ok") is not True:
                    return False, "Health endpoint returned JSON without ok=true"
                if payload.get("service") != expected_service:
                    return False, (
                        "Health endpoint returned the wrong service: "
                        f"expected {expected_service!r}, got {payload.get('service')!r}"
                    )
            return True, ""
    except (urllib.error.HTTPError, urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        return False, _probe_error(exc)


def wait_http(
    url: str,
    timeout: float = 45.0,
    *,
    expected_service: str = "",
    stop_path: Path | None = None,
    processes: tuple[tuple[str, subprocess.Popen], ...] = (),
) -> tuple[bool, str]:
    """Wait for an endpoint while preserving the last useful failure reason."""
    deadline = time.monotonic() + timeout
    last_error = "No response received"
    observed: dict[str, int] = {}
    attempts = 0
    while time.monotonic() < deadline and not STOP and not (stop_path and stop_path.exists()):
        for label, process in processes:
            exit_code = process.poll()
            if exit_code is not None:
                return False, f"{label} process exited during health verification (exit code {exit_code})"
        attempts += 1
        ok, detail = probe_http(url, timeout=min(3.0, max(0.5, timeout)), expected_service=expected_service)
        if ok:
            return True, ""
        last_error = detail
        category = detail.split(":", 1)[0]
        observed[category] = observed.get(category, 0) + 1
        time.sleep(0.5)
    if observed:
        summary = ", ".join(f"{name} ×{count}" for name, count in sorted(observed.items()))
        return False, f"{last_error}; observed {attempts} failed probes ({summary})"
    return False, last_error


def extract_quick_tunnel_url(output_line: str) -> str:
    """Extract a Quick Tunnel address from output emitted by the current process."""
    match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", output_line, re.IGNORECASE)
    return match.group(0).lower() if match else ""


def _tee_tunnel_output(
    stream: Any,
    log_stream: Any,
    output_queue: "queue.Queue[str | None]",
) -> None:
    """Copy one cloudflared process's output to its fresh log and live reader queue."""
    try:
        for line in iter(stream.readline, ""):
            log_stream.write(line)
            log_stream.flush()
            try:
                output_queue.put_nowait(line)
            except queue.Full:
                # The main thread stops consuming after URL discovery. Keep
                # logging without allowing a long-running tunnel to grow RAM.
                pass
    finally:
        try:
            stream.close()
        except Exception:
            pass
        try:
            output_queue.put_nowait(None)
        except queue.Full:
            pass


def detect_lan_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("1.1.1.1", 80))
        return str(sock.getsockname()[0])
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        sock.close()


def cloudflared_binary(state: Path, user_data: Path) -> Path:
    explicit = (os.environ.get("NEXUS_CLOUDFLARED_BIN", "").strip() or os.environ.get("PANIVERSE_CLOUDFLARED_BIN", "").strip())
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        if candidate.is_file():
            return candidate
        raise RuntimeError(f"Configured Cloudflare Tunnel binary does not exist: {candidate}")
    runtime_value = (os.environ.get("NEXUS_RUNTIME_DIR", "").strip() or os.environ.get("PANIVERSE_RUNTIME_DIR", "").strip())
    if (os.environ.get("NEXUS_PACKAGED_RUNTIME") == "1" or os.environ.get("PANIVERSE_PACKAGED_RUNTIME") == "1"):
        if not runtime_value:
            raise RuntimeError("NEXUS_RUNTIME_DIR (or legacy PANIVERSE_RUNTIME_DIR) is missing; cannot locate the bundled Cloudflare Tunnel binary.")
        runtime = Path(runtime_value).expanduser().resolve()
        bundled_name = "cloudflared.exe" if os.name == "nt" else "cloudflared"
        bundled = runtime / bundled_name
        if bundled.is_file():
            if os.name != "nt":
                bundled.chmod(bundled.stat().st_mode | 0o100)
            return bundled
        raise RuntimeError(f"The installer is missing its bundled {bundled_name} executable.")
    found = shutil.which("cloudflared")
    if found:
        return Path(found)
    machine = platform.machine().lower()
    assets = {
        "x86_64": "cloudflared-linux-amd64",
        "amd64": "cloudflared-linux-amd64",
        "aarch64": "cloudflared-linux-arm64",
        "arm64": "cloudflared-linux-arm64",
    }
    asset_name = assets.get(machine)
    if not asset_name:
        raise RuntimeError(f"Automatic Cloudflare Tunnel download is not configured for {machine}.")

    target_dir = user_data / "bin"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "cloudflared"
    if target.is_file() and os.access(target, os.X_OK):
        return target

    api_url = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
    api_request = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": "NEXUS LAB/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    write_state(state, status="starting", stage="downloading_tunnel", message="Checking the official Cloudflare Tunnel release and checksum…")
    with urllib.request.urlopen(api_request, timeout=30) as response:
        release = json.loads(response.read().decode("utf-8"))

    asset = next((item for item in release.get("assets", []) if item.get("name") == asset_name), None)
    if not asset:
        raise RuntimeError(f"The latest official Cloudflare release does not contain {asset_name}.")
    expected = str(asset.get("digest") or "").removeprefix("sha256:").lower()
    if not expected:
        body = str(release.get("body") or "")
        escaped = re.escape(asset_name)
        patterns = (
            rf"(?im)^\s*`?{escaped}\s*:\s*([0-9a-f]{{64}})",
            rf"(?im)^\s*([0-9a-f]{{64}})\s+`?{escaped}`?\s*$",
        )
        for pattern in patterns:
            match = re.search(pattern, body)
            if match:
                expected = match.group(1).lower()
                break
    if len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
        raise RuntimeError("Cloudflare's latest release did not provide a usable SHA-256 checksum. The tunnel binary was not downloaded.")

    target_url = str(asset.get("browser_download_url") or "")
    if not target_url.startswith("https://github.com/cloudflare/cloudflared/releases/download/"):
        raise RuntimeError("Cloudflare's release asset URL was not an expected official GitHub release URL.")
    write_state(state, status="starting", stage="downloading_tunnel", message="Downloading and verifying the official Cloudflare Tunnel component…")
    temp = target.with_suffix(".download")
    hasher = hashlib.sha256()
    try:
        request = urllib.request.Request(target_url, headers={"User-Agent": "NEXUS LAB/1.0"})
        with urllib.request.urlopen(request, timeout=180) as response, temp.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                hasher.update(chunk)
        if temp.stat().st_size < 5 * 1024 * 1024:
            raise RuntimeError("The downloaded Cloudflare Tunnel binary is unexpectedly small.")
        actual = hasher.hexdigest().lower()
        if actual != expected:
            raise RuntimeError("The Cloudflare Tunnel SHA-256 checksum did not match the official release. The file was discarded.")
        temp.replace(target)
        target.chmod(0o700)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    return target


def acquire_host_lock(lock_path: Path):
    """Hold an OS-released singleton lock for the complete supervisor lifetime."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stream = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError) as exc:
        stream.close()
        raise HostServiceAlreadyRunning(
            "Another NEXUS LAB host supervisor is still active. Wait for its "
            "coordinator, worker and tunnel cleanup to finish, then try again."
        ) from exc
    return stream


def release_host_lock(stream) -> None:
    """Release the singleton lock after all child-process cleanup is complete."""
    if stream is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        stream.close()


def _posix_process_group_exists(process_group_id: int) -> bool:
    try:
        os.killpg(process_group_id, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_process(
    proc: subprocess.Popen | None,
    *,
    grace_seconds: float = 5.0,
    kill_timeout: float = 3.0,
) -> bool:
    """Stop a complete child tree/process group and verify it has disappeared.

    POSIX children are started in their own sessions, so the process-group ID
    is the Popen PID. Check the group even when its original leader has already
    exited: descendants can otherwise be left behind. Windows uses taskkill
    /T to terminate the complete process tree rather than only its root.
    """
    if proc is None:
        return True

    if os.name == "posix":
        process_group_id = proc.pid
        try:
            os.killpg(process_group_id, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            pass

        deadline = time.monotonic() + max(0.0, grace_seconds)
        while time.monotonic() < deadline and _posix_process_group_exists(process_group_id):
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.05)

        if _posix_process_group_exists(process_group_id):
            try:
                os.killpg(process_group_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                pass

        try:
            proc.wait(timeout=max(0.1, kill_timeout))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=max(0.1, kill_timeout))
            except subprocess.TimeoutExpired:
                return False

        deadline = time.monotonic() + max(0.1, kill_timeout)
        while _posix_process_group_exists(process_group_id) and time.monotonic() < deadline:
            time.sleep(0.05)
        return not _posix_process_group_exists(process_group_id)

    # On Windows, taskkill /T reaches descendants even when they were spawned
    # by a frozen executable. Keep a direct terminate/kill fallback for unusual
    # Windows installations where taskkill cannot be located or invoked.
    if proc.poll() is None:
        taskkill = shutil.which("taskkill")
        if taskkill:
            try:
                subprocess.run(
                    [taskkill, "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=max(5.0, kill_timeout),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            proc.wait(timeout=max(0.1, kill_timeout))
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=max(0.1, kill_timeout))
                except Exception:
                    return False
    return proc.poll() is not None




def packaged_runtime_dir() -> Path | None:
    """Return the release runtime directory when running from a standalone bundle."""
    if (os.environ.get("NEXUS_PACKAGED_RUNTIME") != "1" and os.environ.get("PANIVERSE_PACKAGED_RUNTIME") != "1"):
        return None
    value = (os.environ.get("NEXUS_RUNTIME_DIR", "").strip() or os.environ.get("PANIVERSE_RUNTIME_DIR", "").strip())
    if not value:
        raise RuntimeError("NEXUS_RUNTIME_DIR (or legacy PANIVERSE_RUNTIME_DIR) is missing from the standalone application environment.")
    directory = Path(value).expanduser().resolve()
    if not directory.is_dir():
        raise RuntimeError(f"Bundled NEXUS LAB runtime directory is missing: {directory}")
    return directory


def packaged_component(runtime_dir: Path, name: str) -> Path:
    """Return the shared frozen service executable for a named runtime role."""
    allowed = {"nexus-coordinator", "nexus-worker"}
    if name not in allowed:
        raise RuntimeError(f"Unknown packaged NEXUS LAB service component: {name}")
    suffix = ".exe" if os.name == "nt" else ""
    candidate = runtime_dir / "nexus-host-runtime" / ("nexus-host-runtime" + suffix)
    if not candidate.is_file():
        raise RuntimeError(f"Bundled NEXUS LAB Host runtime is missing: {candidate}")
    return candidate


def python_venv_executable(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def resolve_venv_dir(server_dir: Path, environ: dict[str, str] | None = None) -> Path:
    """Use a per-user venv for installed Host Kits, preserving the source default."""
    env = os.environ if environ is None else environ
    value = env.get("NEXUS_VENV_DIR", "").strip()
    return Path(value).expanduser().resolve() if value else server_dir / ".venv"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--mode", choices=("lan",), default="lan",
                        help="LAN-only hosting; internet tunnel hosting is not included in this release.")
    args = parser.parse_args()

    root = Path(args.project_root).expanduser().resolve()
    server = root / "server"
    packaged_runtime = packaged_runtime_dir()
    data_dir = Path((os.environ.get("NEXUS_DATA_DIR") or os.environ.get("PANIVERSE_DATA_DIR", str(server / "nexus-data")))).expanduser().resolve()
    config_dir = Path((os.environ.get("NEXUS_CONFIG_DIR") or os.environ.get("PANIVERSE_CONFIG_DIR", str(data_dir)))).expanduser().resolve()
    state_path = Path(args.state_file).expanduser().resolve()
    stop_path = state_path.with_suffix(state_path.suffix + ".stop")
    user_data = state_path.parent
    # Standalone Host Kits keep their Python environment in the user's data
    # directory so the installed application can live in a read-only location.
    # Existing source/native runs retain the historical server/.venv default.
    venv = resolve_venv_dir(server)
    venv_python = python_venv_executable(venv)
    worker_config_path = config_dir / "worker.json"
    logs_dir = user_data / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    coord_log_path = logs_dir / "coordinator.log"
    worker_log_path = logs_dir / "worker.log"
    tunnel_log_path = logs_dir / "tunnel.log"
    coord_log = worker_log = tunnel_log = None
    coord_proc = worker_proc = tunnel_proc = None
    tunnel_reader: threading.Thread | None = None
    tunnel_output: queue.Queue[str | None] = queue.Queue(maxsize=256)
    session_id = secrets.token_urlsafe(18)
    # The lock lives at the application data root, shared by every per-attempt
    # state file. This also keeps the lock location stable across app versions.
    lock_root = user_data.parent if user_data.name == "host-sessions" else user_data
    host_lock_path = lock_root / "nexus-host-service.lock"
    try:
        host_lock = acquire_host_lock(host_lock_path)
    except HostServiceAlreadyRunning as exc:
        # Each launch uses its own state file, so this diagnostic cannot
        # overwrite the active supervisor's state.
        write_state(
            state_path, reset=True, session_id=session_id,
            status="error", stage="lock", message="NEXUS LAB hosting is already stopping or running.",
            error=str(exc), connect_url="", public_url="", admin_token="",
            local_control_token="", bootstrap_secret="",
        )
        return 1

    PROCESSES.clear()
    failure_message = ""
    signal.signal(signal.SIGTERM, set_stop)
    signal.signal(signal.SIGINT, set_stop)

    try:
        write_state(
            state_path, reset=True, session_id=session_id,
            status="starting", stage="preparing", mode=args.mode,
            message="Preparing NEXUS LAB host…", error="",
            connect_url="", public_url="", admin_token="",
            local_control_token="", bootstrap_secret="",
        )
        if packaged_runtime is None and not (server / "nexus_lab" / "api.py").is_file():
            raise RuntimeError("The NEXUS LAB server source was not found in the selected project.")
        if packaged_runtime is not None and not server.is_dir():
            raise RuntimeError("The packaged NEXUS LAB server working directory is missing.")
        if packaged_runtime is None and not Path(sys.executable).is_file():
            raise RuntimeError("A Python interpreter is required for this development/source run.")

        data_dir.mkdir(parents=True, exist_ok=True)
        config_dir.mkdir(parents=True, exist_ok=True)
        try:
            data_dir.chmod(0o700)
        except OSError:
            pass

        if packaged_runtime is None:
            if not venv_python.is_file():
                run_checked(
                    [sys.executable, "-m", "venv", str(venv)], root,
                    os.environ.copy(), state_path, "Preparing private Python environment",
                    stop_path=stop_path,
                )
            check_stop_requested(stop_path)
            run_checked(
                [str(venv_python), "-m", "pip", "install", "--disable-pip-version-check", "--quiet", "--require-hashes", "--index-url", os.environ.get("NEXUS_PYPI_INDEX_URL", os.environ.get("PANIVERSE_PYPI_INDEX_URL", "https://pypi.org/simple")), "-r", str(server / "requirements.lock")],
                root, os.environ.copy(), state_path, "Installing NEXUS LAB server components",
                stop_path=stop_path,
            )
            check_stop_requested(stop_path)
        else:
            packaged_component(packaged_runtime, "nexus-coordinator")
            packaged_component(packaged_runtime, "nexus-worker")

        token_file = data_dir / "admin-token.txt"
        admin_token = token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else ""
        if len(admin_token) < 32:
            admin_token = secrets.token_urlsafe(40)
            token_file.write_text(admin_token + "\n", encoding="utf-8")
            token_file.chmod(0o600)
        bootstrap_secret = secrets.token_urlsafe(32)
        local_control_token = secrets.token_urlsafe(32)

        config: dict[str, Any] = {}
        legacy_worker_config = server / "worker.json"
        source_config = worker_config_path if worker_config_path.is_file() else legacy_worker_config
        if source_config.is_file():
            try:
                config = json.loads(source_config.read_text(encoding="utf-8"))
            except Exception:
                backup = worker_config_path.with_name("worker.json.invalid-backup")
                shutil.copy2(source_config, backup)
                config = {}
        tls_certfile = os.environ.get("NEXUS_TLS_CERTFILE", "").strip()
        tls_keyfile = os.environ.get("NEXUS_TLS_KEYFILE", "").strip()
        tls_ca_file = os.environ.get("NEXUS_TLS_CAFILE", "").strip()
        tls_enabled = bool(tls_certfile and tls_keyfile and tls_ca_file)
        if any((tls_certfile, tls_keyfile, tls_ca_file)) and not tls_enabled:
            raise RuntimeError("NEXUS LAN TLS setup is incomplete. Certificate, private key and CA file must all be configured.")
        if tls_enabled and not all(Path(value).is_file() for value in (tls_certfile, tls_keyfile, tls_ca_file)):
            raise RuntimeError("NEXUS LAN TLS certificate files are missing. Restart NEXUS LAB Host to regenerate its server certificate.")
        coordinator_local_url = "https://127.0.0.1:8787" if tls_enabled else "http://127.0.0.1:8787"
        config.update({
            "coordinator_url": coordinator_local_url,
            "access_token": admin_token,
            "enabled": True,
            "shadi_url": str(config.get("shadi_url") or "http://127.0.0.1:8765"),
            "state_file": str(config.get("state_file") or "~/.local/state/nexus-lab/shadi-workflows.json"),
            "control_host": "127.0.0.1",
            "control_port": 8788,
            "local_control_token": local_control_token,
        })
        if tls_enabled:
            config["tls_ca_file"] = tls_ca_file
        config.setdefault("poll_seconds", 3)
        config.setdefault("lease_heartbeat_seconds", 45)
        config.setdefault("local_policy", {"max_ram_mb": 4096, "max_vram_mb": 2048, "max_parallel_tasks": 1})
        worker_config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        worker_config_path.chmod(0o600)

        bind_host = "127.0.0.1" if args.mode == "internet" else "0.0.0.0"
        env = os.environ.copy()
        env.update({
            "PANIVERSE_DATA_DIR": str(data_dir),
            "NEXUS_DATA_DIR": str(data_dir),
            "PANIVERSE_CONFIG_DIR": str(config_dir),
            "NEXUS_CONFIG_DIR": str(config_dir),
            "NEXUS_ADMIN_TOKEN": admin_token,
            "NEXUS_ADMIN_NAME": "Workspace Host",
            "NEXUS_BOOTSTRAP_SECRET": bootstrap_secret,
            "NEXUS_ALLOW_LAN_GUESTS": "1" if args.mode == "lan" else "0",
            "PANIVERSE_WORKER_CONFIG": str(worker_config_path),
            "NEXUS_WORKER_CONFIG": str(worker_config_path),
            "PYTHONUNBUFFERED": "1",
        })

        check_stop_requested(stop_path)
        coordinator_exists, _ = wait_http(coordinator_local_url + "/health", timeout=1, stop_path=stop_path)
        if coordinator_exists:
            raise RuntimeError("A coordinator is already running on port 8787. Stop the existing NEXUS LAB host before starting another.")
        worker_exists, _ = wait_http("http://127.0.0.1:8788/health", timeout=1, stop_path=stop_path)
        if worker_exists:
            raise RuntimeError("A worker control service is already running on port 8788. Stop the existing worker before starting another.")
        check_stop_requested(stop_path)

        write_state(state_path, status="starting", stage="coordinator", message="Starting the local NEXUS LAB coordinator…")
        coord_log = coord_log_path.open("a", encoding="utf-8")
        coordinator_command = (
            [str(packaged_component(packaged_runtime, "nexus-coordinator")), "--nexus-component", "coordinator"]
            if packaged_runtime is not None else
            [str(venv_python), "-m", "uvicorn", "nexus_lab.api:app", "--host", bind_host, "--port", "8787", "--workers", "1"]
        )
        if tls_enabled and packaged_runtime is None:
            coordinator_command.extend(["--ssl-certfile", tls_certfile, "--ssl-keyfile", tls_keyfile])
        env["NEXUS_BIND_HOST"] = bind_host
        coord_proc = subprocess.Popen(
            coordinator_command,
            cwd=str(server), env=env, stdout=coord_log, stderr=subprocess.STDOUT,
            start_new_session=(os.name == "posix"),
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
        PROCESSES.append(coord_proc)
        coordinator_ready, coordinator_error = wait_http(
            coordinator_local_url + "/health", timeout=50,
            expected_service="nexus-lab-coordinator", stop_path=stop_path,
            processes=(("coordinator", coord_proc),),
        )
        if STOP or stop_path.exists():
            raise HostStopRequested()
        if not coordinator_ready:
            raise RuntimeError(f"NEXUS LAB coordinator health check failed: {coordinator_error}. See coordinator.log.")
        check_stop_requested(stop_path)

        write_state(state_path, status="starting", stage="local_worker", message="Starting this computer's local worker…")
        worker_log = worker_log_path.open("a", encoding="utf-8")
        worker_command = (
            [str(packaged_component(packaged_runtime, "nexus-worker")), "--nexus-component", "worker"]
            if packaged_runtime is not None else
            [str(venv_python), "-m", "nexus_lab.worker"]
        )
        worker_proc = subprocess.Popen(
            worker_command, cwd=str(server), env=env,
            stdout=worker_log, stderr=subprocess.STDOUT, start_new_session=(os.name == "posix"),
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
        PROCESSES.append(worker_proc)
        worker_ready, worker_error = wait_http(
            "http://127.0.0.1:8788/health", timeout=20,
            expected_service="nexus-local-worker", stop_path=stop_path,
            processes=(("coordinator", coord_proc), ("local worker", worker_proc)),
        )
        if STOP or stop_path.exists():
            raise HostStopRequested()
        if not worker_ready:
            raise RuntimeError(
                "The coordinator started, but the local worker health check failed: "
                f"{worker_error}. See worker.log."
            )

        check_stop_requested(stop_path)
        if args.mode == "internet":
            binary = cloudflared_binary(state_path, user_data)
            check_stop_requested(stop_path)
            write_state(state_path, status="starting", stage="tunnel", message="Opening the free secure internet connection…")
            # Never append tunnel output from earlier sessions. Read stdout from
            # this exact child process and tee it into a freshly truncated log.
            tunnel_log = tunnel_log_path.open("w", encoding="utf-8")
            tunnel_proc = subprocess.Popen(
                [str(binary), "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:8787"],
                cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, start_new_session=(os.name == "posix"),
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
            )
            PROCESSES.append(tunnel_proc)
            assert tunnel_proc.stdout is not None
            tunnel_reader = threading.Thread(
                target=_tee_tunnel_output,
                args=(tunnel_proc.stdout, tunnel_log, tunnel_output),
                name=f"nexus-cloudflared-{session_id[:8]}",
                daemon=True,
            )
            tunnel_reader.start()

            public_url = ""
            deadline = time.monotonic() + 100
            output_closed = False
            while time.monotonic() < deadline and not STOP and not stop_path.exists():
                if tunnel_proc.poll() is not None and output_closed and tunnel_output.empty():
                    break
                try:
                    line = tunnel_output.get(timeout=0.5)
                except queue.Empty:
                    if tunnel_proc.poll() is not None and not tunnel_reader.is_alive():
                        break
                    continue
                if line is None:
                    output_closed = True
                    continue
                candidate = extract_quick_tunnel_url(line)
                if candidate:
                    public_url = candidate
                    break

            if STOP or stop_path.exists():
                raise HostStopRequested()
            if not public_url:
                exit_code = tunnel_proc.poll()
                try:
                    tunnel_tail = tunnel_log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                except OSError:
                    tunnel_tail = ""
                detail = f"Cloudflare Tunnel did not return a public address within 100 seconds (exit code: {exit_code})."
                if tunnel_tail.strip():
                    detail += f"\nLast tunnel output:\n{tunnel_tail}"
                raise RuntimeError(detail)

            # A generated hostname is not proof that DNS and the edge route are
            # ready. Do not publish it to Godot until this exact URL serves the
            # coordinator's expected health payload.
            public_health_url = public_url + "/health"
            write_state(
                state_path, status="starting", stage="public_verification",
                message="Verifying the public NEXUS LAB connection…",
                candidate_url=public_url,
            )
            public_ready, public_error = wait_http(
                public_health_url, timeout=90,
                expected_service="nexus-lab-coordinator", stop_path=stop_path,
                processes=(("coordinator", coord_proc), ("local worker", worker_proc), ("Cloudflare tunnel", tunnel_proc)),
            )
            if STOP or stop_path.exists():
                raise HostStopRequested()
            if not public_ready:
                local_origin_ready, local_origin_error = probe_http(
                    coordinator_local_url + "/health",
                    timeout=3.0,
                    expected_service="nexus-lab-coordinator",
                )
                if not local_origin_ready:
                    public_error += f"; local coordinator/origin is also unhealthy: {local_origin_error}"
                elif tunnel_proc.poll() is not None:
                    public_error += (
                        f"; local coordinator is healthy, but the Cloudflare process exited "
                        f"with code {tunnel_proc.returncode}"
                    )
                else:
                    public_error += (
                        "; local coordinator is healthy on loopback, so the failure is in "
                        "public DNS, Cloudflare edge routing, or the active tunnel path"
                    )
                raise RuntimeError(
                    f"The Cloudflare address {public_health_url} did not pass public health verification: "
                    f"{public_error}. The address was not published as ready."
                )
            connect_url = public_url
        else:
            connect_scheme = "https" if tls_enabled else "http"
            connect_url = connect_scheme + "://" + detect_lan_ip() + ":8787"
            public_url = ""

        check_stop_requested(stop_path)
        # Final process checks close the gap between public verification and
        # publishing Ready. A process that died during verification is not ready.
        for label, process in (("coordinator", coord_proc), ("local worker", worker_proc), ("Cloudflare tunnel", tunnel_proc)):
            if process is not None and process.poll() is not None:
                raise RuntimeError(f"The {label} process exited before hosting could be marked ready.")

        write_state(
            state_path, status="ready", stage="ready", message="NEXUS LAB workspace is ready.",
            mode=args.mode, connect_url=connect_url, public_url=public_url,
            workspace_id="main", admin_token=admin_token,
            local_control_token=local_control_token,
            bootstrap_secret=bootstrap_secret,
            admin_name="Workspace Host", candidate_url="",
        )

        next_health_check = time.monotonic() + 15.0
        consecutive_health_failures = 0
        last_health_error = ""
        while not STOP and not stop_path.exists():
            if coord_proc.poll() is not None:
                raise RuntimeError("The NEXUS LAB coordinator stopped unexpectedly. See coordinator.log.")
            if worker_proc.poll() is not None:
                raise RuntimeError("The local NEXUS LAB worker stopped unexpectedly. See worker.log.")
            if tunnel_proc is not None and tunnel_proc.poll() is not None:
                raise RuntimeError("The internet tunnel disconnected. Reopen Host Online to reconnect.")

            now = time.monotonic()
            if now >= next_health_check:
                checks = [
                    ("coordinator", coordinator_local_url + "/health", "nexus-lab-coordinator"),
                    ("local worker", "http://127.0.0.1:8788/health", "nexus-local-worker"),
                ]
                if args.mode == "internet":
                    checks.append(("public tunnel", public_url + "/health", "nexus-lab-coordinator"))
                failures: list[str] = []
                for label, url, service_name in checks:
                    healthy, detail = probe_http(url, timeout=4.0, expected_service=service_name)
                    if not healthy:
                        failures.append(f"{label}: {detail}")
                next_health_check = now + 15.0
                if failures:
                    consecutive_health_failures += 1
                    last_health_error = "; ".join(failures)
                    write_state(
                        state_path, status="degraded", stage="health_check",
                        message="NEXUS LAB hosting is temporarily unreachable; checking the connection again…",
                        health_error=last_health_error,
                    )
                    if consecutive_health_failures >= 3:
                        raise RuntimeError(
                            "NEXUS LAB hosting failed three consecutive health checks: " + last_health_error
                        )
                elif consecutive_health_failures:
                    consecutive_health_failures = 0
                    last_health_error = ""
                    write_state(
                        state_path, status="ready", stage="ready",
                        message="NEXUS LAB workspace is ready.", health_error="",
                    )
            time.sleep(0.5)

        write_state(
            state_path, status="stopping", stage="stopping",
            message="Stopping NEXUS LAB services…", connect_url="", public_url="",
            admin_token="", local_control_token="", bootstrap_secret="",
        )
    except HostStopRequested:
        write_state(
            state_path, status="stopping", stage="stopping",
            message="Stopping NEXUS LAB services…", connect_url="", public_url="",
            candidate_url="", admin_token="", local_control_token="",
            bootstrap_secret="",
        )
    except Exception as exc:
        # Do not publish terminal status=error yet. Godot must not permit a new
        # hosting attempt until this supervisor has finished killing every child.
        failure_message = str(exc)
        write_state(
            state_path, status="stopping", stage="cleanup",
            message="Hosting failed; safely stopping its processes…",
            error=failure_message, connect_url="", public_url="", candidate_url="",
            admin_token="", local_control_token="", bootstrap_secret="",
        )
    finally:
        cleanup_failures: list[str] = []
        for proc in reversed(PROCESSES):
            try:
                if not terminate_process(proc):
                    cleanup_failures.append(f"process tree {proc.pid} did not disappear")
            except Exception as exc:
                cleanup_failures.append(f"process tree {proc.pid}: {exc}")
        PROCESSES.clear()

        if tunnel_reader is not None:
            tunnel_reader.join(timeout=5)
            if tunnel_reader.is_alive():
                cleanup_failures.append("Cloudflare tunnel output reader did not stop")

        for stream in (coord_log, worker_log, tunnel_log):
            if stream:
                try:
                    stream.close()
                except Exception as exc:
                    cleanup_failures.append(f"could not close a service log: {exc}")

        if cleanup_failures:
            cleanup_message = "Process cleanup was incomplete: " + "; ".join(cleanup_failures)
            failure_message = (failure_message + "\n" if failure_message else "") + cleanup_message

        try:
            if state_path.is_file():
                terminal_status = "error" if failure_message else "stopped"
                terminal_message = (
                    "NEXUS LAB hosting failed after process cleanup."
                    if failure_message else "NEXUS LAB host stopped; all managed process trees were cleaned up."
                )
                write_state(
                    state_path, status=terminal_status, stage=terminal_status,
                    message=terminal_message, error=failure_message,
                    connect_url="", public_url="", candidate_url="",
                    admin_token="", local_control_token="", bootstrap_secret="",
                )
        finally:
            # Keep the lock until after children are gone and the terminal state
            # has been written. The next room cannot acquire it prematurely.
            release_host_lock(host_lock)

    return 1 if failure_message else 0


if __name__ == "__main__":
    raise SystemExit(main())
