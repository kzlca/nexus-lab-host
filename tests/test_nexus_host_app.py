from __future__ import annotations

import json
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import nexus_host_app as host_app  # noqa: E402


class WebsiteUrlTests(unittest.TestCase):
    def test_https_pages_url_extracts_exact_origin_and_keeps_path(self):
        page, origin = host_app.normalize_website_url("https://example.github.io/nexus-lab/index.html")
        self.assertEqual(page, "https://example.github.io/nexus-lab/index.html")
        self.assertEqual(origin, "https://example.github.io")

    def test_local_preview_url_is_supported(self):
        page, origin = host_app.normalize_website_url("https://127.0.0.1:8443/index.html")
        self.assertEqual(page, "https://127.0.0.1:8443/index.html")
        self.assertEqual(origin, "https://127.0.0.1:8443")

    def test_default_path_is_added(self):
        page, origin = host_app.normalize_website_url("https://nexus.example")
        self.assertEqual(page, "https://nexus.example/")
        self.assertEqual(origin, "https://nexus.example")

    def test_lan_discovery_reads_active_interfaces_and_prefers_physical_lan(self):
        interfaces = [
            {
                "ifname": "tun0",
                "flags": ["UP", "LOWER_UP"],
                "addr_info": [{"family": "inet", "local": "10.141.92.10", "scope": "global"}],
            },
            {
                "ifname": "docker0",
                "flags": ["UP", "LOWER_UP"],
                "addr_info": [{"family": "inet", "local": "172.17.0.1", "scope": "global"}],
            },
            {
                "ifname": "virbr0",
                "flags": ["UP", "LOWER_UP"],
                "addr_info": [{"family": "inet", "local": "192.168.122.1", "scope": "global"}],
            },
            {
                "ifname": "enp7s0",
                "flags": ["UP", "LOWER_UP"],
                "addr_info": [
                    {"family": "inet", "local": "192.168.88.252", "scope": "global"},
                    {"family": "inet", "local": "0.0.3.231", "scope": "global"},
                ],
            },
        ]
        completed = SimpleNamespace(returncode=0, stdout=json.dumps(interfaces))
        with patch.object(host_app.subprocess, "run", return_value=completed):
            addresses = host_app.discover_lan_ipv4_addresses()
        self.assertEqual(addresses, ["192.168.88.252", "10.141.92.10"])

    def test_lan_discovery_falls_back_safely_when_ip_tool_is_unavailable(self):
        resolved = [
            (None, None, None, None, ("0.0.3.231", 0)),
            (None, None, None, None, ("192.168.50.8", 0)),
        ]
        with (
            patch.object(host_app.subprocess, "run", side_effect=FileNotFoundError),
            patch.object(host_app.socket, "getaddrinfo", return_value=resolved),
        ):
            self.assertEqual(host_app.discover_lan_ipv4_addresses(), ["192.168.50.8"])

    def test_configured_physical_lan_url_is_accepted_for_managed_web_export(self):
        interfaces = [{
            "ifname": "enp7s0",
            "flags": ["UP", "LOWER_UP"],
            "addr_info": [{"family": "inet", "local": "192.168.88.252", "scope": "global"}],
        }]
        completed = SimpleNamespace(returncode=0, stdout=json.dumps(interfaces))
        with patch.object(host_app.subprocess, "run", return_value=completed):
            self.assertEqual(
                host_app.website_server_port("https://192.168.88.252:8443/index.html"),
                8443,
            )

    def test_non_rfc1918_reserved_and_public_addresses_are_rejected(self):
        for value in ("0.0.3.231", "169.254.1.2", "8.8.8.8", "127.0.0.1", "224.0.0.1"):
            with self.subTest(value=value):
                self.assertIsNone(host_app._is_lan_ipv4_address(value))
        self.assertEqual(host_app._is_lan_ipv4_address("192.168.88.252"), "192.168.88.252")

    def test_local_export_allowlist_includes_exact_loopback_and_lan_origins(self):
        with patch.object(host_app, "discover_lan_ipv4_addresses", return_value=["192.168.1.25", "10.0.0.4"]):
            origins = host_app.website_origins("https://127.0.0.1:8443/index.html")
            urls = host_app.lan_website_urls("https://127.0.0.1:8443/index.html")
        self.assertEqual(origins, [
            "https://10.0.0.4:8443",
            "https://127.0.0.1:8443",
            "https://192.168.1.25:8443",
        ])
        self.assertEqual(urls, [
            "https://192.168.1.25:8443/index.html",
            "https://10.0.0.4:8443/index.html",
        ])

    def test_rejects_external_site_for_private_tls_lan_hosting(self):
        controller = host_app.HostController(ROOT)
        with self.assertRaisesRegex(RuntimeError, "bundled local Web export"):
            controller._ensure_web_server("https://example.com/nexus/", lambda _message: None)

    def test_rejects_unsafe_or_ambiguous_urls(self):
        for value in (
            "",
            "file:///tmp/index.html",
            "https://user:pass@example.com/",
            "https://example.com/#fragment",
            "https://example.com:bad/",
            "https://*/*",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                host_app.normalize_website_url(value)


class GuestInvitationTests(unittest.TestCase):
    def test_creates_member_and_returns_guest_not_admin_credential(self):
        controller = host_app.HostController(ROOT)
        controller.origin = "https://example.github.io"
        controller.host_state = {
            "connect_url": "https://192.168.1.20:8787",
            "workspace_id": "main",
            "admin_token": "A" * 48,
        }
        calls = []

        def fake_request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            if url.endswith("/api/users"):
                return {"id": "usr_guest123", "token": "G" * 48}
            if url.endswith("/api/workspaces/main/members"):
                return {"ok": True}
            raise AssertionError(url)

        with patch.object(host_app, "_json_request", side_effect=fake_request):
            invitation = controller.create_guest_invite("Guest A")

        self.assertEqual(invitation, "NEXUS1|https://192.168.1.20:8787|main|" + "G" * 48)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call[2]["token"] == "A" * 48 for call in calls))
        self.assertEqual(calls[0][2]["payload"], {"display_name": "Guest A", "role": "worker"})
        self.assertEqual(calls[1][2]["payload"], {"user_id": "usr_guest123"})
        self.assertNotIn("A" * 48, invitation)

    def test_local_test_invitation_uses_loopback_coordinator(self):
        controller = host_app.HostController(ROOT)
        controller.origin = "https://127.0.0.1:8443"
        controller.host_state = {
            "connect_url": "https://192.168.1.20:8787",
            "workspace_id": "main",
            "admin_token": "A" * 48,
        }
        calls = []

        def fake_request(method, url, **kwargs):
            calls.append(url)
            if url.endswith("/api/users"):
                return {"id": "usr_localguest", "token": "G" * 48}
            if url.endswith("/api/workspaces/main/members"):
                return {"ok": True}
            raise AssertionError(url)

        with patch.object(host_app, "_json_request", side_effect=fake_request):
            invitation = controller.create_guest_invite("Local Guest", target="local")
        self.assertEqual(invitation, "NEXUS1|https://127.0.0.1:8787|main|" + "G" * 48)
        self.assertTrue(all("127.0.0.1:8787" in url for url in calls))

    def test_rejects_empty_or_long_guest_name(self):
        controller = host_app.HostController(ROOT)
        controller.host_state = {"connect_url": "https://192.168.1.20:8787", "workspace_id": "main", "admin_token": "A" * 48}
        with self.assertRaises(ValueError):
            controller.create_guest_invite("   ")
        with self.assertRaises(ValueError):
            controller.create_guest_invite("x" * 81)

    def test_requires_host_before_creating_invite(self):
        controller = host_app.HostController(ROOT)
        with self.assertRaises(RuntimeError):
            controller.create_guest_invite("Guest")


