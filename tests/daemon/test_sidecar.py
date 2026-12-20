import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from aio_pika import ExchangeType

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon import main as sidecar_main
from ots_federation_daemon.config import DirectPeer, GroupIdentity, Snapshot
from ots_federation_daemon.federations import FederationEntry, Scope
from ots_federation_daemon.hub_link import HubUnavailable
from ots_federation_daemon.links import LinkUnavailable
from ots_federation_daemon.metrics import Metrics
from ots_federation_daemon.missions import MissionRecord
from ots_federation_daemon.rabbit import QUEUE_ARGUMENTS
from ots_federation_daemon.sidecar import Settings, SettingsError, Sidecar
from tests.daemon.fake_hub import start_fake_hub, wait_until
from tests.daemon.fake_ots import FakeOts, free_port
from tests.daemon.test_router import mission_object
from tests.daemon.tls_material import HUB_NAME, hub_material, ots_material, write_identity, write_sidecar_tls

POSITION = (Path(__file__).parent / "data" / "cot" / "position.xml").read_text()


class FakeHub:
    kind = "hub"

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.configured = []
        self.connected = False
        self.sent = []
        self.error = None

    def configure(self, groups, *, reconnect=False):
        self.configured.append((list(groups), reconnect))

    async def send(self, event):
        if self.error is not None:
            raise self.error
        self.sent.append(event)

    async def run(self):
        await asyncio.Event().wait()


class FakeSocket:
    def __init__(self, group, username, identity, *, port, on_drop):
        self.group, self.username, self.port = group, username, port
        self.submitted = []

    def submit(self, cot):
        self.submitted.append(cot)

    async def run(self):
        await asyncio.Event().wait()


class FakeQueue:
    def __init__(self, name, arguments):
        self.name, self.arguments = name, arguments
        self.bindings = set()
        self.consumer = None
        self.deleted = False

    async def bind(self, exchange, routing_key=None):
        self.bindings.add((exchange.name, routing_key))

    async def unbind(self, exchange, routing_key=None):
        self.bindings.discard((exchange.name, routing_key))

    async def consume(self, callback):
        await asyncio.sleep(0)  # jak prawdziwe RPC: oddaje sterowanie w trakcie
        self.consumer = callback
        return f"tag-{self.name}"

    async def cancel(self, tag):
        self.consumer = None

    async def declare(self):
        return SimpleNamespace(message_count=7)

    async def delete(self, *, if_unused=True, if_empty=True):
        raise AssertionError("usuwanie kolejki musi isc przez kanal (RobustChannel.queue_delete)")


class FakeChannel:
    def __init__(self):
        self.queues, self.exchanges, self.prefetch = {}, {}, None
        self.declared = []
        self.deleted = []

    async def set_qos(self, prefetch_count):
        self.prefetch = prefetch_count

    async def declare_exchange(self, name, type, *, durable):
        exchange = SimpleNamespace(name=name, type=type, durable=durable)
        self.exchanges[name] = exchange
        return exchange

    async def declare_queue(self, name, *, durable, arguments):
        assert durable
        self.declared.append(name)
        await asyncio.sleep(0)  # jak prawdziwe RPC: oddaje sterowanie w trakcie
        return self.queues.setdefault(name, FakeQueue(name, arguments))

    async def queue_delete(self, queue_name, *, if_unused=False, if_empty=False):
        assert (if_unused, if_empty) == (False, False)
        self.deleted.append(queue_name)
        self.queues[queue_name].deleted = True


class FakeConnection:
    def __init__(self):
        self.channel_object = FakeChannel()
        self.kwargs = None

    async def channel(self):
        return self.channel_object

    async def close(self):
        pass


class FakeMessage:
    def __init__(self, body, exchange="groups", routing_key="x.OUT"):
        self.body, self.exchange, self.routing_key = body, exchange, routing_key
        self.acked, self.nacked = False, None

    async def ack(self):
        self.acked = True

    async def nack(self, requeue=True):
        self.nacked = requeue


def settings(tmp_path, **overrides):
    values = dict(env="alfa", hub_address="hub:9102", hub_server_name="fedhub.test",
                  cot_ssl_port=30012, rabbit_host="rabbit", rabbit_user="ots",
                  rabbit_password="tajne", config_dir=tmp_path / "config",
                  tls_dir=tmp_path / "tls", users_dir=tmp_path / "users")
    return Settings(**{**values, **overrides})


def make(tmp_path):
    connection = FakeConnection()

    async def connect(**kwargs):
        connection.kwargs = kwargs
        return connection

    sidecar = Sidecar(settings(tmp_path), Metrics(), hub_factory=FakeHub,
                      socket_factory=FakeSocket, connect_rabbit=connect)
    return sidecar, connection.channel_object, connection


def snapshot(tmp_path, active=("FED-AAAA",), missing=(), tls="t1", scope=Scope(groups=("x",))):
    entries = tuple(FederationEntry(g, g.lower(), "nts", scope) for g in (*active, *missing))
    identities = {g: GroupIdentity(tmp_path / f"{g}.pem", tmp_path / f"{g}.key", tmp_path / "ca.pem")
                  for g in active}
    return Snapshot(entries, identities, tls)


def value(sidecar, name, **labels):
    return sidecar._metrics.registry.get_sample_value(name, labels)


def local_body():
    return json.dumps({"uid": "ANDROID-alfa000000000001", "cot": POSITION}).encode()


def test_apply_starts_socket_and_configures_hub(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, missing=("FED-BBBB",)))
        socket = sidecar.sockets["FED-AAAA"]
        assert (socket.username, socket.port) == ("fed_FED_AAAA", 30012)
        assert "FED-BBBB" not in sidecar.sockets
        assert sidecar.hub.configured[-1] == (["FED-AAAA"], False)
        assert value(sidecar, "fed_sidecar_group_ready", group="FED-AAAA") == 1
        assert value(sidecar, "fed_sidecar_group_ready", group="FED-BBBB") == 0

    asyncio.run(scenario())


def test_direct_group_is_not_announced_to_hub(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        entries = (FederationEntry("FED-AAAA", "a", "nts", Scope(groups=("x",)), partner_groups=("alias_a",)),
                   FederationEntry("FED-BBBB", "b", "nts", Scope(groups=("x",)), partner_groups=("alias_b",),
                                   link="direct", direction="inbound"))
        identities = {g: GroupIdentity(tmp_path / f"{g}.pem", tmp_path / f"{g}.key", tmp_path / "ca.pem")
                      for g in ("FED-AAAA", "FED-BBBB")}
        direct = {"FED-BBBB": DirectPeer(entries[1], b"pem")}
        await sidecar.apply(Snapshot(entries, identities, "t1", direct))
        assert sidecar.hub.configured[-1] == (["FED-AAAA", "alias_a"], False)

    asyncio.run(scenario())


def test_rabbit_queue_has_limits_binding_and_prefetch(tmp_path):
    async def scenario():
        sidecar, channel, connection = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, scope=Scope(groups=("zwiad",))))
        await sidecar.open_rabbit()
        assert connection.kwargs == {"host": "rabbit", "login": "ots", "password": "tajne"}
        queue = channel.queues["fed.FED-AAAA"]
        assert queue.arguments == QUEUE_ARGUMENTS == {
            "x-max-length": 1000, "x-overflow": "drop-head", "x-message-ttl": 600000}
        assert queue.bindings == {("groups", "zwiad.OUT")}
        assert channel.prefetch == 100
        assert (channel.exchanges["groups"].type, channel.exchanges["groups"].durable) == (ExchangeType.TOPIC, True)
        assert (channel.exchanges["dms"].type, channel.exchanges["dms"].durable) == (ExchangeType.DIRECT, True)

    asyncio.run(scenario())


