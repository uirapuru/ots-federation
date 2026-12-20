import asyncio

import grpc
import pytest

from tests.daemon import pki
from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.backoff import Backoff
from ots_federation_daemon.hub_link import MAX_RECEIVE_BYTES, HubLink, HubUnavailable, TlsFiles
from tests.daemon.fake_hub import start_fake_hub, wait_until
from tests.daemon.tls_material import HUB_NAME, hub_material, peer_material, write_sidecar_tls


def event(uid):
    return fig_pb2.FederatedEvent(event=fig_pb2.GeoEvent(uid=uid, type="a-f-G"),
                                  federateGroups=["FED-AAAA"])


def make_link(tls_dir, port, received, **kwargs):
    async def on_event(ev):
        received.append(ev)

    return HubLink(address=f"127.0.0.1:{port}", server_name=HUB_NAME, env="alfa",
                   tls_dir=tls_dir, on_event=on_event, backoff=Backoff((0.1,)), **kwargs)


async def stop(task, *servers):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    for server in servers:
        await server.stop(0)


def test_connects_announces_groups_and_exchanges_events(tmp_path):
    async def scenario():
        material = hub_material()
        server, port, hub = await start_fake_hub(material)
        received, states = [], []
        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, received,
                         on_state=states.append)
        link.configure(["FED-BBBB", "FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            subscription = hub.subscriptions[0]
            assert subscription.version.major > 0
            assert (subscription.identity.name, subscription.identity.serverId) == ("fed-alfa", "taklab-alfa")
            assert subscription.identity.type == fig_pb2.Identity.FEDERATION_TAK_CLIENT
            await wait_until(lambda: hub.announced)
            assert hub.announced[0] == ["FED-AAAA", "FED-BBBB"]
            await link.send(event("out-1"))
            await wait_until(lambda: [e.event.uid for e in hub.received] == ["out-1"])
            await hub.to_client.put(event("in-1"))
            await wait_until(lambda: [e.event.uid for e in received] == ["in-1"])
            assert states[0] is True
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_reconnects_after_hub_restart(tmp_path):
    async def scenario():
        material = hub_material()
        server, port, _ = await start_fake_hub(material)
        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, [])
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        second = None
        try:
            await wait_until(lambda: link.connected)
            await server.stop(0)
            await wait_until(lambda: not link.connected)
            with pytest.raises(HubUnavailable):
                await link.send(event("lost"))
            second, _, hub = await start_fake_hub(material, port=port)
            await wait_until(lambda: link.connected, timeout=15)
            await link.send(event("after"))
            await wait_until(lambda: [e.event.uid for e in hub.received] == ["after"])
        finally:
            await stop(task, *(s for s in (second,) if s is not None))

    asyncio.run(scenario())


def test_group_change_and_forced_reconnect(tmp_path):
    async def scenario():
        material = hub_material()
        server, port, hub = await start_fake_hub(material)
        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, [])
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            link.configure(["FED-CCCC", "FED-AAAA"])
            await wait_until(lambda: ["FED-AAAA", "FED-CCCC"] in hub.announced)
            await wait_until(lambda: link.connected)
            count = len(hub.subscriptions)
            link.configure(["FED-AAAA", "FED-CCCC"])
            await asyncio.sleep(0.5)
            assert len(hub.subscriptions) == count
            link.configure(["FED-AAAA", "FED-CCCC"], reconnect=True)
            await wait_until(lambda: len(hub.subscriptions) == count + 1)
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_untrusted_client_stays_disconnected(tmp_path):
    async def scenario():
        material = hub_material()
        server, port, hub = await start_fake_hub(material, trusted_client_ca=pki.generate_ca("obce CA"))
        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, [])
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await asyncio.sleep(2)
            assert not link.connected
            assert hub.subscriptions == []
            with pytest.raises(HubUnavailable):
                await link.send(event("x"))
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_health_check_is_periodic(tmp_path):
    async def scenario():
        material = hub_material()
        server, port, hub = await start_fake_hub(material)
        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, [],
                         health_interval=0.2)
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            before = hub.health_calls
            await asyncio.sleep(1.1)
            assert hub.health_calls - before >= 4
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_no_groups_means_no_connection(tmp_path):
    async def scenario():
        material = hub_material()
        server, port, hub = await start_fake_hub(material)
        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, [])
        task = asyncio.create_task(link.run())
        try:
            await asyncio.sleep(0.5)
            assert hub.subscriptions == []
            link.configure(["FED-AAAA"])
            await wait_until(lambda: link.connected)
            link.configure([])
            await wait_until(lambda: not link.connected)
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_oversized_incoming_event_is_refused_even_when_compressed(tmp_path):
    """Limit odbioru dziala po rozpakowaniu: 2 MiB zer po gzip to kilka KiB."""
    async def scenario():
        material = hub_material()
        server, port, hub = await start_fake_hub(material, compression=grpc.Compression.Gzip)
        received, states = [], []
        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, received,
                         on_state=states.append)
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            big = event("big")
            big.event.other = "0" * (2 * MAX_RECEIVE_BYTES)
            assert len(big.SerializeToString()) > MAX_RECEIVE_BYTES
            await hub.to_client.put(big)
            await wait_until(lambda: states[-1] is False)
            await wait_until(lambda: link.connected, timeout=15)
            await wait_until(lambda: len(hub.subscriptions) >= 2)
            await hub.to_client.put(event("small"))
            await wait_until(lambda: [e.event.uid for e in received] == ["small"])
            assert not task.done()
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_receive_limit_leaves_room_for_largest_event():
    from ots_federation_daemon.convert import MAX_EVENT_BYTES
    assert MAX_RECEIVE_BYTES == 1024 * 1024
    assert MAX_RECEIVE_BYTES >= 2 * MAX_EVENT_BYTES


