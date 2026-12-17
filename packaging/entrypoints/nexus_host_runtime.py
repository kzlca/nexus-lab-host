"""Console runtime dispatcher for all NEXUS LAB Host child services.

A single PyInstaller onedir runtime carries the service interpreter and the
backend dependencies. Child processes invoke this executable with an explicit
component name; no system Python or pip installation is needed on the host.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
SERVER = ROOT / "server"
for candidate in (str(SCRIPTS), str(SERVER)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

# Keep these imports static: PyInstaller must discover every component and its
# transitive dependencies from this one runtime binary.
import nexus_host_service  # noqa: E402,F401
import nexus_web_host_companion  # noqa: E402
import serve_godot_web  # noqa: E402
import uvicorn  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if len(values) < 2 or values[0] != "--nexus-component":
        print(
            "This executable is an internal NEXUS LAB Host service runtime. "
            "Launch NEXUS LAB Host from its application shortcut.",
            file=sys.stderr,
        )
        return 2
    component, *arguments = values[1:]
    if component not in {"host-companion", "web-server", "host-service", "coordinator", "worker"}:
        print(f"Unknown NEXUS LAB runtime component: {component}", file=sys.stderr)
        return 2

    # Legacy service entrypoints parse sys.argv directly. Strip our dispatcher
    # selector before handing control to them.
    sys.argv = [sys.argv[0], *arguments]
    if component == "host-companion":
        return int(nexus_web_host_companion.main(arguments))
    if component == "web-server":
        return int(serve_godot_web.main(arguments))
    if component == "host-service":
        return int(nexus_host_service.main())
    if component == "coordinator":
        from nexus_lab.api import app as coordinator_app
        host = os.environ.get("NEXUS_BIND_HOST", "127.0.0.1")
        port = int(os.environ.get("NEXUS_PORT", "8787"))
        tls_certfile = os.environ.get("NEXUS_TLS_CERTFILE", "").strip()
        tls_keyfile = os.environ.get("NEXUS_TLS_KEYFILE", "").strip()
        if bool(tls_certfile) != bool(tls_keyfile):
            raise RuntimeError("The packaged coordinator requires both NEXUS_TLS_CERTFILE and NEXUS_TLS_KEYFILE.")
        tls_options = (
            {"ssl_certfile": tls_certfile, "ssl_keyfile": tls_keyfile}
            if tls_certfile and tls_keyfile else {}
        )
        uvicorn.run(
            coordinator_app, host=host, port=port, workers=1, log_level="info",
            **tls_options,
        )
        return 0
    from nexus_lab.worker import main as worker_main
    worker_main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