def test_consumers_follow_hub_state(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        queue = channel.queues["fed.FED-AAAA"]
        await sidecar.sync_consumers()
        assert queue.consumer is None
        sidecar.hub.connected = True
        await sidecar.sync_consumers()
        assert queue.consumer is not None
        assert value(sidecar, "fed_sidecar_hub_connected") == 1

    asyncio.run(scenario())


def test_removed_group_closes_socket_and_deletes_queue(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA", "FED-BBBB")))
        await sidecar.open_rabbit()
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA",)))
        assert channel.queues["fed.FED-BBBB"].deleted
        assert not channel.queues["fed.FED-AAAA"].deleted
        assert set(sidecar.sockets) == {"FED-AAAA"}
        assert value(sidecar, "fed_sidecar_group_ready", group="FED-BBBB") is None
        assert sidecar.hub.configured[-1] == (["FED-AAAA"], False)

    asyncio.run(scenario())


def test_certificate_change_forces_hub_reconnect(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, tls="t1"))
        await sidecar.apply(snapshot(tmp_path, tls="t2"))
        assert sidecar.hub.configured[-1] == (["FED-AAAA"], True)

    asyncio.run(scenario())


def test_outgoing_is_sent_and_acked(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        message = FakeMessage(local_body())
        await sidecar.on_outgoing("FED-AAAA", message)
        assert message.acked and len(sidecar.hub.sent) == 1

    asyncio.run(scenario())


def test_outgoing_hub_unavailable_requeues_and_pauses(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        sidecar.hub.connected = True
        await sidecar.sync_consumers()
        sidecar.hub.error = HubUnavailable("restart serwera v2")
        message = FakeMessage(local_body())
        await sidecar.on_outgoing("FED-AAAA", message)
        assert message.nacked is True and not message.acked
        assert channel.queues["fed.FED-AAAA"].consumer is None

    asyncio.run(scenario())


def test_bad_outgoing_message_is_acked_and_counted(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        message = FakeMessage(b"nie json")
        await sidecar.on_outgoing("FED-AAAA", message)
        assert message.acked
        assert value(sidecar, "fed_sidecar_dropped_total", group="FED-AAAA", reason="convert") == 1

    asyncio.run(scenario())


def test_incoming_position_reaches_socket_and_binds_dms_on_queue(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        await sidecar.router.handle_incoming(fig_pb2.FederatedEvent(
            event=fig_pb2.GeoEvent(uid="R-BRAVO", type="a-f-G-U-C", coordSource="m-g",
                                   other='<detail><contact callsign="BRAVO"/><takv/></detail>'),
            federateGroups=["FED-AAAA"]))
        assert len(sidecar.sockets["FED-AAAA"].submitted) == 1
        assert {("dms", "R-BRAVO"), ("dms", "BRAVO")} <= channel.queues["fed.FED-AAAA"].bindings

    asyncio.run(scenario())


def test_queue_depth_metric(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        await sidecar.update_queue_depths()
        assert value(sidecar, "fed_sidecar_outgoing_queue_depth", group="FED-AAAA") == 7

    asyncio.run(scenario())


ENV = {"FED_ENV_NAME": "alfa", "FED_HUB_SERVER_NAME": "fedhub.example.org",
       "FED_OTS_COT_SSL_PORT": "30012", "OTS_RABBITMQ_SERVER_ADDRESS": "alfa-rabbitmq",
       "OTS_RABBITMQ_USERNAME": "ots", "OTS_RABBITMQ_PASSWORD": "tajne",
       "FED_HUB_ADDRESS": "hub.example:9102"}


def test_settings_from_environment():
    settings = Settings.from_env(ENV)
    assert (settings.env, settings.hub_address, settings.cot_ssl_port) == ("alfa", "hub.example:9102", 30012)
    assert "tajne" not in repr(settings)
    assert Settings.from_env({**ENV, "FED_HUB_ADDRESS": "inny:9102"}).hub_address == "inny:9102"
    assert (settings.config_dir, settings.tls_dir, settings.users_dir) == (Path("/config"), Path("/tls"), Path("/users"))
    assert settings.ots_admin_username == "administrator"


def test_settings_directories_and_admin_username_from_environment():
    settings = Settings.from_env({**ENV, "FED_CONFIG_DIR": "/a", "FED_TLS_DIR": "/b",
                                  "FED_USERS_DIR": "/c", "FED_OTS_ADMIN_USERNAME": "admin2"})
    assert (settings.config_dir, settings.tls_dir, settings.users_dir) == (Path("/a"), Path("/b"), Path("/c"))
    assert settings.ots_admin_username == "admin2"


def test_settings_without_hub_is_valid():
    environ = {k: v for k, v in ENV.items() if k not in ("FED_HUB_ADDRESS", "FED_HUB_SERVER_NAME")}
    settings = Settings.from_env(environ)
    assert (settings.hub_address, settings.hub_server_name) == ("", "")
    assert Settings.from_env({**environ, "FED_HUB_ADDRESS": " ", "FED_HUB_SERVER_NAME": ""}).hub_address == ""


def test_settings_hub_address_without_name_fails():
    environ = {k: v for k, v in ENV.items() if k != "FED_HUB_SERVER_NAME"}
    with pytest.raises(SettingsError):
        Settings.from_env(environ)


def test_settings_server_port():
    assert Settings.from_env(ENV).server_port == 0
    assert Settings.from_env(ENV).server_bind == "0.0.0.0"
    assert Settings.from_env({**ENV, "FED_SERVER_PORT": ""}).server_port == 0
    settings = Settings.from_env({**ENV, "FED_SERVER_PORT": "9103", "FED_SERVER_BIND": "127.0.0.1"})
    assert (settings.server_port, settings.server_bind) == (9103, "127.0.0.1")
    for bad in ("abc", "70000", "-1"):
        with pytest.raises(SettingsError):
            Settings.from_env({**ENV, "FED_SERVER_PORT": bad})


def test_sidecar_without_hub_has_no_hub_link(tmp_path):
    sidecar = Sidecar(settings(tmp_path, hub_address="", hub_server_name=""), Metrics(),
                      hub_factory=FakeHub, socket_factory=FakeSocket)
    assert sidecar.hub is None
    status = sidecar.status()
    assert status["hub"]["connected"] is False
    with pytest.raises(LinkUnavailable):
        asyncio.run(sidecar.links.send("FED-AAAA", object()))


@pytest.mark.parametrize("broken", [{"FED_ENV_NAME": ""}, {"FED_OTS_COT_SSL_PORT": "abc"}])
def test_settings_errors(broken):
    with pytest.raises(SettingsError):
        Settings.from_env({**ENV, **broken})


def test_run_wires_config_hub_ots_socket_and_queue(tmp_path):
    """Calosc bez klastra: prawdziwy HubLink i TechSocket, atrapy huba, OTS i RabbitMQ."""
    async def scenario():
        material = hub_material()
        server, hub_port, hub = await start_fake_hub(material)
        ots_port = free_port()
        ots = FakeOts(ots_material("fed_FED_AAAA"))
        await ots.start(ots_port)
        write_sidecar_tls(tmp_path / "tls", material)
        write_identity(tmp_path / "users", ots_material("fed_FED_AAAA"), "FED-AAAA")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "federations.json").write_text(json.dumps(
            {"version": 1, "federations": [{"group": "FED-AAAA", "federation": "fed-aaaa", "partner": "nts",
                                          "scope": {"all": True}}]}))
        connection = FakeConnection()

        async def connect(**kwargs):
            return connection

        settings = Settings(env="alfa", hub_address=f"127.0.0.1:{hub_port}",
                            hub_server_name=HUB_NAME, cot_ssl_port=ots_port, rabbit_host="rabbit",
                            rabbit_user="ots", rabbit_password="x", config_dir=tmp_path / "config",
                            tls_dir=tmp_path / "tls", users_dir=tmp_path / "users", poll_seconds=0.2)
        metrics = Metrics()
        # flush_hold=0: tu sprawdzamy okablowanie, wstrzymanie po polaczeniu ma osobne testy
        sidecar = Sidecar(settings, metrics, connect_rabbit=connect, flush_hold=0)
        stop = asyncio.Event()
        task = asyncio.create_task(sidecar.run(stop))
        try:
            await wait_until(lambda: sidecar.hub.connected, timeout=15)
            await wait_until(lambda: ots.connections and ots.events(), timeout=15)
            assert ots.events()[0].get("uid") == "fed_FED_AAAA"
            queue = connection.channel_object.queues["fed.FED-AAAA"]
            await wait_until(lambda: queue.consumer is not None)
            message = FakeMessage(local_body())
            await queue.consumer(message)
            assert message.acked
            await wait_until(lambda: len(hub.received) == 1)
            await hub.to_client.put(fig_pb2.FederatedEvent(
                event=fig_pb2.GeoEvent(uid="R-BRAVO", type="a-f-G-U-C", coordSource="m-g",
                                       other='<detail><contact callsign="BRAVO"/><takv/></detail>'),
                federateGroups=["FED-AAAA"]))
            await wait_until(lambda: any(e.get("uid") == "R-BRAVO" for e in ots.events()))
            assert metrics.registry.get_sample_value("fed_sidecar_hub_connected") == 1
        finally:
            stop.set()
            await asyncio.wait_for(task, 10)
            await server.stop(0)
            await ots.stop()

    asyncio.run(scenario())


def test_main_waits_idle_on_bad_settings_instead_of_exiting():
    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(sidecar_main.run({}, stop, metrics_port=0))
        await asyncio.sleep(0.2)
        assert not task.done()
        stop.set()
        await asyncio.wait_for(task, 2)

    asyncio.run(scenario())


def test_hub_unavailable_holds_consumer_until_hub_reconnects(tmp_path):
    """Limit czasu wysylki przy hubie 'polaczonym' nie moze krecic kolejka w kolko."""
    async def scenario():
        sidecar, channel, clock = make_with_clock(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        sidecar.hub.connected = True
        await sidecar.sync_consumers()
        sidecar.hub.error = HubUnavailable("hub nie przyjal zdarzenia w limicie czasu")
        await sidecar.on_outgoing("FED-AAAA", FakeMessage(local_body()))
        queue = channel.queues["fed.FED-AAAA"]
        await sidecar.sync_consumers()
        assert queue.consumer is None
        sidecar.hub.error = None
        sidecar._on_hub_state(True)
        # ponowne polaczenie zastepuje wstrzymanie po HubUnavailable wstrzymaniem FLUSH_HOLD_S
        clock.now += 30.1
        await sidecar.sync_consumers()
        assert queue.consumer is not None

    asyncio.run(scenario())


def test_configured_group_without_identity_keeps_metric_label(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, missing=("FED-BBBB",)))
        sidecar._metrics.drop("FED-BBBB", "group")
        assert value(sidecar, "fed_sidecar_dropped_total", group="FED-BBBB", reason="group") == 1

    asyncio.run(scenario())


def test_queue_is_deleted_through_robust_channel(tmp_path):
    """Queue.delete omija RobustChannel.queue_delete, a wtedy po reconnect kolejka wraca."""
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA", "FED-BBBB")))
        await sidecar.open_rabbit()
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA",)))
        assert channel.deleted == ["fed.FED-BBBB"]

    asyncio.run(scenario())


def test_group_without_identity_keeps_queue_and_zeroes_depth(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA", "FED-BBBB")))
        await sidecar.open_rabbit()
        sidecar.hub.connected = True
        await sidecar.sync_consumers()
        await sidecar.update_queue_depths()
        assert value(sidecar, "fed_sidecar_outgoing_queue_depth", group="FED-BBBB") == 7
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA",), missing=("FED-BBBB",)))
        queue = channel.queues["fed.FED-BBBB"]
        assert not queue.deleted and channel.deleted == []
        assert queue.consumer is None
        assert "FED-BBBB" not in sidecar.pipes and "FED-BBBB" not in sidecar.sockets
        assert value(sidecar, "fed_sidecar_outgoing_queue_depth", group="FED-BBBB") == 0
        assert value(sidecar, "fed_sidecar_group_ready", group="FED-BBBB") == 0
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA",)))
        assert channel.deleted == ["fed.FED-BBBB"]
        assert value(sidecar, "fed_sidecar_outgoing_queue_depth", group="FED-BBBB") is None
        assert value(sidecar, "fed_sidecar_group_ready", group="FED-BBBB") is None

    asyncio.run(scenario())


def test_concurrent_pipe_opening_opens_each_queue_once(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await asyncio.gather(sidecar.open_rabbit(), sidecar.tick(), sidecar.tick())
        assert channel.declared.count("fed.FED-AAAA") == 1
        sidecar.hub.connected = True
        await sidecar.sync_consumers()
        sidecar.hub.connected = False
        await sidecar.sync_consumers()
        assert channel.queues["fed.FED-AAAA"].consumer is None

    asyncio.run(scenario())


def test_pause_during_resume_takes_effect(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        pipe = sidecar.pipes["FED-AAAA"]
        await asyncio.gather(pipe.resume(), pipe.pause())
        assert not pipe.consuming
        assert channel.queues["fed.FED-AAAA"].consumer is None

    asyncio.run(scenario())


def test_sync_consumers_does_not_resume_pipe_closed_meanwhile(tmp_path):
    """apply zamyka rure grupy, gdy sync_consumers czeka na resume poprzedniej."""
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA", "FED-BBBB")))
        await sidecar.open_rabbit()
        sidecar.hub.connected = True
        queue_a = channel.queues["fed.FED-AAAA"]
        gate = asyncio.Event()
        plain_consume = queue_a.consume

        async def gated_consume(callback):
            await gate.wait()
            return await plain_consume(callback)

        queue_a.consume = gated_consume
        sync = asyncio.create_task(sidecar.sync_consumers())
        await asyncio.sleep(0)  # sync_consumers czeka w resume() grupy FED-AAAA
        await sidecar.apply(snapshot(tmp_path, active=("FED-AAAA",), missing=("FED-BBBB",)))
        gate.set()
        await sync
        assert queue_a.consumer is not None
        assert channel.queues["fed.FED-BBBB"].consumer is None

    asyncio.run(scenario())


def test_closed_pipe_never_resumes(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        pipe = sidecar.pipes["FED-AAAA"]
        await pipe.close(delete=False)
        await pipe.resume()
        assert not pipe.consuming and channel.queues["fed.FED-AAAA"].consumer is None

    asyncio.run(scenario())


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_with_clock(tmp_path):
    clock = FakeClock()
    connection = FakeConnection()

    async def connect(**kwargs):
        return connection

    sidecar = Sidecar(settings(tmp_path), Metrics(), hub_factory=FakeHub,
                      socket_factory=FakeSocket, connect_rabbit=connect, clock=clock)
    return sidecar, connection.channel_object, clock


def test_flush_hold_keeps_consumer_paused_after_hub_connect(tmp_path):
    """Po polaczeniu z hubem kolejka czeka FLUSH_HOLD_S, az partner tez wroci do huba."""
    from ots_federation_daemon.sidecar import FLUSH_HOLD_S
    assert FLUSH_HOLD_S == 30.0

    async def scenario():
        sidecar, channel, clock = make_with_clock(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        queue = channel.queues["fed.FED-AAAA"]
        sidecar.hub.connected = True
        sidecar._on_hub_state(True)
        await sidecar.sync_consumers()
        assert queue.consumer is None
        clock.now += 29.9
        await sidecar.sync_consumers()
        assert queue.consumer is None
        clock.now += 0.2
        await sidecar.sync_consumers()
        assert queue.consumer is not None

    asyncio.run(scenario())


def test_disconnect_during_flush_hold_restarts_it(tmp_path):
    async def scenario():
        sidecar, channel, clock = make_with_clock(tmp_path)
        await sidecar.apply(snapshot(tmp_path))
        await sidecar.open_rabbit()
        queue = channel.queues["fed.FED-AAAA"]
        sidecar.hub.connected = True
        sidecar._on_hub_state(True)
        clock.now += 15
        sidecar.hub.connected = False
        sidecar._on_hub_state(False)
        await sidecar.sync_consumers()
        assert queue.consumer is None
        clock.now += 3
        sidecar.hub.connected = True
        sidecar._on_hub_state(True)
        clock.now += 20  # 38 s od pierwszego polaczenia, 20 s od ponownego
        await sidecar.sync_consumers()
        assert queue.consumer is None
        clock.now += 10.1
        await sidecar.sync_consumers()
        assert queue.consumer is not None

    asyncio.run(scenario())


def test_membership_is_learned_from_groups_exchange_not_from_dms(tmp_path):
    # R9: wymiana, z ktorej przyszla wiadomosc (message.exchange), decyduje o czlonkostwie.
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, scope=Scope(all=True)))
        await sidecar.router.handle_incoming(fig_pb2.FederatedEvent(
            event=fig_pb2.GeoEvent(uid="R-BRAVO", type="a-f-G-U-C", coordSource="m-g",
                                   other='<detail><contact callsign="BRAVO"/><takv/></detail>'),
            federateGroups=["FED-AAAA"]))
        directed = json.dumps({"uid": "ANDROID-alfa000000000001", "cot": POSITION.replace(
            "<detail>", '<detail><marti><dest callsign="BRAVO"/></marti>', 1)}).encode()
        await sidecar.on_outgoing("FED-AAAA", FakeMessage(directed, exchange="dms"))
        assert sidecar.hub.sent == []
        assert value(sidecar, "fed_sidecar_dropped_total", group="FED-AAAA", reason="membership") == 1
        await sidecar.on_outgoing("FED-AAAA", FakeMessage(local_body(), exchange="groups"))
        await sidecar.on_outgoing("FED-AAAA", FakeMessage(directed, exchange="dms"))
        assert len(sidecar.hub.sent) == 2

    asyncio.run(scenario())


# --- podprojekt 6, etap 1: misje ---

def federations_json(tmp_path, *entries):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "federations.json").write_text(json.dumps({"version": 1, "federations": [
        {"group": g, "federation": g.lower(), "partner": "nts", **({"scope": {"all": True}} if m else {})}
        for g, m in entries]}))


async def _ready(connection):
    return connection


def mission_sidecar(tmp_path, connection=None, **kwargs):
    connection = connection or FakeConnection()
    return Sidecar(settings(tmp_path), Metrics(), hub_factory=FakeHub, socket_factory=FakeSocket,
                   connect_rabbit=lambda **kw: _ready(connection), **kwargs), connection


def test_settings_read_mission_options_with_defaults():
    s = Settings.from_env(ENV)
    assert (s.ots_admin_password, s.marti_port, s.ots_api_port) == (None, 8443, 8081)
    s = Settings.from_env({**ENV, "FED_OTS_ADMIN_PASSWORD": "haslo-admina", "FED_OTS_MARTI_PORT": "9443",
                           "FED_OTS_API_PORT": "9081"})
    assert (s.ots_admin_password, s.marti_port, s.ots_api_port) == ("haslo-admina", 9443, 9081)
    assert "haslo-admina" not in repr(s)
    for name in ("FED_OTS_MARTI_PORT", "FED_OTS_API_PORT"):
        with pytest.raises(SettingsError):
            Settings.from_env({**ENV, name: "abc"})


def test_missing_admin_password_is_warned_and_password_never_logged(tmp_path, caplog):
    caplog.set_level("DEBUG")
    mission_sidecar(tmp_path)
    assert "FED_OTS_ADMIN_PASSWORD" in caplog.text
    caplog.clear()
    from dataclasses import replace
    Sidecar(replace(settings(tmp_path), ots_admin_password="haslo-admina"), Metrics(),
            hub_factory=FakeHub, socket_factory=FakeSocket)
    assert "FED_OTS_ADMIN_PASSWORD" not in caplog.text and "haslo-admina" not in caplog.text


def test_bridge_knows_groups_without_missions_flag(tmp_path):
    """Misja z tworca fed_ grupy z federations.json (nawet bez zakresu misji) to inna federacja, spoza listy - sierota."""
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True), ("FED-BBBB", False))
        material = ots_material()
        write_identity(tmp_path / "users", material, "FED-AAAA")
        write_identity(tmp_path / "users", material, "FED-BBBB")
        sidecar, _ = mission_sidecar(tmp_path)
        await sidecar.open_rabbit()
        await sidecar.tick()
        assert not sidecar.bridge._is_orphan({"creatorUid": "fed_FED_BBBB"})
        assert sidecar.bridge._is_foreign("FED-AAAA", {"creatorUid": "fed_FED_BBBB"})
        assert sidecar.bridge._is_orphan({"creatorUid": "fed_FED_ZZZZ"})

    asyncio.run(scenario())


def test_mission_queue_opens_only_for_groups_with_missions_flag(tmp_path):
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True), ("FED-BBBB", False))
        material = ots_material()
        write_identity(tmp_path / "users", material, "FED-AAAA")
        write_identity(tmp_path / "users", material, "FED-BBBB")
        sidecar, connection = mission_sidecar(tmp_path)
        await sidecar.open_rabbit()
        await sidecar.tick()
        channel = connection.channel_object
        assert "fed.FED-AAAA.missions" in channel.queues and "fed.FED-BBBB.missions" not in channel.queues
        assert channel.queues["fed.FED-AAAA.missions"].bindings == {("missions", "missions.#"), ("missions", "missions")}
        assert set(sidecar.mission_pipes) == {"FED-AAAA"}
        assert sidecar.router.active_groups == {"FED-AAAA", "FED-BBBB"}
        assert sidecar.bridge.enabled_groups == {"FED-AAAA"}
        # mission pipe idzie za stanem huba jak kolejka grupy
        sidecar.hub.connected = True
        await sidecar.sync_consumers()
        assert sidecar.mission_pipes["FED-AAAA"].consuming
        sidecar.hub.connected = False
        await sidecar.sync_consumers()
        assert not sidecar.mission_pipes["FED-AAAA"].consuming
        # glebokosc mierzymy tylko dla kolejek grup
        await sidecar.update_queue_depths()
        assert value(sidecar, "fed_sidecar_outgoing_queue_depth", group="FED-AAAA") == 7

    asyncio.run(scenario())


def test_failed_mission_queue_open_is_retried_on_next_tick(tmp_path, caplog):
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True))
        write_identity(tmp_path / "users", ots_material(), "FED-AAAA")
        sidecar, connection = mission_sidecar(tmp_path)
        channel = connection.channel_object
        original = channel.declare_queue

        async def failing(name, **kwargs):
            if name.endswith(".missions"):
                raise RuntimeError("kanal zamkniety")
            return await original(name, **kwargs)

        channel.declare_queue = failing
        await sidecar.open_rabbit()
        await sidecar.tick()
        assert sidecar.mission_pipes == {} and "fed.FED-AAAA" in channel.queues
        assert "Nie moge zalozyc kolejki misji grupy FED-AAAA" in caplog.text
        channel.declare_queue = original
        await sidecar.tick()
        assert set(sidecar.mission_pipes) == {"FED-AAAA"}

    asyncio.run(scenario())


def test_turning_missions_off_drops_queue_and_state(tmp_path):
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True), ("FED-BBBB", True))
        material = ots_material()
        write_identity(tmp_path / "users", material, "FED-AAAA")
        write_identity(tmp_path / "users", material, "FED-BBBB")
        sidecar, connection = mission_sidecar(tmp_path)
        await sidecar.open_rabbit()
        await sidecar.tick()
        assert set(sidecar.mission_pipes) == {"FED-AAAA", "FED-BBBB"}
        sidecar.bridge._groups["FED-AAAA"].records["op-1"] = MissionRecord(
            "op-1", "g", "A", "public", "", "token-1", False)
        configured_before = len(sidecar.hub.configured)
        federations_json(tmp_path, ("FED-AAAA", False), ("FED-BBBB", True))
        await sidecar.tick()
        assert set(sidecar.mission_pipes) == {"FED-BBBB"}
        assert connection.channel_object.deleted == ["fed.FED-AAAA.missions"]
        # kolejka etapu A zostaje, grupa dalej aktywna
        assert not connection.channel_object.queues["fed.FED-AAAA"].deleted
        assert sidecar.router.active_groups == {"FED-AAAA", "FED-BBBB"}
        assert sidecar.bridge.enabled_groups == {"FED-BBBB"}
        assert sidecar.bridge.known("FED-AAAA") == set()
        # strumienie ROL zostaja otwarte: hub bez ponownego polaczenia, z obiema grupami
        assert all(entry == (["FED-AAAA", "FED-BBBB"], False)
                   for entry in sidecar.hub.configured[configured_before:])
        on_rol = sidecar.hub.kwargs["on_rol"]
        await on_rol(fig_pb2.ROL(program='delete mission\n{"name":"op-1"};', federateGroups=["FED-AAAA"]))
        assert value(sidecar, "fed_sidecar_dropped_total", group="FED-AAAA", reason="missions_off") == 1
        # ponowne wlaczenie zaczyna od czystej pamieci (bez tokenow)
        federations_json(tmp_path, ("FED-AAAA", True), ("FED-BBBB", True))
        await sidecar.tick()
        assert set(sidecar.mission_pipes) == {"FED-AAAA", "FED-BBBB"}
        assert sidecar.bridge.known("FED-AAAA") == set()

    asyncio.run(scenario())