def test_raising_on_state_does_not_break_cleanup(tmp_path, monkeypatch):
    """Wyjatek z on_state nie moze zatrzymac sprzatania sesji ani run()."""
    async def stalled_pump(queue, stop):
        # Strumien wysylkowy nigdy nie bierze zdarzen - send() czeka na koniec sesji.
        await stop.wait()
        return
        yield

    monkeypatch.setattr(HubLink, "_pump", staticmethod(stalled_pump))

    def on_state(connected):
        raise RuntimeError("zepsuty callback")

    async def scenario():
        material = hub_material()
        server, port, _ = await start_fake_hub(material)
        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, [],
                         on_state=on_state)
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        baseline = {asyncio.current_task(), task}
        second = None
        try:
            await wait_until(lambda: link.connected)
            pending = asyncio.create_task(link.send(event("pending")))
            await asyncio.sleep(0.2)
            assert not pending.done()
            await server.stop(0)
            await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 3)
            assert isinstance(pending.exception(), HubUnavailable)
            await wait_until(lambda: not link.connected)
            await wait_until(lambda: asyncio.all_tasks() <= baseline, timeout=3)
            second, _, _ = await start_fake_hub(material, port=port)
            await wait_until(lambda: link.connected, timeout=15)
        finally:
            await stop(task, *(s for s in (second,) if s is not None))

    asyncio.run(scenario())


class SpyBackoff(Backoff):
    def __init__(self) -> None:
        super().__init__((0.1,))
        self.resets = 0

    def reset(self) -> None:
        self.resets += 1
        super().reset()


def run_session_and_drop(tmp_path, hold: float, **kwargs) -> int:
    async def scenario():
        material = hub_material()
        server, port, _ = await start_fake_hub(material)
        spy = SpyBackoff()
        link = HubLink(address=f"127.0.0.1:{port}", server_name=HUB_NAME, env="alfa",
                       tls_dir=write_sidecar_tls(tmp_path / "tls", material),
                       on_event=lambda ev: asyncio.sleep(0), backoff=spy, **kwargs)
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            await asyncio.sleep(hold)
            await server.stop(0)
            await wait_until(lambda: not link.connected)
            await asyncio.sleep(0.2)
            return spy.resets
        finally:
            await stop(task)

    return asyncio.run(scenario())


def test_backoff_not_reset_by_short_session(tmp_path):
    from ots_federation_daemon.hub_link import STABLE_SESSION_S
    assert STABLE_SESSION_S == 30.0
    assert run_session_and_drop(tmp_path, 0.1) == 0


def test_backoff_reset_after_stable_session(tmp_path):
    assert run_session_and_drop(tmp_path, 0.6, stable_after=0.3) == 1


def test_default_backoff_caps_at_fifteen_seconds(tmp_path):
    # Partner wraca do huba najpozniej po 15 s - mniej niz FLUSH_HOLD_S (30 s) w sidecar.py.
    link = HubLink(address="127.0.0.1:1", server_name=HUB_NAME, env="alfa", tls_dir=tmp_path,
                   on_event=lambda ev: asyncio.sleep(0))
    assert [link._backoff.next() for _ in range(7)] == [1, 2, 4, 8, 15, 15, 15]


def test_pump_ends_when_session_stops_while_waiting_for_event():
    """Generator zadan gRPC konczy sie sam po stop - nie wisi w queue.get().

    Wiszacy generator zostawial w grpc.aio zadanie _consume_request_iterator,
    ktore przy sprzataniu GC dawalo 'Task was destroyed but it is pending'
    i 'aclose(): asynchronous generator is already running'.
    """
    async def scenario():
        queue, stop = asyncio.Queue(), asyncio.Event()
        pump = HubLink._pump(queue, stop)
        pending = asyncio.ensure_future(pump.__anext__())
        await asyncio.sleep(0.05)
        assert not pending.done()
        stop.set()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 1)

    asyncio.run(scenario())


def test_pump_fails_event_taken_after_stop():
    async def scenario():
        queue, stop = asyncio.Queue(), asyncio.Event()
        pump = HubLink._pump(queue, stop)
        future = asyncio.get_running_loop().create_future()
        pending = asyncio.ensure_future(pump.__anext__())
        await asyncio.sleep(0)
        stop.set()
        await queue.put((event("late"), future))
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 1)
        # zdarzenie nie wyszlo - wywolujacy musi oddac je do kolejki RabbitMQ
        if future.done():
            with pytest.raises(HubUnavailable):
                future.result()
        else:
            assert queue.qsize() == 1

    asyncio.run(scenario())


