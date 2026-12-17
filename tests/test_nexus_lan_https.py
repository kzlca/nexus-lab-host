from __future__ import annotations

import os
import ssl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography import x509

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import nexus_host_app as host_app  # noqa: E402
from nexus_lan_tls import ensure_tls_material  # noqa: E402


class LanCertificateTests(unittest.TestCase):
    def test_root_ca_is_persistent_and_leaf_certificate_tracks_lan_addresses(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "tls"
            first = ensure_tls_material(directory, ["192.168.10.8"])
            ca_bytes = first.ca_certificate.read_bytes()
            ca_key_bytes = first.ca_private_key.read_bytes()
            first_leaf_bytes = first.server_certificate.read_bytes()
            if os.name == "posix":
                self.assertEqual(first.ca_private_key.stat().st_mode & 0o777, 0o600)
            elif os.name == "nt":
                # Windows chmod does not expose POSIX permission bits. The key is
                # created below the current user's private temp/AppData directory;
                # verify that its inherited DACL does not grant broad local access.
                acl = subprocess.run(
                    ["icacls", str(first.ca_private_key)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                acl_entries = acl.stdout.splitlines()[1:]
                broad_principals = ("everyone:", "authenticated users:", "builtin\\users:")
                exposed = [
                    entry for entry in acl_entries
                    if any(principal in entry.casefold() for principal in broad_principals)
                ]
                self.assertFalse(exposed, "CA private key ACL grants broad access: " + "\\n".join(exposed))
            self.assertEqual(first.fingerprint_sha256, first.fingerprint_sha256.upper())

            second = ensure_tls_material(directory, ["192.168.10.8", "10.20.30.40"])
            self.assertEqual(second.ca_certificate.read_bytes(), ca_bytes)
            self.assertEqual(second.ca_private_key.read_bytes(), ca_key_bytes)
            self.assertEqual(second.fingerprint_sha256, first.fingerprint_sha256)
            self.assertNotEqual(second.server_certificate.read_bytes(), first_leaf_bytes)

            certificate = x509.load_pem_x509_certificate(second.server_certificate.read_bytes())
            subject_alt_names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            addresses = {str(value) for value in subject_alt_names.get_values_for_type(x509.IPAddress)}
            self.assertIn("192.168.10.8", addresses)
            self.assertIn("10.20.30.40", addresses)
            self.assertIn("127.0.0.1", addresses)
            self.assertEqual(subject_alt_names.get_values_for_type(x509.DNSName), ["localhost"])

    def test_existing_ca_key_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "tls"
            material = ensure_tls_material(directory, ["192.168.1.25"])
            original_certificate = material.ca_certificate.read_bytes()
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.hazmat.primitives import serialization
            other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            material.ca_private_key.write_bytes(other_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            ))
            with self.assertRaisesRegex(RuntimeError, "do not match"):
                ensure_tls_material(directory, ["192.168.1.25"])
            self.assertEqual(material.ca_certificate.read_bytes(), original_certificate)

    def test_incomplete_ca_pair_fails_closed_without_replacing_either_file(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            cert = directory / "nexus-lab-lan-ca.crt"
            cert.write_text("existing public certificate placeholder", encoding="ascii")
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                ensure_tls_material(directory, ["192.168.1.25"])
            self.assertEqual(cert.read_text(encoding="ascii"), "existing public certificate placeholder")
            self.assertFalse((directory / "nexus-lab-lan-ca.key").exists())


class HostAppTlsConfigurationTests(unittest.TestCase):
    def test_managed_local_export_uses_https_game_port_and_lan_origins(self):
        with patch.object(host_app, "discover_lan_ipv4_addresses", return_value=["192.168.1.25"]):
            page, origin = host_app.normalize_website_url("https://127.0.0.1:8443/index.html")
            self.assertEqual(host_app.website_server_port(page), 8443)
            self.assertEqual(origin, "https://127.0.0.1:8443")
            self.assertEqual(
                host_app.website_origins(page),
                ["https://127.0.0.1:8443", "https://192.168.1.25:8443"],
            )
            self.assertEqual(host_app.lan_website_urls(page), ["https://192.168.1.25:8443/index.html"])

    def test_patch11_loopback_http_setting_migrates_to_secure_default(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "settings.json"
            config.write_text('{"website_url":"http://127.0.0.1:8000/index.html"}', encoding="utf-8")
            paths = {"config": Path(temp)}
            with patch.object(host_app, "app_paths", return_value=paths):
                value = host_app.load_config()["website_url"]
            self.assertEqual(value, "https://127.0.0.1:8443/index.html")

    def test_host_runtime_does_not_replace_system_certificate_store(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            controller = host_app.HostController(ROOT)
            controller.paths = {"data": root / "data", "config": root / "config", "state": root / "state"}
            controller.tls_material = type("Tls", (), {
                "server_certificate": root / "server.crt",
                "server_private_key": root / "server.key",
                "ca_certificate": root / "ca.crt",
            })()
            with patch.dict(os.environ, {"SSL_CERT_FILE": "/system/ca-bundle.crt", "REQUESTS_CA_BUNDLE": "/system/ca-bundle.crt"}):
                env = controller._runtime_env()
            self.assertEqual(env["NEXUS_TLS_CAFILE"], str(root / "ca.crt"))
            self.assertEqual(env["SSL_CERT_FILE"], "/system/ca-bundle.crt")
            self.assertEqual(env["REQUESTS_CA_BUNDLE"], "/system/ca-bundle.crt")

    def test_coordinator_and_companion_are_configured_for_tls(self):
        source = (ROOT / "scripts" / "nexus_host_service.py").read_text(encoding="utf-8")
        companion = (ROOT / "scripts" / "nexus_web_host_companion.py").read_text(encoding="utf-8")
        worker = (ROOT / "server" / "nexus_lab" / "worker.py").read_text(encoding="utf-8")
        self.assertIn('"https://127.0.0.1:8787" if tls_enabled', source)
        self.assertIn('"--ssl-certfile", tls_certfile', source)
        self.assertIn('config["tls_ca_file"] = tls_ca_file', source)
        self.assertIn('context.wrap_socket(server.socket, server_side=True)', companion)
        self.assertIn('verify=verify', worker)


if __name__ == "__main__":
    unittest.main()