def test_group_losing_identity_drops_mission_queue(tmp_path):
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True))
        write_identity(tmp_path / "users", ots_material(), "FED-AAAA")
        sidecar, connection = mission_sidecar(tmp_path)
        await sidecar.open_rabbit()
        await sidecar.tick()
        (tmp_path / "users" / "FED-AAAA.pem").unlink()
        await sidecar.tick()
        assert sidecar.mission_pipes == {} and sidecar.bridge.enabled_groups == set()
        assert connection.channel_object.deleted == ["fed.FED-AAAA.missions"]

    asyncio.run(scenario())


def test_mission_message_goes_through_router_and_hub_unavailable_requeues(tmp_path):
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True))
        write_identity(tmp_path / "users", ots_material(), "FED-AAAA")
        sidecar, _ = mission_sidecar(tmp_path)
        await sidecar.open_rabbit()
        await sidecar.tick()
        sidecar.bridge._groups["FED-AAAA"].records["op-1"] = MissionRecord(
            "op-1", "g", "A", "public", "", None, False)
        body = json.dumps({"uid": "ANDROID-1", "cot": mission_object().decode()}).encode()
        ok = FakeMessage(body, exchange="missions")
        await sidecar.on_mission_message("FED-AAAA", ok)
        assert ok.acked and list(sidecar.hub.sent[-1].event.missionNames) == ["op-1"]
        sidecar.hub.connected = True
        await sidecar.sync_consumers()
        assert sidecar.mission_pipes["FED-AAAA"].consuming
        sidecar.hub.error = HubUnavailable("brak huba")
        message = FakeMessage(body, exchange="missions")
        await sidecar.on_mission_message("FED-AAAA", message)
        assert message.nacked is True and not message.acked
        assert not sidecar.mission_pipes["FED-AAAA"].consuming
        broken = FakeMessage(b"nie json", exchange="missions")
        await sidecar.on_mission_message("FED-AAAA", broken)
        assert broken.acked

    asyncio.run(scenario())


