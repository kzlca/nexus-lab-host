from __future__ import annotations

import importlib.util
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "nexus_web_host_companion.py"
SPEC = importlib.util.spec_from_file_location("nexus_web_host_companion", SCRIPT)
assert SPEC and SPEC.loader
companion = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(companion)


class CompanionOriginTests(unittest.TestCase):
    def test_normalizes_exact_origin_and_default_port(self) -> None:
        self.assertEqual(companion.normalize_origin("https://Example.COM/"), "https://example.com")
        self.assertEqual(companion.normalize_origin("http://127.0.0.1:80"), "http://127.0.0.1")
        self.assertEqual(companion.normalize_origin("https://127.0.0.1:8443"), "https://127.0.0.1:8443")

    def test_rejects_wildcard_null_path_and_userinfo(self) -> None:
        for origin in ("*", "null", "https://example.com/path", "https://user@example.com", "file:///tmp"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                companion.normalize_origin(origin)

    def test_only_loopback_addresses_are_accepted(self) -> None:
        self.assertTrue(companion.is_loopback_address("127.0.0.1"))
        self.assertTrue(companion.is_loopback_address("::1"))
        self.assertFalse(companion.is_loopback_address("192.168.1.12"))

    def test_coordinator_address_must_be_a_literal_private_lan_ip(self) -> None:
        self.assertTrue(companion.is_safe_lan_connect_url("https://192.168.1.12:8787"))
        self.assertTrue(companion.is_safe_lan_connect_url("https://10.1.2.3:8787"))
        for url in (
            "http://127.0.0.1:8787",
            "http://localhost:8787",
            "http://8.8.8.8:8787",
            "http://192.168.1.12:8787",
            "https://192.168.1.12:9999",
        ):
            with self.subTest(url=url):
                self.assertFalse(companion.is_safe_lan_connect_url(url))


class CompanionHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        project = base / "project"
        scripts = project / "scripts"
        scripts.mkdir(parents=True)
        # A controlled stand-in for the real host supervisor. It exercises the
        # companion process lifecycle without touching a NEXUS database or port.
        fake = scripts / "nexus_host_service.py"
        fake.write_text(
            "import argparse, json, time\n"
            "from pathlib import Path\n"
            "p=argparse.ArgumentParser(); p.add_argument('--project-root'); p.add_argument('--state-file'); p.add_argument('--mode'); a=p.parse_args()\n"
            "s=Path(a.state_file); stop=s.with_suffix(s.suffix+'.stop')\n"
            "def write(status, **extra):\n"
            " d={'status':status,'message':'fake supervisor '+status,**extra}; t=s.with_suffix(s.suffix+'.tmp'); t.write_text(json.dumps(d)); t.replace(s)\n"
            "write('ready', mode='lan', connect_url='https://192.168.1.10:8787', workspace_id='main', admin_token='A'*48, local_control_token='L'*48)\n"
            "while not stop.exists(): time.sleep(0.05)\n"
            "write('stopped', message='fake supervisor stopped')\n",
            encoding="utf-8",
        )
        self.controller = companion.CompanionController(project, {"https://127.0.0.1:8443"}, base / "state")
        self.server = companion.CompanionServer(("127.0.0.1", 0), self.controller)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.controller.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp.cleanup()

    def call(self, path: str, *, origin: str = "https://127.0.0.1:8443", token: str = "", method: str = "GET", body: bytes = b""):
        headers = {"Origin": origin}
        if token:
            headers["Authorization"] = "Bearer " + token
        if method == "POST":
            headers["Content-Type"] = "application/json"
        req = Request(self.base_url + path, data=body if method == "POST" else None, headers=headers, method=method)
        try:
            with urlopen(req, timeout=3) as response:
                return response.status, response.headers, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, exc.headers, json.loads(exc.read().decode("utf-8"))

    def test_origin_gate_and_private_network_preflight(self) -> None:
        status, _headers, payload = self.call("/api/v1/bootstrap", origin="https://evil.example")
        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])
        req = Request(
            self.base_url + "/api/v1/host/start", method="OPTIONS",
            headers={
                "Origin": "https://127.0.0.1:8443",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        with urlopen(req, timeout=3) as response:
            self.assertEqual(response.status, 204)
            self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "https://127.0.0.1:8443")
            self.assertEqual(response.headers.get("Access-Control-Allow-Private-Network"), "true")

    def test_host_start_status_and_safe_stop(self) -> None:
        status, _headers, bootstrap = self.call("/api/v1/bootstrap")
        self.assertEqual(status, 200)
        token = bootstrap["token"]
        status, _headers, started = self.call("/api/v1/host/start", token=token, method="POST", body=b"{}")
        self.assertEqual(status, 202)
        self.assertTrue(started["ok"])
        for _ in range(50):
            status, _headers, state = self.call("/api/v1/host/status", token=token)
            if state.get("status") == "ready":
                break
            time.sleep(0.05)
        self.assertEqual(state.get("status"), "ready")
        self.assertEqual(state.get("workspace_id"), "main")
        self.assertEqual(len(state.get("admin_token", "")), 48)
        status, _headers, stopped = self.call("/api/v1/host/stop", token=token, method="POST", body=b"{}")
        self.assertEqual(status, 202)
        self.assertTrue(stopped["ok"])
        for _ in range(50):
            status, _headers, state = self.call("/api/v1/host/status", token=token)
            if state.get("status") == "stopped":
                break
            time.sleep(0.05)
        self.assertEqual(state.get("status"), "stopped")


    def test_unexpected_supervisor_exit_invalidates_stale_ready_state(self) -> None:
        status, _headers, bootstrap = self.call("/api/v1/bootstrap")
        token = bootstrap["token"]
        self.call("/api/v1/host/start", token=token, method="POST", body=b"{}")
        for _ in range(50):
            state = self.controller.status()
            if state.get("status") == "ready":
                break
            time.sleep(0.05)
        self.assertEqual(state.get("status"), "ready")
        assert self.controller.process is not None
        self.controller.process.terminate()
        self.controller.process.wait(timeout=3)
        state = self.controller.status()
        self.assertEqual(state.get("status"), "error")
        self.assertNotIn("admin_token", state)

    def test_host_can_add_exact_private_lan_website_origin(self) -> None:
        status, _headers, bootstrap = self.call("/api/v1/bootstrap")
        self.assertEqual(status, 200)
        token = bootstrap["token"]
        body = json.dumps({"origins": ["https://192.168.1.10:8443"]}).encode("utf-8")
        status, _headers, payload = self.call(
            "/api/v1/origins", token=token, method="POST", body=body,
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        status, headers, payload = self.call(
            "/api/v1/bootstrap", origin="https://192.168.1.10:8443",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "https://192.168.1.10:8443")
        self.assertTrue(payload["token"])

    def test_origin_update_rejects_public_hostnames_and_wildcards(self) -> None:
        status, _headers, bootstrap = self.call("/api/v1/bootstrap")
        token = bootstrap["token"]
        for origin in ("https://evil.example", "*", "https://192.168.1.10:8790"):
            body = json.dumps({"origins": [origin]}).encode("utf-8")
            status, _headers, payload = self.call(
                "/api/v1/origins", token=token, method="POST", body=body,
            )
            self.assertEqual(status, 400)
            self.assertFalse(payload["ok"])

    def test_origin_update_is_locked_while_host_supervisor_is_running(self) -> None:
        from unittest.mock import MagicMock
        status, _headers, bootstrap = self.call("/api/v1/bootstrap")
        token = bootstrap["token"]
        active = MagicMock()
        active.poll.return_value = None
        self.controller.process = active
        body = json.dumps({"origins": ["https://192.168.1.10:8443"]}).encode("utf-8")
        status, _headers, payload = self.call(
            "/api/v1/origins", token=token, method="POST", body=body,
        )
        self.assertEqual(status, 409)
        self.assertIn("Stop the hosted room", payload["error"])
        self.controller.process = None

    def test_status_requires_companion_token(self) -> None:
        status, _headers, _payload = self.call("/api/v1/host/status")
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
