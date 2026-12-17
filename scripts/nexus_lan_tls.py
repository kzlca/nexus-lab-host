#!/usr/bin/env python3
"""Create and maintain NEXUS LAB's private LAN certificate authority and TLS pair.

The CA private key never leaves the host user's private Host App configuration
folder. Only the public CA certificate is distributed to guest devices. The
cryptography package is bundled into the standalone Host App, so OpenSSL does
not need to be installed on the host computer.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import shutil
import ssl
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


@dataclass(frozen=True)
class TLSMaterial:
    ca_certificate: Path
    ca_private_key: Path
    server_certificate: Path
    server_private_key: Path
    fingerprint_sha256: str


def _fingerprint(certificate: Path) -> str:
    parsed = x509.load_pem_x509_certificate(certificate.read_bytes())
    return hashlib.sha256(parsed.public_bytes(serialization.Encoding.DER)).hexdigest().upper()


def _normalise_addresses(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    for value in ("127.0.0.1", "::1", *values):
        try:
            address = ipaddress.ip_address(str(value).split("%", 1)[0])
        except ValueError:
            continue
        rendered = address.compressed
        if rendered not in result:
            result.append(rendered)
    return result


def _write_private_key(path: Path, key: rsa.RSAPrivateKey) -> None:
    payload = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.write_bytes(payload)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _write_certificate(path: Path, certificate: x509.Certificate, *, private: bool = False) -> None:
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    try:
        path.chmod(0o600 if private else 0o644)
    except OSError:
        pass


def _public_key_bytes(key) -> bytes:
    return key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def _load_existing_ca(ca_cert: Path, ca_key: Path) -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    try:
        certificate = x509.load_pem_x509_certificate(ca_cert.read_bytes())
        private_key = serialization.load_pem_private_key(ca_key.read_bytes(), password=None)
    except Exception as exc:
        raise RuntimeError(f"The existing NEXUS LAB LAN CA cannot be read: {exc}") from exc
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise RuntimeError("The existing NEXUS LAB LAN CA key is not an RSA private key.")
    if _public_key_bytes(certificate.public_key()) != _public_key_bytes(private_key.public_key()):
        raise RuntimeError("The existing NEXUS LAB LAN CA certificate and private key do not match.")
    try:
        constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
    except x509.ExtensionNotFound as exc:
        raise RuntimeError("The existing NEXUS LAB LAN certificate is not marked as a certificate authority.") from exc
    if not constraints.ca:
        raise RuntimeError("The existing NEXUS LAB LAN certificate is not a certificate authority.")
    return certificate, private_key


def _create_ca() -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "NEXUS LAB Private LAN Root CA")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=None, decipher_only=None,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return certificate, key


def _create_server_certificate(
    ca_certificate: x509.Certificate,
    ca_key: rsa.RSAPrivateKey,
    addresses: Iterable[str],
) -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    names: list[x509.GeneralName] = [x509.DNSName("localhost")]
    for value in addresses:
        address = ipaddress.ip_address(value)
        names.append(x509.IPAddress(address))
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=397))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=True,
                data_encipherment=False, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=None, decipher_only=None,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return certificate, key


def ensure_tls_material(directory: Path, lan_addresses: Iterable[str]) -> TLSMaterial:
    """Create a persistent root CA and fresh leaf certificate for current LAN IPs.

    An incomplete or mismatched pre-existing CA fails closed. The CA key is
    preserved across launches so guest devices do not need to trust a new root.
    """
    directory = directory.expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        directory.chmod(0o700)
    except OSError:
        pass

    ca_key_path = directory / "nexus-lab-lan-ca.key"
    ca_cert_path = directory / "nexus-lab-lan-ca.crt"
    server_key_path = directory / "nexus-lab-lan-server.key"
    server_cert_path = directory / "nexus-lab-lan-server.crt"

    if ca_key_path.exists() != ca_cert_path.exists():
        raise RuntimeError(
            f"The NEXUS LAB LAN CA is incomplete in {directory}. Both the CA certificate and private key must exist. "
            "Do not delete either file; restore the missing file from your protected backup."
        )

    if ca_key_path.exists():
        ca_certificate, ca_key = _load_existing_ca(ca_cert_path, ca_key_path)
    else:
        ca_certificate, ca_key = _create_ca()
        _write_private_key(ca_key_path, ca_key)
        _write_certificate(ca_cert_path, ca_certificate)

    addresses = _normalise_addresses(lan_addresses)
    server_certificate, server_key = _create_server_certificate(ca_certificate, ca_key, addresses)
    with tempfile.TemporaryDirectory(prefix="nexus-lan-cert-", dir=str(directory)) as temporary:
        temporary_dir = Path(temporary)
        temporary_key = temporary_dir / "server.key"
        temporary_cert = temporary_dir / "server.crt"
        _write_private_key(temporary_key, server_key)
        _write_certificate(temporary_cert, server_certificate)
        shutil.copyfile(temporary_key, server_key_path)
        shutil.copyfile(temporary_cert, server_cert_path)

    for path, mode in ((server_key_path, 0o600), (server_cert_path, 0o644)):
        try:
            path.chmod(mode)
        except OSError:
            pass

    # Verify the written PEM pair and issuer before returning paths to listeners.
    written_cert = x509.load_pem_x509_certificate(server_cert_path.read_bytes())
    written_key = serialization.load_pem_private_key(server_key_path.read_bytes(), password=None)
    if _public_key_bytes(written_cert.public_key()) != _public_key_bytes(written_key.public_key()):
        raise RuntimeError("The generated NEXUS LAB LAN certificate and private key do not match.")
    if written_cert.issuer != ca_certificate.subject:
        raise RuntimeError("The generated NEXUS LAB LAN server certificate has an unexpected issuer.")
    # Exercise Python's SSL parser as an additional compatibility check.
    ssl.PEM_cert_to_DER_cert(server_cert_path.read_text(encoding="ascii"))

    return TLSMaterial(
        ca_certificate=ca_cert_path,
        ca_private_key=ca_key_path,
        server_certificate=server_cert_path,
        server_private_key=server_key_path,
        fingerprint_sha256=_fingerprint(ca_cert_path),
    )