def test_rol_from_hub_reaches_bridge(tmp_path):
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True))
        write_identity(tmp_path / "users", ots_material(), "FED-AAAA")
        sidecar, _ = mission_sidecar(tmp_path)
        await sidecar.tick()
        seen = []

        async def spy(program):
            seen.append(program)
            return None

        sidecar.bridge.handle_rol = spy
        on_rol = sidecar.hub.kwargs["on_rol"]
        await on_rol(fig_pb2.ROL(program="delete mission\n{\"name\":\"x\"};", federateGroups=["FED-AAAA"]))
        assert len(seen) == 1

    asyncio.run(scenario())


def test_rol_handler_error_never_escapes(tmp_path, caplog):
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True))
        write_identity(tmp_path / "users", ots_material(), "FED-AAAA")
        sidecar, _ = mission_sidecar(tmp_path)
        await sidecar.tick()

        async def broken(program):
            raise RuntimeError("blad mostu")

        sidecar.bridge.handle_rol = broken
        await sidecar.hub.kwargs["on_rol"](fig_pb2.ROL(program="x", federateGroups=["FED-AAAA"]))
        assert value(sidecar, "fed_sidecar_dropped_total", group="-", reason="internal") == 1
        assert "blad mostu" in caplog.text

    asyncio.run(scenario())


