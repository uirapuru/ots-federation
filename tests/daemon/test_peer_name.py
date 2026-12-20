import asyncio

import pytest

from ots_federation_daemon.peer_name import PeerNameError, discover_server_name
from tests.daemon import pki
from tests.daemon.fake_hub import start_fake_hub
from tests.daemon.tls_material import hub_material, peer_material


def discover(port, material, root_ca=None):
    return discover_server_name(
        "127.0.0.1", port, (root_ca or material.hub_ca.cert_pem).encode(),
        (material.client.cert_pem + material.client_ca.cert_pem).encode(),
        material.client.key_pem.encode(), timeout=5)


def run(material, root_ca=None):
    async def scenario():
        server, port, _ = await start_fake_hub(material)
        try:
            return await discover(port, material, root_ca)
        finally:
            await server.stop(0)
    return asyncio.run(scenario())


def test_discover_returns_first_dns_san():
    material = peer_material("takserver", ("peer.example", "other.example"))
    assert run(material) == "peer.example"


def test_discover_falls_back_to_cn():
    ca = pki.generate_ca("cn-only CA")
    base = hub_material()
    server = pki.issue_cert(ca, "cn-only.example", server=True)
    material = type(base)(ca, server, base.client_ca, base.client)
    assert run(material) == "cn-only.example"


def test_discover_rejects_untrusted_chain():
    material = peer_material()
    other = pki.generate_ca("some other CA")
    with pytest.raises(PeerNameError, match="untrusted"):
        run(material, root_ca=other.cert_pem)
