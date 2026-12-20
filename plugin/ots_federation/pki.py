"""Federation CA and the client identity presented to hubs."""

import datetime
import ipaddress
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .state import atomic_write, private_dir

CA_DAYS = 3650
HUB_IDENTITY_DAYS = 730


class CaMissing(Exception):
    """Federations exist but the CA files are missing or unreadable: never create a new CA."""


def _key_pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def ensure_federation_ca(root: Path, *, has_federations: bool) -> tuple[bytes, bytes]:
    ca_dir = Path(root) / "ca"
    cert_path, key_path = ca_dir / "ca.pem", ca_dir / "ca.key"
    if cert_path.exists() or key_path.exists() or has_federations:
        try:
            pem, key = cert_path.read_bytes(), key_path.read_bytes()
            x509.load_pem_x509_certificate(pem)
            serialization.load_pem_private_key(key, None)
        except (OSError, ValueError) as exc:
            raise CaMissing(f"federation CA in {ca_dir} is missing or unreadable: {exc}") from exc
        return pem, key
    private_dir(Path(root))
    private_dir(ca_dir)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OTS Federation CA")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(_now() - datetime.timedelta(minutes=5))
            .not_valid_after(_now() + datetime.timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False),
                           critical=True)
            .sign(key, hashes.SHA256()))
    pem, key_pem = cert.public_bytes(serialization.Encoding.PEM), _key_pem(key)
    atomic_write(key_path, key_pem)
    atomic_write(cert_path, pem, 0o644)
    return pem, key_pem


def issue_hub_identity(ca_pem: bytes, ca_key: bytes, server_name: str) -> tuple[bytes, bytes]:
    """Client certificate CN=server_name; the returned chain is certificate + CA."""
    ca = x509.load_pem_x509_certificate(ca_pem)
    signer = serialization.load_pem_private_key(ca_key, None)
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, server_name)]))
            .issuer_name(ca.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(_now() - datetime.timedelta(minutes=5))
            .not_valid_after(_now() + datetime.timedelta(days=HUB_IDENTITY_DAYS))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(signer, hashes.SHA256()))
    chain = cert.public_bytes(serialization.Encoding.PEM) + ca_pem
    return chain, _key_pem(key)


def issue_server_identity(ca_pem: bytes, ca_key: bytes, server_name: str) -> tuple[bytes, bytes]:
    """Server certificate for the server role: CN and SAN (DNS or IP) = server_name, serverAuth +
    clientAuth; the returned chain is certificate + CA. Peers check the SAN, not the CN."""
    ca = x509.load_pem_x509_certificate(ca_pem)
    signer = serialization.load_pem_private_key(ca_key, None)
    try:
        san: x509.GeneralName = x509.IPAddress(ipaddress.ip_address(server_name))
    except ValueError:
        san = x509.DNSName(server_name)
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, server_name)]))
            .issuer_name(ca.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(_now() - datetime.timedelta(minutes=5))
            .not_valid_after(_now() + datetime.timedelta(days=HUB_IDENTITY_DAYS))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([san]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH,
                                                  ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(signer, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM) + ca_pem, _key_pem(key)


def fingerprint(pem: bytes) -> str:
    cert = x509.load_pem_x509_certificate(pem)
    digest = cert.fingerprint(hashes.SHA256()).hex().upper()
    return " ".join(digest[i:i + 4] for i in range(0, len(digest), 4))