def test_refresh_runs_every_refresh_interval(tmp_path):
    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True))
        write_identity(tmp_path / "users", ots_material(), "FED-AAAA")
        now = {"t": 0.0}
        sidecar, _ = mission_sidecar(tmp_path, clock=lambda: now["t"])
        calls = []

        async def refresh():
            calls.append(now["t"])

        sidecar.bridge.refresh = refresh
        # bez grup z misjami nie ma czego odswiezac
        await sidecar.refresh_missions()
        assert calls == []
        await sidecar.tick()
        await sidecar.refresh_missions()
        await sidecar.refresh_missions()
        now["t"] = 29.0
        await sidecar.refresh_missions()
        now["t"] = 31.0
        await sidecar.refresh_missions()
        assert calls == [0.0, 31.0]

    asyncio.run(scenario())


def test_refresh_loop_survives_errors_and_shutdown_leaves_no_tasks(tmp_path, monkeypatch, caplog):
    from ots_federation_daemon import sidecar as sidecar_module
    monkeypatch.setattr(sidecar_module, "REFRESH_S", 0.0)

    async def scenario():
        federations_json(tmp_path, ("FED-AAAA", True))
        write_identity(tmp_path / "users", ots_material(), "FED-AAAA")
        from dataclasses import replace
        connection = FakeConnection()
        sidecar = Sidecar(replace(settings(tmp_path), poll_seconds=0.02), Metrics(), hub_factory=FakeHub,
                          socket_factory=FakeSocket, connect_rabbit=lambda **kw: _ready(connection))
        calls = []

        async def refresh():
            calls.append(1)
            raise RuntimeError("lista misji padla")

        closed = []
        original_close = sidecar.bridge.close

        async def close():
            closed.append(set(sidecar.mission_pipes))
            await original_close()

        sidecar.bridge.refresh = refresh
        sidecar.bridge.close = close
        stop = asyncio.Event()
        task = asyncio.create_task(sidecar.run(stop))
        await wait_until(lambda: len(calls) >= 3, timeout=5)
        queue = connection.channel_object.queues["fed.FED-AAAA.missions"]
        stop.set()
        await asyncio.wait_for(task, 5)
        assert not task.exception()
        # przy zamykaniu kolejka misji zostaje (bez delete), most zamkniety po rurach
        # drugi close po zamknieciu huba (ROL z ostatniej chwili)
        assert not queue.deleted and closed and all(pipes == set() for pipes in closed)
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        assert others == []

    asyncio.run(scenario())
    assert "Odswiezenie listy misji nie powiodlo sie" in caplog.text


def test_settings_default_to_loopback_and_read_ots_hosts():
    s = Settings.from_env(ENV)
    assert (s.ots_cot_host, s.ots_marti_host, s.ots_api_host) == ("127.0.0.1",) * 3
    s = Settings.from_env({**ENV, "FED_OTS_COT_SSL_HOST": "ots-eud-ssl", "FED_OTS_MARTI_HOST": " panel ",
                           "FED_OTS_API_HOST": "ots"})
    assert (s.ots_cot_host, s.ots_marti_host, s.ots_api_host) == ("ots-eud-ssl", "panel", "ots")


def test_tech_socket_gets_host_only_outside_the_pod(tmp_path):
    from dataclasses import replace
    calls = []

    class RecordingSocket(FakeSocket):
        def __init__(self, *args, **kwargs):
            calls.append(dict(kwargs))
            kwargs.pop("host", None)
            super().__init__(*args, **kwargs)

    async def scenario(cfg):
        sidecar = Sidecar(cfg, Metrics(), hub_factory=FakeHub, socket_factory=RecordingSocket)
        sidecar._start_socket("FED-7K2Q", None)
        for _, task in sidecar._socket_entries.values():
            task.cancel()

    asyncio.run(scenario(settings(tmp_path)))
    asyncio.run(scenario(replace(settings(tmp_path), ots_cot_host="ots-eud-ssl")))
    assert "host" not in calls[0] and calls[1]["host"] == "ots-eud-ssl"


def test_new_snapshot_rebinds_scope_without_restart(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, scope=Scope()))
        await sidecar.open_rabbit()
        queue = channel.queues["fed.FED-AAAA"]
        assert queue.bindings == set()  # nowa federacja nic nie wysyla
        await sidecar.apply(snapshot(tmp_path, scope=Scope(groups=("a", "b"))))
        assert queue.bindings == {("groups", "a.OUT"), ("groups", "b.OUT")}
        await sidecar.apply(snapshot(tmp_path, scope=Scope(all=True)))
        assert queue.bindings == {("groups", "#.OUT")}
        assert channel.deleted == [] and not queue.deleted

    asyncio.run(scenario())


def test_failed_scope_change_is_retried_by_tick(tmp_path):
    async def scenario():
        sidecar, channel, _ = make(tmp_path)
        await sidecar.apply(snapshot(tmp_path, scope=Scope(all=True)))
        await sidecar.open_rabbit()
        queue = channel.queues["fed.FED-AAAA"]
        real, fail = queue.unbind, [True]

        async def flaky(exchange, routing_key=None):
            if fail:
                fail.pop()
                raise RuntimeError("rabbit down")
            await real(exchange, routing_key=routing_key)

        queue.unbind = flaky
        await sidecar.apply(snapshot(tmp_path, scope=Scope(groups=("a",))))
        assert ("groups", "#.OUT") in queue.bindings
        sidecar._watcher.poll = lambda: None  # konfiguracja bez zmian
        await sidecar.tick()
        assert queue.bindings == {("groups", "a.OUT")}

    asyncio.run(scenario())


def test_admin_password_from_file(tmp_path):
    secret = tmp_path / "daemon-admin.secret"
    secret.write_text("  tajne\n")
    env = {**ENV, "FED_OTS_ADMIN_PASSWORD_FILE": str(secret)}
    assert Settings.from_env(env).ots_admin_password == "tajne"
    assert Settings.from_env({**env, "FED_OTS_ADMIN_PASSWORD": "wprost"}).ots_admin_password == "wprost"
    secret.write_text("\n")
    with pytest.raises(SettingsError):
        Settings.from_env(env)
    with pytest.raises(SettingsError):
        Settings.from_env({**ENV, "FED_OTS_ADMIN_PASSWORD_FILE": str(tmp_path / "brak")})


def test_run_retries_settings_until_password_file_appears(tmp_path):
    from ots_federation_daemon import main as daemon_main

    secret = tmp_path / "secret"
    env = {**ENV, "FED_OTS_ADMIN_PASSWORD_FILE": str(secret)}
    started = []

    class FakeSidecar:
        def __init__(self, settings, metrics):
            started.append(settings)

        def status(self):
            return {}

        async def run(self, stop):
            return

    async def create_file_later():
        await asyncio.sleep(0.05)
        secret.write_text("pw\n")

    async def scenario():
        task = asyncio.create_task(create_file_later())
        await asyncio.wait_for(daemon_main.run({**env, "FED_DIAG_PORT": "0"}, metrics_port=0,
                                               sidecar_factory=FakeSidecar, settings_retry_seconds=0.01), 5)
        await task

    asyncio.run(scenario())
    assert started and started[0].ots_admin_password == "pw"


# --- stage 2: per-federation links ---

def mixed_snapshot(tmp_path, hub=("FED-AAAA", "FED-BBBB"), direct=("FED-DDDD",)):
    entries = tuple(FederationEntry(g, g.lower(), "nts", Scope(groups=("x",))) for g in hub) + tuple(
        FederationEntry(g, g.lower(), "nts", Scope(groups=("x",)), partner_groups=("p_" + g,),
                        link="direct", direction="inbound") for g in direct)
    identities = {e.group: GroupIdentity(tmp_path / f"{e.group}.pem", tmp_path / f"{e.group}.key",
                                         tmp_path / "ca.pem") for e in entries}
    peers = {e.group: DirectPeer(e, b"pem") for e in entries if e.link == "direct"}
    return Snapshot(entries, identities, "t1", peers)


