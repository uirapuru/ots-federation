"""Federation v2 server role (inbound direct federations)."""

import asyncio
from dataclasses import dataclass
from functools import lru_cache

import grpc
import pytest

from ots_federation_daemon.hub_link import MAX_RECEIVE_BYTES
from ots_federation_daemon.links import LinkUnavailable, RolUnsupported
from ots_federation_daemon.proto import fig_pb2, fig_pb2_grpc
from ots_federation_daemon.server import FederationServer, InboundPeer, ServerSession
from tests.daemon import pki
from tests.daemon.fake_hub import wait_until

SERVER_NAME = "fed.test"


@dataclass(frozen=True)
class Material:
    our_ca: pki.KeyPair
    server: pki.KeyPair
    ca_a: pki.KeyPair
    client_a: pki.KeyPair
    ca_b: pki.KeyPair
    client_b: pki.KeyPair
    root_c: pki.KeyPair
    intermediate_c: pki.KeyPair
    client_c: pki.KeyPair
    ca_unknown: pki.KeyPair
    client_unknown: pki.KeyPair


@lru_cache(maxsize=None)
def material() -> Material:
    our_ca = pki.generate_ca("OTS Federation CA alfa")
    server = pki.issue_cert(our_ca, "fed-alfa", server=True, dns_names=[SERVER_NAME])
    ca_a = pki.generate_ca("partner A CA")
    ca_b = pki.generate_ca("partner B CA")
    root_c = pki.generate_ca("partner C root")
    intermediate_c = pki.issue_intermediate_ca(root_c, "partner C intermediate")
    ca_unknown = pki.generate_ca("stranger CA")
    return Material(
        our_ca, server,
        ca_a, pki.issue_cert(ca_a, "takserver-a", server=True, dns_names=["a.example"]),
        ca_b, pki.issue_cert(ca_b, "takserver-b", server=True, dns_names=["b.example"]),
        root_c, intermediate_c,
        pki.issue_cert(intermediate_c, "takserver-c", server=True, dns_names=["c.example"]),
        ca_unknown, pki.issue_cert(ca_unknown, "stranger", server=False))


def peer(group: str, *cas: pki.KeyPair, labels=("FEDSPIKE",)) -> InboundPeer:
    return InboundPeer(group=group, ca_pem="".join(c.cert_pem for c in cas).encode(), labels=labels)


class Harness:
    def __init__(self, partners: dict, *, idle_timeout: float = 30.0) -> None:
        m = material()
        self.partners = partners
        self.events: list = []
        self.rols: list = []
        self.states: list = []

        async def on_event(group, event):
            self.events.append((group, event.event.uid))

        async def on_rol(group, program):
            self.rols.append((group, program.program))

        self.server = FederationServer(
            bind="127.0.0.1", port=0,
            identity=lambda: ((m.server.cert_pem + m.our_ca.cert_pem).encode(), m.server.key_pem.encode()),
            partners=lambda: self.partners, on_event=on_event, on_rol=on_rol,
            on_state=lambda group, connected: self.states.append((group, connected)),
            env="alfa", idle_timeout=idle_timeout)

    def channel(self, client: pki.KeyPair, extra_chain: str = "") -> grpc.aio.Channel:
        m = material()
        creds = grpc.ssl_channel_credentials(
            root_certificates=m.our_ca.cert_pem.encode(), private_key=client.key_pem.encode(),
            certificate_chain=(client.cert_pem + extra_chain).encode())
        return grpc.aio.secure_channel(
            f"127.0.0.1:{self.server.port}", creds,
            options=[("grpc.ssl_target_name_override", SERVER_NAME),
                     ("grpc.use_local_subchannel_pool", 1)],
            compression=grpc.Compression.Gzip)


def subscription() -> fig_pb2.Subscription:
    return fig_pb2.Subscription(
        identity=fig_pb2.Identity(name="takserver", uid="u-1", serverId="node-1",
                                  type=fig_pb2.Identity.FEDERATION_TAK_CLIENT),
        version=fig_pb2.TakServerVersion(major=5, minor=8))


def event(uid: str) -> fig_pb2.FederatedEvent:
    return fig_pb2.FederatedEvent(event=fig_pb2.GeoEvent(uid=uid, type="a-f-G"))