class HostCompanionLaunchTests(unittest.TestCase):
    def test_log_file_permission_setup_does_not_block_companion_launch(self):
        with tempfile.TemporaryDirectory() as temp:
            state_dir = Path(temp) / "state"
            self.assertFalse(state_dir.exists(), "fresh-install state directory should not exist")
            controller = host_app.HostController(ROOT)
            controller.paths = {
                "data": Path(temp) / "data",
                "config": Path(temp) / "config",
                "state": state_dir,
            }
            controller._runtime_env = lambda: {}  # Keep the test isolated from user data.
            from types import SimpleNamespace
            controller.tls_material = SimpleNamespace(
                server_certificate=Path(temp) / "server.crt",
                server_private_key=Path(temp) / "server.key",
            )
            fake_process = MagicMock()
            fake_process.poll.return_value = None
            messages = []

            with (
                patch.object(controller, "_validate_bundle", return_value=None),
                patch.object(controller, "_bootstrap_existing", return_value=None),
                patch.object(host_app.subprocess, "Popen", return_value=fake_process) as spawn,
                patch.object(host_app, "_json_request", return_value={"token": "test-companion-token"}),
            ):
                controller._ensure_companion("https://127.0.0.1:8443", messages.append)

            self.assertEqual(controller.companion_token, "test-companion-token")
            self.assertTrue(state_dir.is_dir(), "Host App must create its state directory on first launch")
            self.assertTrue((state_dir / "host-app.log").is_file())
            self.assertEqual(spawn.call_count, 1)
            self.assertTrue(any("Host Companion" in message for message in messages))
            controller.log_stream.close()


    def test_existing_companion_is_updated_with_exact_lan_origins(self):
        controller = host_app.HostController(ROOT)
        controller.paths = {"data": ROOT / "build", "config": ROOT / "build", "state": ROOT / "build"}
        controller._bootstrap_existing = lambda _origin: {"token": "companion-token"}
        calls = []

        def fake_request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            return {"ok": True, "origins": kwargs["payload"]["origins"]}

        with patch.object(host_app, "_json_request", side_effect=fake_request), patch.object(
            host_app, "discover_lan_ipv4_addresses", return_value=["192.168.1.25"]
        ):
            controller._ensure_companion(
                "https://127.0.0.1:8443",
                lambda _message: None,
                allowed_origins=host_app.website_origins("https://127.0.0.1:8443"),
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[0][2]["payload"]["origins"], ["https://127.0.0.1:8443", "https://192.168.1.25:8443"])
        self.assertFalse(controller.owns_companion)


class HostVenvLocationTests(unittest.TestCase):
    def test_source_run_keeps_existing_server_venv_default(self):
        import nexus_host_service

        server_dir = Path("/opt/nexus/server")
        self.assertEqual(nexus_host_service.resolve_venv_dir(server_dir, {}), server_dir / ".venv")

    def test_host_kit_can_use_writable_per_user_venv(self):
        import nexus_host_service

        server_dir = Path("/opt/nexus/server")
        data_venv = Path.home() / ".local" / "share" / "nexus-lab" / "venv"
        resolved = nexus_host_service.resolve_venv_dir(server_dir, {"NEXUS_VENV_DIR": str(data_venv)})
        self.assertEqual(resolved, data_venv.resolve())


if __name__ == "__main__":
    unittest.main()