class FakeDirectLink:
    kind = "outbound"

    def __init__(self):
        self.connected = False
        self.sent = []

    async def send(self, event):
        self.sent.append(event)

    async def send_rol(self, program):
        self.sent.append(program)

    def status(self):
        return {"address": "partner:9102"}


def test_hub_link_registered_for_hub_groups_only(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(mixed_snapshot(tmp_path))
        assert sidecar.links.get("FED-AAAA") is sidecar.hub
        assert sidecar.links.get("FED-BBBB") is sidecar.hub
        assert sidecar.links.get("FED-DDDD") is None
        await sidecar.apply(mixed_snapshot(tmp_path, hub=("FED-AAAA",)))
        assert sidecar.links.get("FED-BBBB") is None
        assert sidecar.router._direct_labels == {"FED-DDDD": ("p_FED-DDDD",)}
        assert sidecar.bridge.direct_labels == {"FED-DDDD": ("p_FED-DDDD",)}
        assert sidecar.bridge.hub_groups == {"FED-AAAA"}

    asyncio.run(scenario())


def test_hold_is_per_group(tmp_path):
    async def scenario():
        sidecar, channel, clock = make_with_clock(tmp_path)
        await sidecar.apply(mixed_snapshot(tmp_path))
        await sidecar.open_rabbit()
        sidecar.hub.connected = True
        await sidecar.sync_consumers()
        a, b, d = (channel.queues[f"fed.{g}"] for g in ("FED-AAAA", "FED-BBBB", "FED-DDDD"))
        # the direct group has no link yet: only its own queue is held
        assert a.consumer is not None and b.consumer is not None and d.consumer is None
        assert value(sidecar, "fed_sidecar_link_connected", group="FED-AAAA") == 1
        assert value(sidecar, "fed_sidecar_link_connected", group="FED-DDDD") == 0
        sidecar.router.set_scopes({g: Scope(all=True) for g in ("FED-AAAA", "FED-BBBB", "FED-DDDD")})
        message = FakeMessage(local_body())
        await sidecar.on_outgoing("FED-DDDD", message)
        assert message.nacked is True and not message.acked
        await sidecar.sync_consumers()
        assert a.consumer is not None and b.consumer is not None
        # a timeout on one hub group holds that group's queue only
        sidecar.hub.error = HubUnavailable("timeout")
        await sidecar.on_outgoing("FED-AAAA", FakeMessage(local_body()))
        await sidecar.sync_consumers()
        assert a.consumer is None and b.consumer is not None
        sidecar.hub.error = None
        clock.now += 5.1
        await sidecar.sync_consumers()
        assert a.consumer is not None

    asyncio.run(scenario())


def test_flush_hold_per_link(tmp_path):
    async def scenario():
        sidecar, channel, clock = make_with_clock(tmp_path)
        await sidecar.apply(mixed_snapshot(tmp_path))
        await sidecar.open_rabbit()
        sidecar.hub.connected = True
        sidecar._on_hub_state(True)
        clock.now += 30.1
        await sidecar.sync_consumers()
        a, d = channel.queues["fed.FED-AAAA"], channel.queues["fed.FED-DDDD"]
        assert a.consumer is not None and d.consumer is None
        link = FakeDirectLink()
        sidecar.links.set("FED-DDDD", link)
        link.connected = True
        sidecar._on_link_state("FED-DDDD", True)
        await sidecar.sync_consumers()
        # the new direct link waits FLUSH_HOLD_S; the hub groups keep flowing
        assert a.consumer is not None and d.consumer is None
        clock.now += 30.1
        await sidecar.sync_consumers()
        assert d.consumer is not None
        # a hub reconnect restarts the hold of hub groups only
        sidecar._on_hub_state(False)
        sidecar._on_hub_state(True)
        await sidecar.sync_consumers()
        assert a.consumer is None and d.consumer is not None

    asyncio.run(scenario())


def test_status_lists_links(tmp_path):
    async def scenario():
        sidecar, _, _ = make(tmp_path)
        await sidecar.apply(mixed_snapshot(tmp_path, direct=("FED-DDDD", "FED-EEEE")))
        sidecar.hub.connected = True
        sidecar.links.set("FED-EEEE", FakeDirectLink())
        links = sidecar.status()["links"]
        assert links["FED-AAAA"] == {"kind": "hub", "connected": True}
        assert links["FED-BBBB"] == {"kind": "hub", "connected": True}
        assert links["FED-DDDD"] == {"kind": "inbound", "connected": False}
        assert links["FED-EEEE"] == {"kind": "outbound", "connected": False, "address": "partner:9102"}

    asyncio.run(scenario())


# --- stage 2: direct links and the server role ---

class FakeOutboundLink:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.kind = kwargs.get("kind")
        self.connected = False
        self.configured = []
        self.started = False
        self.cancelled = False
        self.sent = []
        self.on_cancel = None

    def configure(self, groups, *, reconnect=False):
        self.configured.append(sorted(set(groups)))

    async def run(self):
        self.started = True
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            if self.on_cancel is not None:
                self.on_cancel()
            raise

    async def send(self, event):
        self.sent.append(event)

    async def send_rol(self, program):
        self.sent.append(program)

    def status(self):
        return {"address": self.kwargs["address"]}


class DirectFactory:
    def __init__(self):
        self.links = []
        self.fail_for = set()

    def __call__(self, **kwargs):
        if kwargs["address"] in self.fail_for:
            raise ValueError("broken link")
        link = FakeOutboundLink(**kwargs)
        self.links.append(link)
        return link


class FakeSession:
    kind = "inbound"

    def __init__(self, group):
        self.group = group
        self.connected = True

    async def send(self, event):
        pass

    async def send_rol(self, program):
        pass

    def status(self):
        return {"peer": "ipv4:10.0.0.9:5000"}


class FakeServer:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.sessions = {}
        self.refreshed = 0
        self.fail = None

    async def start(self):
        self.kwargs["identity"]()
        if self.fail is not None:
            raise self.fail
        self.started = True

    async def stop(self):
        self.stopped = True

    def session(self, group):
        return self.sessions.get(group)

    def refresh(self):
        self.refreshed += 1


class ServerFactory:
    def __init__(self, fail=None):
        self.servers = []
        self.fail = fail

    def __call__(self, **kwargs):
        server = FakeServer(**kwargs)
        server.fail = self.fail
        self.servers.append(server)
        return server


def fed_snapshot(tmp_path, hub=(), outbound=None, inbound=None):
    """outbound: group -> (address, ca_pem[, server_name]); inbound: group -> ca_pem."""
    outbound, inbound = outbound or {}, inbound or {}
    entries = tuple(FederationEntry(g, g.lower(), "nts", Scope(groups=("x",))) for g in hub)
    for group, spec in outbound.items():
        address, _, *rest = spec
        entries += (FederationEntry(group, group.lower(), "nts", Scope(groups=("x",)),
                                    partner_groups=("p_" + group,), link="direct", direction="outbound",
                                    partner_address=address, partner_server_name=rest[0] if rest else ""),)
    for group in inbound:
        entries += (FederationEntry(group, group.lower(), "nts", Scope(groups=("x",)),
                                    partner_groups=("p_" + group,), link="direct", direction="inbound"),)
    identities = {e.group: GroupIdentity(tmp_path / f"{e.group}.pem", tmp_path / f"{e.group}.key",
                                         tmp_path / "ca.pem") for e in entries}
    cas = {**{g: spec[1] for g, spec in outbound.items()}, **inbound}
    peers = {e.group: DirectPeer(e, cas[e.group]) for e in entries if e.link == "direct"}
    return Snapshot(entries, identities, "t1", peers)


def write_client_tls(tmp_path, crt=b"CRT1", key=b"KEY1"):
    tls = tmp_path / "tls"
    tls.mkdir(parents=True, exist_ok=True)
    (tls / "tls.crt").write_bytes(crt)
    (tls / "tls.key").write_bytes(key)
    return tls


def write_server_identity(tmp_path, crt=b"SCRT", key=b"SKEY"):
    tls = tmp_path / "tls"
    tls.mkdir(parents=True, exist_ok=True)
    (tls / "server.crt").write_bytes(crt)
    (tls / "server.key").write_bytes(key)


def make_direct(tmp_path, *, server_port=0, server_factory=None, **overrides):
    directs = DirectFactory()
    servers = server_factory or ServerFactory()
    sidecar = Sidecar(settings(tmp_path, server_port=server_port, **overrides), Metrics(),
                      hub_factory=FakeHub, socket_factory=FakeSocket,
                      direct_factory=directs, server_factory=servers)
    return sidecar, directs, servers


def test_outbound_direct_link_created_and_registered(tmp_path):
    from ots_federation_daemon.hub_link import TlsFiles

    async def scenario():
        write_client_tls(tmp_path)
        sidecar, directs, servers = make_direct(tmp_path, server_port=9001)
        write_server_identity(tmp_path)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        await asyncio.sleep(0)
        [link] = directs.links
        assert sidecar.links.get("FED-DDDD") is link
        assert link.kwargs["address"] == "partner.example:9102"
        assert link.kwargs["server_name"] == ""
        assert link.kwargs["kind"] == "outbound"
        assert link.kwargs["env"] == "alfa"
        assert link.kwargs["tls"] == TlsFiles(b"CA1", b"CRT1", b"KEY1")
        assert link.configured[-1] == ["FED-DDDD", "p_FED-DDDD"]
        assert link.started
        # events of the link are bound to its group
        seen = []

        async def spy(event, *, group=None):
            seen.append(group)

        sidecar.router.handle_incoming = spy
        await link.kwargs["on_event"](fig_pb2.FederatedEvent())
        assert seen == ["FED-DDDD"]
        rols = []

        async def rol_spy(program, *, group=None):
            rols.append(group)

        sidecar.bridge.handle_rol = rol_spy
        await link.kwargs["on_rol"](fig_pb2.ROL())
        assert rols == ["FED-DDDD"]
        # an outbound federation is never offered to the server as an inbound partner
        await sidecar.ensure_server()
        assert dict(servers.servers[0].kwargs["partners"]()) == {}
        # the same snapshot again keeps the link
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        assert directs.links == [link] and not link.cancelled
        await sidecar.close()

    asyncio.run(scenario())


def test_outbound_link_state_follows_flush_hold(tmp_path):
    async def scenario():
        write_client_tls(tmp_path)
        sidecar, directs, _ = make_direct(tmp_path)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        [link] = directs.links
        link.connected = True
        link.kwargs["on_state"](True)
        assert "FED-DDDD" in sidecar._flush_after
        link.connected = False
        link.kwargs["on_state"](False)
        assert "FED-DDDD" not in sidecar._flush_after
        await sidecar.close()

    asyncio.run(scenario())


def test_outbound_link_rebuilt_on_address_change(tmp_path):
    async def scenario():
        write_client_tls(tmp_path)
        sidecar, directs, _ = make_direct(tmp_path)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        await asyncio.sleep(0)
        old = directs.links[0]
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("10.0.0.7:9102", b"CA1")}))
        await asyncio.sleep(0)
        assert old.cancelled
        new = directs.links[-1]
        assert new is not old and new.kwargs["address"] == "10.0.0.7:9102"
        assert sidecar.links.get("FED-DDDD") is new and new.started
        # a late state change of the old link does not touch the group
        sidecar._flush_after["FED-DDDD"] = 1.0
        old.kwargs["on_state"](False)
        assert sidecar._flush_after["FED-DDDD"] == 1.0
        # server name change rebuilds too
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("10.0.0.7:9102", b"CA1", "tak.example")}))
        assert directs.links[-1].kwargs["server_name"] == "tak.example" and len(directs.links) == 3
        await sidecar.close()

    asyncio.run(scenario())