async def health(channel) -> int:
    reply = await fig_pb2_grpc.FederatedChannelStub(channel).HealthCheck(
        fig_pb2.ClientHealth(status=fig_pb2.ClientHealth.SERVING), timeout=5)
    return reply.status


async def health_code(channel) -> grpc.StatusCode:
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await health(channel)
    return caught.value.code()


def run(harness: Harness, scenario):
    async def main():
        await harness.server.start()
        try:
            await scenario()
        finally:
            await harness.server.stop()

    asyncio.run(main())


class EventReader:
    """Reads ClientEventStream in the background (events the server sends us)."""

    def __init__(self, channel) -> None:
        self.call = fig_pb2_grpc.FederatedChannelStub(channel).ClientEventStream(subscription())
        self.received: list[str] = []
        self.task = asyncio.create_task(self._read())

    async def _read(self):
        async for item in self.call:
            self.received.append(item.event.uid)


def test_recognised_partner_gets_serving_health():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            assert await health(channel) == fig_pb2.ServerHealth.SERVING

    run(h, scenario)


def test_groups_stream_starts_with_serving_update():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a, labels=("FEDSPIKE", "OPS"))})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            call = fig_pb2_grpc.FederatedChannelStub(channel).ServerFederateGroupsStream(subscription())
            first = await asyncio.wait_for(call.read(), 5)
            assert first.HasField("streamUpdate")
            assert first.streamUpdate.status == fig_pb2.ServerHealth.SERVING
            second = await asyncio.wait_for(call.read(), 5)
            assert list(second.federateGroups) == ["FED-AAAA", "FEDSPIKE", "OPS"]
            call.cancel()

    run(h, scenario)


def test_events_both_ways():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            stub = fig_pb2_grpc.FederatedChannelStub(channel)
            reader = EventReader(channel)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            assert h.states == [("FED-AAAA", True)]
            session = h.server.session("FED-AAAA")
            assert session.kind == "inbound" and session.connected
            await session.send(event("out-1"))
            await wait_until(lambda: reader.received == ["out-1"])

            async def incoming():
                yield event("in-1")
                yield event("in-2")

            reply = await stub.ServerEventStream(incoming())
            assert reply.version.major > 0
            assert (reply.identity.name, reply.identity.serverId) == ("fed-alfa", "taklab-alfa")
            assert reply.identity.uid
            await stub.SendOneEvent(event("in-3"))
            await wait_until(lambda: len(h.events) == 3)
            assert h.events == [("FED-AAAA", "in-1"), ("FED-AAAA", "in-2"), ("FED-AAAA", "in-3")]

            # ROL both ways
            rol_call = stub.ClientROLStream(subscription())
            await wait_until(lambda: session.rol_attached)
            send_rol = asyncio.create_task(session.send_rol(fig_pb2.ROL(program="out-rol")))
            got = await asyncio.wait_for(rol_call.read(), 5)
            assert got.program == "out-rol"
            await send_rol

            async def programs():
                yield fig_pb2.ROL(program="in-rol")

            await stub.ServerROLStream(programs())
            await wait_until(lambda: h.rols == [("FED-AAAA", "in-rol")])

            async def no_groups():
                return
                yield

            reply = await stub.ClientFederateGroupsStream(no_groups())
            assert reply.version.major > 0
            rol_call.cancel()
            reader.call.cancel()

    run(h, scenario)


def test_unsupported_methods_are_unimplemented():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            stub = fig_pb2_grpc.FederatedChannelStub(channel)
            for call in (lambda: stub.SendOneBlob(fig_pb2.BinaryBlob()),
                         lambda: stub.getIdentity(fig_pb2.Empty()),
                         lambda: stub.Getx509Identity(fig_pb2.Empty()),
                         lambda: stub.GetAuthTokenByX509(fig_pb2.BinaryBlob()),
                         lambda: stub.BinaryMessageStream(_one(fig_pb2.BinaryBlob()))):
                with pytest.raises(grpc.aio.AioRpcError) as caught:
                    await call()
                assert caught.value.code() == grpc.StatusCode.UNIMPLEMENTED

    run(h, scenario)