def rol(program="create mission\n{\"type\":\"MissionMetadata\",\"name\":\"op-1\"};"):
    return fig_pb2.ROL(program=program, federateGroups=["FED-AAAA"])


def test_rol_streams_open_with_event_streams_and_exchange_programs(tmp_path):
    async def scenario():
        material = hub_material()
        server, port, hub = await start_fake_hub(material)
        received, received_rol = [], []

        async def on_rol(program):
            received_rol.append(program)

        link = make_link(write_sidecar_tls(tmp_path / "tls", material), port, received, on_rol=on_rol)
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            await link.send_rol(rol())
            await wait_until(lambda: [r.program for r in hub.received_rol] == [rol().program])
            await hub.to_client_rol.put(rol("delete mission\n{\"type\":\"MissionMetadata\",\"name\":\"op-1\"};"))
            await wait_until(lambda: len(received_rol) == 1)
            assert received_rol[0].program.startswith("delete mission")
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_send_rol_without_hub_raises_hub_unavailable(tmp_path):
    link = make_link(tmp_path / "tls", 1, [])
    with pytest.raises(HubUnavailable):
        asyncio.run(link.send_rol(rol()))


def direct_link(port, material, received, **kwargs):
    async def on_event(ev):
        received.append(ev)

    tls = TlsFiles(root_ca=material.hub_ca.cert_pem.encode(),
                   cert_chain=(material.client.cert_pem + material.client_ca.cert_pem).encode(),
                   key=material.client.key_pem.encode())
    return HubLink(address=f"127.0.0.1:{port}", server_name=kwargs.pop("server_name", ""),
                   env="alfa", tls=tls, kind="outbound", on_event=on_event,
                   backoff=Backoff((0.1,)), **kwargs)


def test_direct_link_uses_explicit_tls_files():
    async def scenario():
        material = hub_material()
        server, port, hub = await start_fake_hub(material)
        received = []
        link = direct_link(port, material, received, server_name=HUB_NAME)
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            assert link.kind == "outbound"
            await link.send(event("out-1"))
            await wait_until(lambda: [e.event.uid for e in hub.received] == ["out-1"])
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_connected_log_names_partner_for_direct_link_and_hub_for_hub(tmp_path, caplog):
    async def connect(link, server):
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
        finally:
            await stop(task, server)

    async def scenario():
        material = hub_material()
        server, port, _ = await start_fake_hub(material)
        await connect(direct_link(port, material, [], server_name=HUB_NAME), server)
        server, port, _ = await start_fake_hub(material)
        await connect(make_link(write_sidecar_tls(tmp_path / "tls", material), port, []), server)

    with caplog.at_level("INFO", logger="ots_federation_daemon.hub_link"):
        asyncio.run(scenario())
    lines = [r.getMessage() for r in caplog.records if "FED-AAAA" in r.getMessage()]
    assert lines[0].startswith("Connected to partner 127.0.0.1:")
    assert "hub" not in lines[0]
    assert lines[1].startswith("Polaczono z hubem 127.0.0.1:")


def test_direct_link_discovers_name_when_empty():
    async def scenario():
        material = peer_material()
        server, port, _ = await start_fake_hub(material)
        link = direct_link(port, material, [])
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            assert link.status()["server_name"] == "peer.example"
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_direct_link_announces_group_and_labels():
    async def scenario():
        material = peer_material()
        server, port, hub = await start_fake_hub(material)
        link = direct_link(port, material, [])
        group, labels = "FED-AAAA", ["ALPHA", "LABEL-1"]  # ALPHA sorts before the group
        link.configure([group, *labels])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: hub.announced)
            assert set(hub.announced[0]) == {group, *labels}
            assert len(hub.announced[0]) == 3
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_direct_link_discovery_failure_is_recorded_and_retried():
    async def scenario():
        material = peer_material()
        server, port, _ = await start_fake_hub(material)
        link = direct_link(port, material, [])
        link._tls = TlsFiles(root_ca=pki.generate_ca("other CA").cert_pem.encode(),
                             cert_chain=link._tls.cert_chain, key=link._tls.key)
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.status()["last_error"])
            assert "untrusted" in link.status()["last_error"]
            first_at = link.status()["last_error_at"]
            await wait_until(lambda: link.status()["last_error_at"] != first_at)
            assert not task.done() and not link.connected
        finally:
            await stop(task, server)

    asyncio.run(scenario())


def test_error_log_names_partner_for_direct_link(caplog):
    from tests.daemon.fake_ots import free_port

    async def scenario():
        link = direct_link(free_port(), hub_material(), [], server_name=HUB_NAME)
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: any("127.0.0.1" in r.getMessage() for r in caplog.records
                                         if r.levelname == "WARNING"))
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    with caplog.at_level("WARNING", logger="ots_federation_daemon.hub_link"):
        asyncio.run(scenario())
    lines = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert lines and all(line.startswith("Connection to partner 127.0.0.1:") for line in lines), lines
    assert not any("hub" in line for line in lines)