def test_outbound_link_rebuilt_on_ca_change(tmp_path):
    async def scenario():
        write_client_tls(tmp_path)
        sidecar, directs, _ = make_direct(tmp_path)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        await asyncio.sleep(0)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA2")}))
        await asyncio.sleep(0)
        assert len(directs.links) == 2 and directs.links[0].cancelled
        assert directs.links[1].kwargs["tls"].root_ca == b"CA2"
        # a new client identity also rebuilds the link
        write_client_tls(tmp_path, crt=b"CRT2")
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA2")}))
        assert len(directs.links) == 3 and directs.links[2].kwargs["tls"].cert_chain == b"CRT2"
        await sidecar.close()

    asyncio.run(scenario())


def test_outbound_link_waits_for_client_identity(tmp_path, caplog):
    async def scenario():
        sidecar, directs, _ = make_direct(tmp_path)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        assert directs.links == [] and sidecar.links.get("FED-DDDD") is None
        assert "tls.crt" in caplog.text
        write_client_tls(tmp_path)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        assert len(directs.links) == 1
        await sidecar.close()

    asyncio.run(scenario())


def test_removed_direct_federation_closes_link(tmp_path):
    async def scenario():
        write_client_tls(tmp_path)
        sidecar, directs, _ = make_direct(tmp_path)
        await sidecar.apply(fed_snapshot(tmp_path, hub=("FED-AAAA",),
                                         outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        await asyncio.sleep(0)
        link = directs.links[0]
        await sidecar.apply(fed_snapshot(tmp_path, hub=("FED-AAAA",)))
        assert link.cancelled
        assert sidecar.links.get("FED-DDDD") is None
        assert sidecar.links.get("FED-AAAA") is sidecar.hub
        assert sidecar.router._direct_labels == {}
        # outbound turned inbound: the client goes away as well
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-DDDD": ("partner.example:9102", b"CA1")}))
        await asyncio.sleep(0)
        await sidecar.apply(fed_snapshot(tmp_path, inbound={"FED-DDDD": b"CA1"}))
        assert directs.links[-1].cancelled and sidecar.links.get("FED-DDDD") is None
        await sidecar.close()

    asyncio.run(scenario())


def test_inbound_session_registers_link(tmp_path):
    from ots_federation_daemon.server import InboundPeer

    async def scenario():
        write_server_identity(tmp_path)
        sidecar, _, servers = make_direct(tmp_path, server_port=9001)
        await sidecar.apply(fed_snapshot(tmp_path, inbound={"FED-EEEE": b"CAE"}))
        await sidecar.ensure_server()
        [server] = servers.servers
        assert server.started
        assert server.kwargs["port"] == 9001 and server.kwargs["bind"] == "0.0.0.0"
        assert server.kwargs["env"] == "alfa"
        assert server.kwargs["identity"]() == (b"SCRT", b"SKEY")
        assert dict(server.kwargs["partners"]()) == {
            "FED-EEEE": InboundPeer("FED-EEEE", b"CAE", ("p_FED-EEEE",))}
        assert sidecar.links.get("FED-EEEE") is None
        first = server.sessions["FED-EEEE"] = FakeSession("FED-EEEE")
        server.kwargs["on_state"]("FED-EEEE", True)
        assert sidecar.links.get("FED-EEEE") is first
        assert "FED-EEEE" in sidecar._flush_after
        # the partner restarted: the newer session replaces the old one
        second = server.sessions["FED-EEEE"] = FakeSession("FED-EEEE")
        server.kwargs["on_state"]("FED-EEEE", True)
        assert sidecar.links.get("FED-EEEE") is second
        assert sidecar.status()["links"]["FED-EEEE"]["kind"] == "inbound"
        # events and ROL from the server are bound to the group
        seen = []

        async def spy(event, *, group=None):
            seen.append(group)

        sidecar.router.handle_incoming = spy
        await server.kwargs["on_event"]("FED-EEEE", fig_pb2.FederatedEvent())
        assert seen == ["FED-EEEE"]
        del server.sessions["FED-EEEE"]
        server.kwargs["on_state"]("FED-EEEE", False)
        assert sidecar.links.get("FED-EEEE") is None
        # a session of a group that is not an inbound federation is never registered
        server.sessions["FED-ZZZZ"] = FakeSession("FED-ZZZZ")
        server.kwargs["on_state"]("FED-ZZZZ", True)
        assert sidecar.links.get("FED-ZZZZ") is None
        # removing the federation refreshes the server and its partners
        refreshed = server.refreshed
        await sidecar.apply(fed_snapshot(tmp_path))
        assert dict(server.kwargs["partners"]()) == {} and server.refreshed > refreshed
        await sidecar.close()
        assert server.stopped

    asyncio.run(scenario())


def test_server_not_started_without_identity_then_started(tmp_path, caplog):
    async def scenario():
        sidecar, _, servers = make_direct(tmp_path, server_port=9001)
        await sidecar.ensure_server()
        assert servers.servers == []
        assert "server.crt" in caplog.text
        write_server_identity(tmp_path)
        await sidecar.ensure_server()
        assert len(servers.servers) == 1 and servers.servers[0].started
        await sidecar.ensure_server()
        assert len(servers.servers) == 1
        # a new certificate is served at the next handshake, without a restart
        write_server_identity(tmp_path, crt=b"SCRT2")
        await sidecar.apply(fed_snapshot(tmp_path))
        assert servers.servers[0].kwargs["identity"]() == (b"SCRT2", b"SKEY")
        await sidecar.close()

    asyncio.run(scenario())


def test_server_start_failure_is_retried(tmp_path, caplog):
    async def scenario():
        write_server_identity(tmp_path)
        servers = ServerFactory(fail=RuntimeError("port taken"))
        sidecar, _, _ = make_direct(tmp_path, server_port=9001, server_factory=servers)
        await sidecar.ensure_server()
        assert "port taken" in caplog.text and not servers.servers[0].started
        servers.fail = None
        await sidecar.ensure_server()
        assert len(servers.servers) == 2 and servers.servers[1].started
        await sidecar.close()

    asyncio.run(scenario())


def test_server_disabled_without_port(tmp_path):
    async def scenario():
        write_server_identity(tmp_path)
        sidecar, _, servers = make_direct(tmp_path)
        await sidecar.ensure_server()
        assert servers.servers == []

    asyncio.run(scenario())


def test_hub_and_direct_together(tmp_path):
    async def scenario():
        write_client_tls(tmp_path)
        write_server_identity(tmp_path)
        sidecar, directs, servers = make_direct(tmp_path, server_port=9001)
        await sidecar.apply(fed_snapshot(tmp_path, hub=("FED-AAAA",),
                                         outbound={"FED-DDDD": ("partner.example:9102", b"CA1")},
                                         inbound={"FED-EEEE": b"CAE"}))
        await sidecar.ensure_server()
        assert sidecar.hub.configured[-1] == (["FED-AAAA"], False)
        assert sidecar.links.get("FED-AAAA") is sidecar.hub
        assert sidecar.links.get("FED-DDDD") is directs.links[0]
        assert sidecar.links.get("FED-EEEE") is None
        assert set(servers.servers[0].kwargs["partners"]()) == {"FED-EEEE"}
        assert sidecar.router._direct_labels == {"FED-DDDD": ("p_FED-DDDD",), "FED-EEEE": ("p_FED-EEEE",)}
        links = sidecar.status()["links"]
        assert links["FED-AAAA"]["kind"] == "hub"
        assert links["FED-DDDD"]["kind"] == "outbound"
        assert links["FED-EEEE"] == {"kind": "inbound", "connected": False}
        await sidecar.close()

    asyncio.run(scenario())


def test_probe_direct_group(tmp_path):
    from tests.daemon.tls_material import peer_material

    async def scenario():
        material = peer_material("takserver", ("peer.example",))
        write_client_tls(tmp_path, crt=(material.client.cert_pem + material.client_ca.cert_pem).encode(),
                         key=material.client.key_pem.encode())
        server, port, _ = await start_fake_hub(material)
        sidecar, _, _ = make_direct(tmp_path)
        try:
            await sidecar.apply(fed_snapshot(
                tmp_path, outbound={"FED-DDDD": (f"127.0.0.1:{port}", material.hub_ca.cert_pem.encode())},
                inbound={"FED-EEEE": b"CAE"}))
            result = await sidecar.probe("FED-DDDD")
            assert result["ok"] is True and result["error"] is None
            assert result["serverName"] == "peer.example" and result["ms"] >= 0
            unknown = await sidecar.probe("FED-ZZZZ")
            assert unknown["ok"] is False and "FED-ZZZZ" in unknown["error"]
            inbound = await sidecar.probe("FED-EEEE")
            assert inbound["ok"] is False
        finally:
            await sidecar.close()
            await server.stop(0)
        # a partner whose CA is not the pinned one fails the probe
        server, port, _ = await start_fake_hub(material)
        sidecar, _, _ = make_direct(tmp_path)
        try:
            await sidecar.apply(fed_snapshot(
                tmp_path, outbound={"FED-DDDD": (f"127.0.0.1:{port}", hub_material().hub_ca.cert_pem.encode())}))
            result = await sidecar.probe("FED-DDDD")
            assert result["ok"] is False and "untrusted" in result["error"]
        finally:
            await sidecar.close()
            await server.stop(0)

    asyncio.run(scenario())


def test_rol_unsupported_on_mission_queue_is_dropped_and_acked(tmp_path):
    from ots_federation_daemon.links import RolUnsupported

    async def scenario():
        sidecar, _ = mission_sidecar(tmp_path)
        await sidecar.apply(snapshot(tmp_path))

        async def unsupported(group, body):
            raise RolUnsupported("no ClientROLStream")

        sidecar.router.handle_mission_outgoing = unsupported
        message = FakeMessage(b"{}", exchange="missions")
        await sidecar.on_mission_message("FED-AAAA", message)
        assert message.acked and message.nacked is None
        assert "FED-AAAA" not in sidecar._hold_until
        assert value(sidecar, "fed_sidecar_dropped_total", group="FED-AAAA", reason="rol_unsupported") == 1

        async def unsupported_out(group, body, **kwargs):
            raise RolUnsupported("no ClientROLStream")

        sidecar.router.handle_outgoing = unsupported_out
        message = FakeMessage(local_body())
        await sidecar.on_outgoing("FED-AAAA", message)
        assert message.acked and "FED-AAAA" not in sidecar._hold_until
        assert value(sidecar, "fed_sidecar_dropped_total", group="FED-AAAA", reason="rol_unsupported") == 2

    asyncio.run(scenario())


def test_inbound_session_cannot_take_group_switched_to_outbound(tmp_path):
    """A replacement session's on_state(True) fired while outbound clients are rebuilt
    (inside an await of apply) must not take a group that just became outbound."""
    async def scenario():
        write_client_tls(tmp_path)
        write_server_identity(tmp_path)
        sidecar, directs, servers = make_direct(tmp_path, server_port=9001)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-YYYY": ("y.example:1", b"CAY")},
                                         inbound={"FED-XXXX": b"CAX"}))
        await sidecar.ensure_server()
        await asyncio.sleep(0)
        [server] = servers.servers
        session = server.sessions["FED-XXXX"] = FakeSession("FED-XXXX")
        server.kwargs["on_state"]("FED-XXXX", True)
        assert sidecar.links.get("FED-XXXX") is session
        old_y = directs.links[0]
        old_y.on_cancel = lambda: server.kwargs["on_state"]("FED-XXXX", True)
        await sidecar.apply(fed_snapshot(tmp_path, outbound={"FED-XXXX": ("x.example:1", b"CAX2"),
                                                              "FED-YYYY": ("y.example:2", b"CAY")}))
        assert old_y.cancelled
        new_x = next(link for link in directs.links if link.kwargs["address"] == "x.example:1")
        assert sidecar.links.get("FED-XXXX") is new_x
        assert dict(server.kwargs["partners"]()) == {}
        # a stray on_state later changes nothing either
        server.kwargs["on_state"]("FED-XXXX", True)
        assert sidecar.links.get("FED-XXXX") is new_x
        await sidecar.close()

    asyncio.run(scenario())