def test_one_event_per_server_stream_is_fine():
    """OTS 1.8.3 opens a new ServerEventStream per event."""
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            stub = fig_pb2_grpc.FederatedChannelStub(channel)
            reader = EventReader(channel)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            for n in range(10):
                async def one(n=n):
                    yield event(f"in-{n}")

                await stub.ServerEventStream(one())
            await wait_until(lambda: len(h.events) == 10)
            assert [uid for _, uid in h.events] == [f"in-{n}" for n in range(10)]
            assert h.server.session("FED-AAAA").connected
            assert h.states == [("FED-AAAA", True)]
            reader.call.cancel()

    run(h, scenario)


def test_unknown_ca_is_rejected_at_tls():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_unknown) as channel:
            assert await health_code(channel) == grpc.StatusCode.UNAVAILABLE
        assert h.events == [] and h.states == []

    run(h, scenario)


def test_ca_of_removed_federation_rejected_after_refresh():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a), "FED-BBBB": peer("FED-BBBB", m.ca_b)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            reader = EventReader(channel)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            session = h.server.session("FED-AAAA")
            del h.partners["FED-AAAA"]
            h.server.refresh()
            assert h.server.session("FED-AAAA") is None
            assert not session.connected
            await wait_until(lambda: reader.task.done())
            assert h.states == [("FED-AAAA", True), ("FED-AAAA", False)]
            # an already open TLS connection gets no further access
            assert await health_code(channel) == grpc.StatusCode.PERMISSION_DENIED
            with pytest.raises(LinkUnavailable):
                await session.send(event("out"))
        async with h.channel(m.client_a) as channel:
            assert await health_code(channel) == grpc.StatusCode.UNAVAILABLE
        async with h.channel(m.client_b) as channel:
            assert await health(channel) == fig_pb2.ServerHealth.SERVING

    run(h, scenario)


def test_refresh_closes_session_when_partner_ca_changes():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            EventReader(channel)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            h.server.refresh()
            assert h.server.session("FED-AAAA") is not None
            h.partners["FED-AAAA"] = peer("FED-AAAA", m.ca_b)
            h.server.refresh()
            assert h.server.session("FED-AAAA") is None
            assert h.states[-1] == ("FED-AAAA", False)

    run(h, scenario)


