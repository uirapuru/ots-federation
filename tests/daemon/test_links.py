import asyncio

import pytest

from ots_federation_daemon.hub_link import HubUnavailable
from ots_federation_daemon.links import LinkTable, LinkUnavailable
from ots_federation_daemon.proto import fig_pb2


class FakeLink:
    kind = "outbound"

    def __init__(self, connected=True):
        self.connected = connected
        self.sent, self.rols = [], []

    async def send(self, event):
        self.sent.append(event)

    async def send_rol(self, program):
        self.rols.append(program)

    def status(self):
        return {"address": "partner:9102"}


def test_hub_unavailable_is_a_link_unavailable():
    assert issubclass(HubUnavailable, LinkUnavailable)


def test_link_table_send_without_link_raises():
    table = LinkTable()
    with pytest.raises(LinkUnavailable):
        asyncio.run(table.send("FED-AAAA", fig_pb2.FederatedEvent()))
    with pytest.raises(LinkUnavailable):
        asyncio.run(table.send_rol("FED-AAAA", fig_pb2.ROL()))


def test_link_table_routes_by_group_and_unregisters():
    table = LinkTable()
    a, b = FakeLink(), FakeLink()
    table.set("FED-AAAA", a)
    table.set("FED-BBBB", b)
    event, program = fig_pb2.FederatedEvent(), fig_pb2.ROL(program="x")
    asyncio.run(table.send("FED-BBBB", event))
    asyncio.run(table.send_rol("FED-AAAA", program))
    assert (a.sent, b.sent, a.rols, b.rols) == ([], [event], [program], [])
    assert table.get("FED-AAAA") is a
    table.set("FED-AAAA", None)
    assert table.get("FED-AAAA") is None
    with pytest.raises(LinkUnavailable):
        asyncio.run(table.send("FED-AAAA", event))


def test_link_table_status():
    table = LinkTable()
    table.set("FED-AAAA", FakeLink(connected=False))
    assert table.status() == {"FED-AAAA": {"kind": "outbound", "connected": False, "address": "partner:9102"}}
