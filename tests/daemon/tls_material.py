"""Material TLS dla testow sidecara (klucze z pki.py).

Generowanie kluczy RSA 4096 trwa, wiec material powstaje raz na przebieg.
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from tests.daemon import pki
from ots_federation_daemon.config import GroupIdentity

HUB_NAME = "fedhub.test"


@dataclass(frozen=True)
class HubMaterial:
    hub_ca: pki.KeyPair
    server: pki.KeyPair
    client_ca: pki.KeyPair
    client: pki.KeyPair


@lru_cache(maxsize=None)
def hub_material() -> HubMaterial:
    hub_ca = pki.generate_ca("test hub CA")
    server = pki.issue_cert(hub_ca, HUB_NAME, server=True, dns_names=[HUB_NAME])
    client_ca = pki.generate_ca("OTS Federation CA alfa")
    client = pki.issue_cert(client_ca, "fed-alfa", server=False)
    return HubMaterial(hub_ca, server, client_ca, client)


def write_sidecar_tls(directory: Path, material: HubMaterial) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "tls.crt").write_text(material.client.cert_pem + material.client_ca.cert_pem)
    (directory / "tls.key").write_text(material.client.key_pem)
    (directory / "hub-ca.pem").write_text(material.hub_ca.cert_pem)
    return directory


@dataclass(frozen=True)
class OtsMaterial:
    ca: pki.KeyPair
    server: pki.KeyPair
    client: pki.KeyPair


@lru_cache(maxsize=None)
def ots_material(username: str = "fed_FED_AAAA") -> OtsMaterial:
    ca = pki.generate_ca("test OTS CA")
    server = pki.issue_cert(ca, "opentakserver", server=True, dns_names=["localhost", "opentakserver"])
    client = pki.issue_cert(ca, username, server=False)
    return OtsMaterial(ca, server, client)


def write_identity(directory: Path, material: OtsMaterial, group: str = "FED-AAAA") -> GroupIdentity:
    directory.mkdir(parents=True, exist_ok=True)
    cert, key, ca = directory / f"{group}.pem", directory / f"{group}.key", directory / "ca.pem"
    cert.write_text(material.client.cert_pem)
    key.write_text(material.client.key_pem)
    ca.write_text(material.ca.cert_pem)
    return GroupIdentity(cert, key, ca)


@lru_cache(maxsize=None)
def peer_material(server_cn: str = "takserver", dns_names: tuple[str, ...] = ("peer.example",)) -> HubMaterial:
    """Partner TAK Server style material: server cert with the given CN and SANs."""
    ca = pki.generate_ca("test partner CA")
    server = pki.issue_cert(ca, server_cn, server=True, dns_names=list(dns_names))
    client_ca = pki.generate_ca("OTS Federation CA alfa")
    client = pki.issue_cert(client_ca, "fed-alfa", server=False)
    return HubMaterial(ca, server, client_ca, client)