def test_inbound_leaf_signed_by_intermediate_maps_to_federation():
    m = material()
    # bundle root + intermediate, peer sends only its leaf
    h = Harness({"FED-CCCC": peer("FED-CCCC", m.root_c, m.intermediate_c),
                 "FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_c) as channel:
            assert await health(channel) == fig_pb2.ServerHealth.SERVING
            await fig_pb2_grpc.FederatedChannelStub(channel).SendOneEvent(event("c-1"))
        assert h.events == [("FED-CCCC", "c-1")]

    run(h, scenario)


def test_inbound_chain_with_intermediate_maps_to_root_only_bundle():
    m = material()
    # bundle holds only the root, peer sends leaf + intermediate
    h = Harness({"FED-CCCC": peer("FED-CCCC", m.root_c), "FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_c, extra_chain=m.intermediate_c.cert_pem) as channel:
            assert await health(channel) == fig_pb2.ServerHealth.SERVING
            await fig_pb2_grpc.FederatedChannelStub(channel).SendOneEvent(event("c-2"))
        assert h.events == [("FED-CCCC", "c-2")]

    run(h, scenario)


def test_same_ca_in_two_federations_is_denied():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a), "FED-BBBB": peer("FED-BBBB", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            assert await health_code(channel) == grpc.StatusCode.PERMISSION_DENIED
            call = fig_pb2_grpc.FederatedChannelStub(channel).ClientEventStream(subscription())
            with pytest.raises(grpc.aio.AioRpcError) as caught:
                await call.read()
            assert caught.value.code() == grpc.StatusCode.PERMISSION_DENIED
        assert h.states == [] and h.server.session("FED-AAAA") is None

    run(h, scenario)


def test_second_session_replaces_first():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as first, h.channel(m.client_a) as second:
            old_reader = EventReader(first)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            old = h.server.session("FED-AAAA")
            groups = fig_pb2_grpc.FederatedChannelStub(first).ServerFederateGroupsStream(subscription())
            groups_task = asyncio.create_task(_drain(groups))
            await asyncio.sleep(0.2)
            new_reader = EventReader(second)
            await wait_until(lambda: h.server.session("FED-AAAA") is not old)
            new = h.server.session("FED-AAAA")
            assert new is not None and new.connected and not old.connected
            # older streams end
            await asyncio.wait_for(old_reader.task, 5)
            await asyncio.wait_for(groups_task, 5)
            with pytest.raises(LinkUnavailable):
                await old.send(event("lost"))
            await new.send(event("once"))
            await wait_until(lambda: new_reader.received == ["once"])
            await asyncio.sleep(0.2)
            assert old_reader.received == []
            assert ("FED-AAAA", False) not in h.states
            new_reader.call.cancel()

    run(h, scenario)


async def _drain(call):
    async for _ in call:
        pass


def test_idle_session_expires():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)}, idle_timeout=0.6)

    async def scenario():
        async with h.channel(m.client_a) as channel:
            reader = EventReader(channel)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            # HealthCheck keeps the session alive
            for _ in range(4):
                await asyncio.sleep(0.3)
                await health(channel)
            assert h.server.session("FED-AAAA") is not None
            await wait_until(lambda: h.server.session("FED-AAAA") is None, timeout=5)
            assert h.states == [("FED-AAAA", True), ("FED-AAAA", False)]
            await asyncio.wait_for(reader.task, 5)

    run(h, scenario)


def test_new_partner_accepted_without_restart():
    m = material()
    h = Harness({})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            assert await health_code(channel) == grpc.StatusCode.UNAVAILABLE
        h.partners["FED-AAAA"] = peer("FED-AAAA", m.ca_a)
        async with h.channel(m.client_a) as channel:
            assert await health(channel) == fig_pb2.ServerHealth.SERVING

    run(h, scenario)


def test_send_without_session_raises_link_unavailable():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        assert h.server.session("FED-AAAA") is None
        async with h.channel(m.client_a) as channel:
            reader = EventReader(channel)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            session = h.server.session("FED-AAAA")
            reader.call.cancel()
            await wait_until(lambda: h.server.session("FED-AAAA") is None)
            assert not session.connected
            with pytest.raises(LinkUnavailable):
                await session.send(event("out"))
            with pytest.raises(LinkUnavailable):
                await session.send_rol(fig_pb2.ROL(program="out"))
            assert h.states == [("FED-AAAA", True), ("FED-AAAA", False)]

    run(h, scenario)


async def _one(message):
    yield message


def test_pending_send_fails_when_session_ends():
    async def scenario():
        session = ServerSession("FED-AAAA", b"", "ipv4:x", 0.0)
        # no ClientEventStream consumes the queue, so the event waits until the session ends
        pending = asyncio.create_task(session.send(event("stuck")))
        await asyncio.sleep(0.05)
        session.close()
        with pytest.raises(LinkUnavailable):
            await asyncio.wait_for(pending, 5)

    asyncio.run(scenario())


def test_timed_out_event_is_not_sent_later():
    async def scenario():
        session = ServerSession("FED-AAAA", b"", "ipv4:x", 0.0)
        with pytest.raises(LinkUnavailable):
            await session.send(event("late"), timeout=0.1)
        stream = session.stream_events()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(stream.__anext__(), 0.3)
        session.close()

    asyncio.run(scenario())


def test_timed_out_rol_is_not_sent_later():
    async def scenario():
        session = ServerSession("FED-AAAA", b"", "ipv4:x", 0.0)
        session._rol_streams = 1  # a ClientROLStream that does not read (stuck partner)
        with pytest.raises(LinkUnavailable) as caught:
            await session.send_rol(fig_pb2.ROL(program="late"), timeout=0.1)
        assert not isinstance(caught.value, RolUnsupported)
        assert session._rols.empty()
        session.close()

    asyncio.run(scenario())


def test_rol_without_rol_stream_fails_fast():
    """OTS 1.8.3 never opens ClientROLStream: send_rol must not wait 30 s."""
    assert not issubclass(RolUnsupported, LinkUnavailable)
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            reader = EventReader(channel)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            session = h.server.session("FED-AAAA")
            with pytest.raises(RolUnsupported):
                await asyncio.wait_for(session.send_rol(fig_pb2.ROL(program="x")), 1)
            assert session._rols.empty()
            # attached and then closed again: fails fast as well
            rol_call = fig_pb2_grpc.FederatedChannelStub(channel).ClientROLStream(subscription())
            await wait_until(lambda: session.rol_attached)
            rol_call.cancel()
            await wait_until(lambda: not session.rol_attached)
            with pytest.raises(RolUnsupported):
                await asyncio.wait_for(session.send_rol(fig_pb2.ROL(program="y")), 1)
            reader.call.cancel()

    run(h, scenario)


@pytest.mark.parametrize("change", ["removed", "ca_changed"])
@pytest.mark.parametrize("rpc", ["ServerEventStream", "ServerROLStream"])
def test_open_inbound_stream_stops_after_refresh(change, rpc):
    """TAK keeps one ServerEventStream for the whole connection."""
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            outgoing: asyncio.Queue = asyncio.Queue()

            async def messages():
                while True:
                    item = await outgoing.get()
                    if item is None:
                        return
                    yield item

            if rpc == "ServerEventStream":
                make = lambda uid: event(uid)
                delivered = lambda: [uid for _, uid in h.events]
            else:
                make = lambda uid: fig_pb2.ROL(program=uid)
                delivered = lambda: [p for _, p in h.rols]
            call = getattr(fig_pb2_grpc.FederatedChannelStub(channel), rpc)(messages())
            await outgoing.put(make("first"))
            await wait_until(lambda: delivered() == ["first"])
            if change == "removed":
                del h.partners["FED-AAAA"]
            else:
                h.partners["FED-AAAA"] = peer("FED-AAAA", m.ca_b)
            h.server.refresh()
            await outgoing.put(make("second"))
            with pytest.raises(grpc.aio.AioRpcError) as caught:
                await asyncio.wait_for(call, 5)
            assert caught.value.code() == grpc.StatusCode.PERMISSION_DENIED
            await asyncio.sleep(0.1)
            assert delivered() == ["first"]

    run(h, scenario)


def test_oversized_event_refused():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def scenario():
        async with h.channel(m.client_a) as channel:
            stub = fig_pb2_grpc.FederatedChannelStub(channel)
            big = event("big")
            big.event.other = "0" * (2 * MAX_RECEIVE_BYTES)

            async def one():
                yield big

            with pytest.raises(grpc.aio.AioRpcError) as caught:
                await stub.ServerEventStream(one())
            assert caught.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            await stub.SendOneEvent(event("small"))
            await wait_until(lambda: h.events == [("FED-AAAA", "small")])

    run(h, scenario)


def test_status_and_stop_end_sessions():
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a)})

    async def main():
        await h.server.start()
        async with h.channel(m.client_a) as channel:
            EventReader(channel)
            await wait_until(lambda: h.server.session("FED-AAAA") is not None)
            session = h.server.session("FED-AAAA")
            state = session.status()
            assert state["connected"] is True and state["connected_since"]
            await h.server.stop()
            assert not session.connected
            assert h.states == [("FED-AAAA", True), ("FED-AAAA", False)]

    asyncio.run(main())


def test_denied_peer_warns_once_per_interval(caplog):
    """A removed TAK partner keeps sending HealthCheck every 3 s: one WARNING, then DEBUG."""
    import logging
    m = material()
    h = Harness({"FED-AAAA": peer("FED-AAAA", m.ca_a), "FED-BBBB": peer("FED-BBBB", m.ca_a)})
    now = [1000.0]
    h.server._clock = lambda: now[0]

    def denied(level):
        return [r for r in caplog.records if r.levelno == level and "denied" in r.getMessage()]

    async def scenario():
        async with h.channel(m.client_a) as channel:
            for _ in range(3):
                assert await health_code(channel) == grpc.StatusCode.PERMISSION_DENIED
            assert len(denied(logging.WARNING)) == 1 and len(denied(logging.DEBUG)) == 2
            now[0] += 301
            assert await health_code(channel) == grpc.StatusCode.PERMISSION_DENIED
            assert len(denied(logging.WARNING)) == 2

    with caplog.at_level(logging.DEBUG, logger="ots_federation_daemon.server"):
        run(h, scenario)