def test_outbound_link_reregistered_when_displaced(tmp_path):
    async def scenario():
        write_client_tls(tmp_path)
        sidecar, directs, _ = make_direct(tmp_path)
        spec = {"FED-DDDD": ("partner.example:9102", b"CA1")}
        await sidecar.apply(fed_snapshot(tmp_path, outbound=spec))
        [link] = directs.links
        sidecar.links.set("FED-DDDD", None)
        link.connected = True
        await sidecar.apply(fed_snapshot(tmp_path, outbound=spec))
        assert sidecar.links.get("FED-DDDD") is link and directs.links == [link]
        assert "FED-DDDD" in sidecar._flush_after
        await sidecar.close()

    asyncio.run(scenario())


def test_outbound_links_kept_while_client_identity_unreadable(tmp_path):
    async def scenario():
        tls = write_client_tls(tmp_path)
        sidecar, directs, _ = make_direct(tmp_path)
        spec = {"FED-DDDD": ("partner.example:9102", b"CA1")}
        await sidecar.apply(fed_snapshot(tmp_path, outbound=spec))
        await asyncio.sleep(0)
        [link] = directs.links
        (tls / "tls.key").unlink()
        await sidecar.apply(fed_snapshot(tmp_path, outbound=spec))
        assert directs.links == [link] and not link.cancelled
        assert sidecar.links.get("FED-DDDD") is link
        await sidecar.close()

    asyncio.run(scenario())


def test_one_broken_outbound_group_does_not_stop_others(tmp_path, caplog):
    async def scenario():
        write_client_tls(tmp_path)
        sidecar, directs, _ = make_direct(tmp_path)
        directs.fail_for.add("bad.example:1")
        await sidecar.apply(fed_snapshot(tmp_path, hub=("FED-AAAA",),
                                         outbound={"FED-BADD": ("bad.example:1", b"CA1"),
                                                   "FED-DDDD": ("partner.example:9102", b"CA1")}))
        assert sidecar.links.get("FED-BADD") is None
        assert sidecar.links.get("FED-DDDD") is directs.links[0]
        assert sidecar.links.get("FED-AAAA") is sidecar.hub
        assert "FED-BADD" in caplog.text
        await sidecar.close()

    asyncio.run(scenario())


def test_empty_hub_variables_from_compose_mean_no_hub(tmp_path):
    # Compose passes unset ${VAR:-} as empty strings.
    settings_ = Settings.from_env({**ENV, "FED_HUB_ADDRESS": "", "FED_HUB_SERVER_NAME": ""})
    assert (settings_.hub_address, settings_.hub_server_name) == ("", "")
    sidecar = Sidecar(settings(tmp_path, hub_address=settings_.hub_address,
                               hub_server_name=settings_.hub_server_name), Metrics(),
                      hub_factory=FakeHub, socket_factory=FakeSocket)
    assert sidecar.hub is None
