"""Diagnostyka sidecara 0.3.5: bufor odrzucen, trasy /status, /drops, /probe."""

import asyncio
import json
from datetime import datetime

import pytest

from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon import diagnostics
from ots_federation_daemon import main as sidecar_main
from ots_federation_daemon.diagnostics import (
    DROP_LOG_SIZE, DiagServer, DropLog, certificates, diag_port, drop_context, probe_direct, probe_hub,
)
from ots_federation_daemon.federations import FederationEntry, Scope
from ots_federation_daemon.config import GroupIdentity, Snapshot
from ots_federation_daemon.hub_link import HubLink
from ots_federation_daemon.metrics import Metrics
from tests.daemon.fake_hub import start_fake_hub, wait_until
from tests.daemon.fake_ots import free_port
from tests.daemon.test_router import BridgeHarness, Harness, remote, sample
from tests.daemon.test_sidecar import make
from tests.daemon.tls_material import (
    HUB_NAME, hub_material, ots_material, write_identity, write_sidecar_tls,
)

DROP_KEYS = {"at", "direction", "group", "reason", "type", "uid", "hops", "provenance", "partnerGroups"}


def parse_iso(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# --- bufor odrzucen ---

def test_drop_log_is_a_ring_of_200_newest_first():
    log = DropLog()
    for n in range(DROP_LOG_SIZE + 30):
        log.record("FED-AAAA", f"r{n}", direction="out")
    assert len(log) == DROP_LOG_SIZE
    latest = log.latest(DROP_LOG_SIZE + 50)
    assert len(latest) == DROP_LOG_SIZE
    assert latest[0]["reason"] == f"r{DROP_LOG_SIZE + 29}"
    assert latest[-1]["reason"] == "r30"
    assert [e["reason"] for e in log.latest(2)] == [f"r{DROP_LOG_SIZE + 29}", f"r{DROP_LOG_SIZE + 28}"]


def test_drop_entry_shape_and_limits():
    log = DropLog(wall_clock=lambda: 1_800_000_000.25)
    with drop_context("in", type="a-f-G", uid="x" * 500, hops="2/3",
                      provenance=["p1", "p2", "p3", "p4"], partner_groups=[f"g{i}" for i in range(9)]):
        log.record("FED-AAAA", "loop")
    entry = log.latest()[0]
    assert set(entry) == DROP_KEYS
    assert entry["at"] == "2027-01-15T08:00:00.250Z"
    assert entry["direction"] == "in"
    assert entry["uid"] == "x" * 200
    assert entry["hops"] == "2/3"
    assert entry["provenance"] == ["p1", "p2", "p3"]
    assert entry["partnerGroups"] == ["g0", "g1", "g2", "g3", "g4"]


def test_drop_without_details_has_nulls():
    log = DropLog()
    log.record("-", "buffer", direction="in")
    entry = log.latest()[0]
    assert (entry["type"], entry["uid"], entry["hops"]) == (None, None, None)
    assert (entry["provenance"], entry["partnerGroups"]) == ([], [])


def test_metrics_drop_records_entry_with_metric_label():
    metrics = Metrics()
    metrics.set_groups(["FED-AAAA"])
    metrics.drop("FED-AAAA", "loop", direction="out")
    # nazwa spoza konfiguracji (np. od partnera) nie trafia do pola group
    metrics.drop("cwiczenia_partnera", "group", direction="in")
    first, second = metrics.drops.latest(2)
    assert (first["group"], first["reason"], first["direction"]) == ("-", "group", "in")
    assert (second["group"], second["reason"], second["direction"]) == ("FED-AAAA", "loop", "out")


def test_router_incoming_drop_carries_event_details():
    h = Harness()
    event = remote(groups=[f"obca{i}" for i in range(7)])
    event.federateProvenance.extend(
        [fig_pb2.FederateProvenance(federationServerId=f"srv{i}") for i in range(4)])
    event.federateHops.CopyFrom(fig_pb2.FederateHops(currentHops=1, maxHops=3))
    h.incoming(event)
    entry = h.metrics.drops.latest()[0]
    assert entry["direction"] == "in"
    assert (entry["group"], entry["reason"]) == ("-", "group")
    assert (entry["type"], entry["uid"]) == ("a-f-G-U-C", "R-BRAVO")
    assert entry["hops"] == "1/3"
    assert entry["provenance"] == ["taklab-bravo", "srv0", "srv1"]
    assert entry["partnerGroups"] == ["obca0", "obca1", "obca2", "obca3", "obca4"]


def test_router_incoming_loop_drop_names_configured_group():
    h = Harness()
    event = remote()
    event.federateHops.CopyFrom(fig_pb2.FederateHops(currentHops=9, maxHops=9))
    h.incoming(event)
    entry = h.metrics.drops.latest()[0]
    assert (entry["group"], entry["reason"], entry["hops"]) == ("FED-AAAA", "loop", "9/9")


def test_router_outgoing_drop_has_cot_type_and_uid():
    h = Harness()
    reason = h.out(sample("position"), from_dms=True, sender="ANDROID-obcy")
    assert reason is not None
    entry = h.metrics.drops.latest()[0]
    assert (entry["direction"], entry["group"], entry["reason"]) == ("out", "FED-AAAA", reason)
    assert entry["type"] and entry["uid"]
    assert entry["hops"] is None and entry["provenance"] == [] and entry["partnerGroups"] == []


def test_router_outgoing_unparsable_body_is_out_without_type():
    h = Harness()
    asyncio.run(h.router.handle_outgoing("FED-AAAA", b"nie json", from_dms=False))
    entry = h.metrics.drops.latest()[0]
    assert (entry["direction"], entry["reason"], entry["type"], entry["uid"]) == ("out", "convert", None, None)


def test_mission_bridge_rol_drop_is_incoming():
    h = BridgeHarness()
    program = fig_pb2.ROL(program="create mission {}", federateGroups=["FED-AAAA"],
                          federateHops=fig_pb2.FederateHops(currentHops=7, maxHops=7),
                          federateProvenance=[fig_pb2.FederateProvenance(federationServerId="taklab-b")])
    assert asyncio.run(h.bridge.handle_rol(program)) == "loop"
    entry = h.metrics.drops.latest()[0]
    assert (entry["direction"], entry["group"], entry["reason"]) == ("in", "FED-AAAA", "loop")
    assert entry["provenance"] == ["taklab-b"] and entry["type"] is None


def test_mission_bridge_outgoing_drop_is_outgoing():
    h = BridgeHarness()
    from tests.daemon.test_missions import mission_event
    assert h.mission_out(mission_event("t-x-m-d", "nieznana").encode()) == "mission_unknown"
    entry = h.metrics.drops.latest()[0]
    assert (entry["direction"], entry["reason"], entry["type"]) == ("out", "mission_unknown", "t-x-m-d")


# --- certyfikaty ---

def test_certificates_read_sidecar_hub_and_federation(tmp_path):
    material = hub_material()
    tls = write_sidecar_tls(tmp_path / "tls", material)
    users = tmp_path / "users"
    write_identity(users, ots_material(), group="FED-AAAA")
    (users / "FED-BBBB.pem").write_text("to nie jest certyfikat")
    entries = {c["name"]: c for c in certificates(tls, users, ["FED-AAAA", "FED-BBBB", "FED-CCCC"])}
    assert list(entries) == ["sidecar", "hub-ca", "federation-ca",
                             "group:FED-AAAA", "group:FED-BBBB", "group:FED-CCCC"]
    sidecar = entries["sidecar"]
    assert "CN=fed-alfa" in sidecar["subject"]
    assert "CN=OTS Federation CA alfa" in sidecar["issuer"]
    assert parse_iso(sidecar["notAfter"]).year >= 2027
    assert "CN=test hub CA" in entries["hub-ca"]["subject"]
    assert "CN=test OTS CA" in entries["federation-ca"]["subject"]
    assert "CN=fed_FED_AAAA" in entries["group:FED-AAAA"]["subject"]
    assert "error" in entries["group:FED-BBBB"] and "subject" not in entries["group:FED-BBBB"]
    assert entries["group:FED-CCCC"]["error"] == "brak pliku"


# --- proba TLS ---

def test_probe_succeeds_against_hub(tmp_path):
    async def scenario():
        material = hub_material()
        tls = write_sidecar_tls(tmp_path / "tls", material)
        server, port, _ = await start_fake_hub(material)
        try:
            result = await probe_hub(f"127.0.0.1:{port}", HUB_NAME, tls)
        finally:
            await server.stop(0)
        assert result["ok"] is True and result["error"] is None
        assert result["ms"] >= 0
        assert f"CN={HUB_NAME}" in result["peerSubject"]
        assert parse_iso(result["peerNotAfter"]).year >= 2027

    asyncio.run(scenario())


def test_probe_reports_wrong_server_name(tmp_path):
    async def scenario():
        material = hub_material()
        tls = write_sidecar_tls(tmp_path / "tls", material)
        server, port, _ = await start_fake_hub(material)
        try:
            return await probe_hub(f"127.0.0.1:{port}", "inny.serwer", tls)
        finally:
            await server.stop(0)

    result = asyncio.run(scenario())
    assert result["ok"] is False and result["ms"] is None
    assert "inny.serwer" in result["error"] or "hostname" in result["error"].lower()


def test_probe_reports_refused_connection_and_bad_address(tmp_path):
    material = hub_material()
    tls = write_sidecar_tls(tmp_path / "tls", material)
    refused = asyncio.run(probe_hub(f"127.0.0.1:{free_port()}", HUB_NAME, tls))
    assert refused["ok"] is False and refused["error"]
    bad = asyncio.run(probe_hub("bez-portu", HUB_NAME, tls))
    assert bad["ok"] is False and "port" in bad["error"]


def test_probe_times_out(tmp_path):
    async def scenario():
        material = hub_material()
        tls = write_sidecar_tls(tmp_path / "tls", material)

        async def silent(reader, writer):
            await asyncio.sleep(5)

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await probe_hub(f"127.0.0.1:{port}", HUB_NAME, tls, timeout=0.3)
        finally:
            server.close()

    result = asyncio.run(scenario())
    assert result["ok"] is False and "TLS" in result["error"]


# --- HubLink: stan do /status ---

def test_hub_link_status_records_connection_and_errors(tmp_path):
    async def scenario():
        material = hub_material()
        tls = write_sidecar_tls(tmp_path / "tls", material)
        server, port, _ = await start_fake_hub(material)

        async def ignore(_):
            pass

        link = HubLink(address=f"127.0.0.1:{port}", server_name=HUB_NAME, env="alfa", tls_dir=tls,
                       on_event=ignore, wall_clock=lambda: 1_800_000_000.0)
        assert link.status()["connected_since"] is None
        link.configure(["FED-AAAA"])
        task = asyncio.create_task(link.run())
        try:
            await wait_until(lambda: link.connected)
            state = link.status()
            assert state["connected"] is True and state["connected_since"] == 1_800_000_000.0
            await server.stop(0)
            await wait_until(lambda: link.status()["last_error"] is not None)
            state = link.status()
            assert state["connected"] is False and state["connected_since"] is None
            assert state["last_error_at"] == 1_800_000_000.0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await server.stop(0)

    asyncio.run(scenario())


# --- Sidecar.status ---

def test_sidecar_status_shape(tmp_path):
    async def scenario():
        material = hub_material()
        write_sidecar_tls(tmp_path / "tls", material)
        write_identity(tmp_path / "users", ots_material(), group="FED-AAAA")
        sidecar, _, _ = make(tmp_path)
        entries = (FederationEntry("FED-AAAA", "fed-aaaa", "nts", Scope(all=True), partner_groups=("cwiczenia",)),
                   FederationEntry("FED-BBBB", "fed-bbbb", "nts"))
        identity = GroupIdentity(tmp_path / "users" / "FED-AAAA.pem", tmp_path / "users" / "FED-AAAA.key",
                                 tmp_path / "users" / "ca.pem")
        await sidecar.apply(Snapshot(entries, {"FED-AAAA": identity}, "t1"))
        await sidecar.open_rabbit()
        await sidecar.update_queue_depths()
        return sidecar.status()

    status = asyncio.run(scenario())
    json.dumps(status)
    assert status["env"] == "alfa"
    assert status["hub"] == {"address": "hub:9102", "serverName": "fedhub.test", "connected": False,
                             "connectedSince": None, "lastError": None, "lastErrorAt": None}
    assert status["groups"] == [
        {"group": "FED-AAAA", "ready": True, "missions": True, "partnerGroups": ["cwiczenia"],
         "queueDepth": 7},
        {"group": "FED-BBBB", "ready": False, "missions": False, "partnerGroups": [], "queueDepth": None},
    ]
    names = [c["name"] for c in status["certificates"]]
    assert names == ["sidecar", "hub-ca", "federation-ca", "group:FED-AAAA", "group:FED-BBBB"]
    assert "subject" in status["certificates"][0]


def test_sidecar_status_before_first_config(tmp_path):
    sidecar, _, _ = make(tmp_path)
    status = sidecar.status()
    assert status["groups"] == [] and status["hub"]["connected"] is False
    assert all("error" in c for c in status["certificates"])


# --- serwer HTTP ---

async def http(port, raw: bytes) -> tuple[int, dict]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw)
    await writer.drain()
    data = await reader.read()
    writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n")[0].decode()
    assert b"Content-Type: application/json" in head
    return int(status_line.split(" ")[1]), json.loads(body)


def request(method, path):
    return f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode()


@pytest.fixture
def served():
    """Uruchamia DiagServer z atrapami na wolnym porcie i wykonuje scenariusz."""
    def run(scenario, *, probe=None, drops=None):
        async def main():
            log = drops or DropLog()

            async def default_probe():
                return {"ok": True, "ms": 1.0, "error": None, "peerSubject": "CN=x", "peerNotAfter": None}

            server = DiagServer(status=lambda: {"env": "alfa"}, drops=log, probe=probe or default_probe, port=0)
            await server.start()
            try:
                return await scenario(server.port, log)
            finally:
                await server.close()
        return asyncio.run(main())
    return run


def test_server_listens_only_on_loopback():
    async def scenario():
        server = DiagServer(status=dict, drops=DropLog(), probe=None, port=0)
        await server.start()
        try:
            return [s.getsockname()[0] for s in server._server.sockets]
        finally:
            await server.close()
    assert asyncio.run(scenario()) == ["127.0.0.1"]


def test_status_route(served):
    async def scenario(port, _):
        return await http(port, request("GET", "/status"))
    assert served(scenario) == (200, {"env": "alfa"})


def test_drops_route_default_max_and_invalid_limit(served):
    async def scenario(port, log):
        for n in range(DROP_LOG_SIZE + 10):
            log.record("FED-AAAA", f"r{n}", direction="in")
        default = await http(port, request("GET", "/drops"))
        two = await http(port, request("GET", "/drops?limit=2"))
        many = await http(port, request("GET", "/drops?limit=5000"))
        zero = await http(port, request("GET", "/drops?limit=0"))
        bad = await http(port, request("GET", "/drops?limit=abc"))
        return default, two, many, zero, bad

    default, two, many, zero, bad = served(scenario)
    assert default[0] == 200 and len(default[1]["drops"]) == 50
    assert default[1]["drops"][0]["reason"] == f"r{DROP_LOG_SIZE + 9}"
    assert [d["reason"] for d in two[1]["drops"]] == [f"r{DROP_LOG_SIZE + 9}", f"r{DROP_LOG_SIZE + 8}"]
    assert len(many[1]["drops"]) == DROP_LOG_SIZE
    assert len(zero[1]["drops"]) == 1
    assert bad[0] == 400


def test_probe_route_and_single_flight(served):
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def slow_probe():
        calls.append(1)
        started.set()
        await release.wait()
        return {"ok": True, "ms": 3.5, "error": None, "peerSubject": "CN=hub", "peerNotAfter": None}

    async def scenario(port, _):
        first = asyncio.create_task(http(port, request("POST", "/probe")))
        await started.wait()
        second = await http(port, request("POST", "/probe"))
        release.set()
        return await first, second

    first, second = served(scenario, probe=slow_probe)
    assert first == (200, {"ok": True, "ms": 3.5, "error": None, "peerSubject": "CN=hub", "peerNotAfter": None})
    assert second[0] == 429
    assert len(calls) == 1


def test_unknown_path_wrong_method_body_and_garbage(served):
    async def scenario(port, _):
        return (await http(port, request("GET", "/nic")),
                await http(port, request("GET", "/probe")),
                await http(port, request("POST", "/status")),
                await http(port, b"POST /probe HTTP/1.1\r\nContent-Length: 5\r\n\r\nabcde"),
                await http(port, b"to nie jest http\r\n\r\n"),
                await http(port, b"GET /status HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n"))

    missing, wrong_get, wrong_post, body, garbage, huge = served(scenario)
    assert missing[0] == 404
    assert wrong_get[0] == 405 and wrong_post[0] == 405
    assert body[0] == 413
    assert garbage[0] == 400
    assert huge[0] == 431


def test_status_error_gives_500_and_server_survives():
    async def scenario():
        def broken():
            raise RuntimeError("zepsute")

        server = DiagServer(status=broken, drops=DropLog(), probe=None, port=0)
        await server.start()
        try:
            first = await http(server.port, request("GET", "/status"))
            second = await http(server.port, request("GET", "/drops"))
            return first, second
        finally:
            await server.close()

    first, second = asyncio.run(scenario())
    assert first[0] == 500 and "zepsute" in first[1]["error"]
    assert second == (200, {"drops": []})


# --- FED_DIAG_PORT i main ---

@pytest.mark.parametrize("raw,expected", [
    (None, 9110), ("", 9110), ("0", 0), ("9200", 9200), ("abc", 9110), ("70000", 9110)])
def test_diag_port_from_env(raw, expected):
    environ = {} if raw is None else {"FED_DIAG_PORT": raw}
    assert diag_port(environ) == expected


ENV = {"FED_ENV_NAME": "alfa", "FED_HUB_SERVER_NAME": "fedhub.test", "FED_OTS_COT_SSL_PORT": "30012",
       "OTS_RABBITMQ_SERVER_ADDRESS": "rabbit", "OTS_RABBITMQ_USERNAME": "ots",
       "OTS_RABBITMQ_PASSWORD": "tajne", "FED_HUB_ADDRESS": "hub.test:9102"}


class IdleSidecar:
    def __init__(self, settings, metrics):
        self.metrics = metrics

    def status(self):
        return {"env": "alfa"}

    async def probe(self):
        return {"ok": False, "ms": None, "error": "test", "peerSubject": None, "peerNotAfter": None}

    async def run(self, stop):
        await stop.wait()


def test_main_serves_diagnostics_and_closes_on_stop():
    async def scenario():
        port = free_port()
        stop = asyncio.Event()
        task = asyncio.create_task(sidecar_main.run({**ENV, "FED_DIAG_PORT": str(port)}, stop,
                                                    metrics_port=0, sidecar_factory=IdleSidecar))
        for _ in range(100):
            try:
                result = await http(port, request("GET", "/status"))
                break
            except OSError:
                await asyncio.sleep(0.05)
        else:
            raise AssertionError("diagnostyka nie wstala")
        stop.set()
        await asyncio.wait_for(task, 5)
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
        return result

    assert asyncio.run(scenario()) == (200, {"env": "alfa"})


def test_main_without_diagnostics_when_port_zero(monkeypatch):
    started = []
    monkeypatch.setattr(diagnostics.DiagServer, "start", lambda self: started.append(1))

    async def scenario():
        stop = asyncio.Event()
        stop.set()
        await sidecar_main.run({**ENV, "FED_DIAG_PORT": "0"}, stop, metrics_port=0,
                               sidecar_factory=IdleSidecar)

    asyncio.run(scenario())
    assert started == []


def test_main_survives_busy_diag_port():
    async def scenario():
        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = blocker.sockets[0].getsockname()[1]
        stop = asyncio.Event()
        try:
            task = asyncio.create_task(sidecar_main.run({**ENV, "FED_DIAG_PORT": str(port)}, stop,
                                                        metrics_port=0, sidecar_factory=IdleSidecar))
            await asyncio.sleep(0.2)
            assert not task.done()
            stop.set()
            await asyncio.wait_for(task, 5)
        finally:
            blocker.close()

    asyncio.run(scenario())



def test_diag_host_defaults_to_loopback():
    assert diagnostics.diag_host({}) == "127.0.0.1"
    assert diagnostics.diag_host({"FED_DIAG_HOST": "  "}) == "127.0.0.1"
    assert diagnostics.diag_host({"FED_DIAG_HOST": "0.0.0.0"}) == "0.0.0.0"


@pytest.mark.parametrize("environ, host", [({}, "127.0.0.1"), ({"FED_DIAG_HOST": "0.0.0.0"}, "0.0.0.0")])
def test_main_binds_diagnostics_and_metrics_to_diag_host(monkeypatch, environ, host):
    from ots_federation_daemon import metrics as metrics_module

    served, started = [], []
    monkeypatch.setattr(metrics_module, "start_http_server",
                        lambda port, addr="0.0.0.0", registry=None: served.append((port, addr)))

    async def fake_start(self):
        started.append(self._host)

    monkeypatch.setattr(diagnostics.DiagServer, "start", fake_start)

    async def scenario():
        stop = asyncio.Event()
        stop.set()
        await sidecar_main.run({**ENV, **environ, "FED_DIAG_PORT": "9999"}, stop, metrics_port=9998,
                               sidecar_factory=IdleSidecar)

    asyncio.run(scenario())
    assert served == [(9998, host)]
    assert started == [host]


def test_probe_route_passes_direct_group(served):
    calls = []

    async def probe(group=None):
        calls.append(group)
        return {"ok": True, "ms": 1.0, "error": None, "peerSubject": None, "peerNotAfter": None}

    async def scenario(port, _):
        return (await http(port, request("POST", "/probe?group=FED-DDDD")),
                await http(port, request("POST", "/probe")),
                await http(port, request("POST", "/probe?group=")))

    direct, hub, empty = served(scenario, probe=probe)
    assert direct[0] == hub[0] == 200
    assert empty[0] == 400
    assert calls == ["FED-DDDD", None]


def test_probe_direct_handshakes_with_pinned_ca(tmp_path):
    from tests.daemon.tls_material import peer_material

    async def scenario():
        material = peer_material("takserver", ("peer.example",))
        tls = write_sidecar_tls(tmp_path / "tls", material)
        server, port, _ = await start_fake_hub(material)
        try:
            good = await probe_direct(f"127.0.0.1:{port}", material.hub_ca.cert_pem.encode(), tls)
            bad = await probe_direct(f"127.0.0.1:{port}", hub_material().hub_ca.cert_pem.encode(), tls)
        finally:
            await server.stop(0)
        refused = await probe_direct(f"127.0.0.1:{free_port()}", material.hub_ca.cert_pem.encode(), tls)
        return good, bad, refused

    good, bad, refused = asyncio.run(scenario())
    assert good["ok"] is True and good["serverName"] == "peer.example" and good["ms"] >= 0, good
    assert bad["ok"] is False and "untrusted" in bad["error"] and bad["ms"] is None
    assert refused["ok"] is False and refused["error"]


# --- TLS 1.3: the server verifies our client certificate after our handshake ends ---

async def _tls13_server(material, client_ca_pem: str, tmp_path):
    """TLS 1.3 server presenting material.server and requiring a client cert from client_ca_pem.
    It never writes: like an HTTP/2 server waiting for the client preface."""
    import ssl
    directory = tmp_path / "srv"
    directory.mkdir(exist_ok=True)
    (directory / "s.crt").write_text(material.server.cert_pem + material.hub_ca.cert_pem)
    (directory / "s.key").write_text(material.server.key_pem)
    (directory / "ca.pem").write_text(client_ca_pem)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(str(directory / "s.crt"), str(directory / "s.key"))
    ctx.load_verify_locations(cafile=str(directory / "ca.pem"))
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.set_alpn_protocols(["h2"])

    async def quiet(reader, writer):
        try:
            await reader.read(1)
            await asyncio.sleep(5)
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(quiet, "127.0.0.1", 0, ssl=ctx)
    return server, server.sockets[0].getsockname()[1]


@pytest.mark.parametrize("kind", ["direct", "hub"])
def test_probe_reports_rejected_client_certificate_under_tls13(tmp_path, kind):
    from tests.daemon.tls_material import peer_material
    material = hub_material() if kind == "hub" else peer_material("takserver", ("peer.example",))
    tls = write_sidecar_tls(tmp_path / "tls", material)

    async def probe(port):
        if kind == "hub":
            return await probe_hub(f"127.0.0.1:{port}", HUB_NAME, tls)
        return await probe_direct(f"127.0.0.1:{port}", material.hub_ca.cert_pem.encode(), tls)

    async def scenario(client_ca_pem):
        server, port = await _tls13_server(material, client_ca_pem, tmp_path)
        try:
            return await probe(port)
        finally:
            server.close()

    rejected = asyncio.run(scenario(ots_material().ca.cert_pem))
    assert rejected["ok"] is False and rejected["ms"] is None
    assert "rejected our client certificate" in rejected["error"] and rejected["rejected"] is True
    accepted = asyncio.run(scenario(material.client_ca.cert_pem))
    assert accepted["ok"] is True and accepted["error"] is None and accepted["ms"] >= 0
    assert "rejected" not in accepted


def test_probe_direct_ms_excludes_accept_wait(tmp_path, monkeypatch):
    from ots_federation_daemon import peer_name
    from tests.daemon.tls_material import peer_material

    async def slow_accept(reader):
        await asyncio.sleep(0.6)
        return None

    monkeypatch.setattr(peer_name, "check_accepted", slow_accept)

    async def scenario():
        material = peer_material("takserver", ("peer.example",))
        tls = write_sidecar_tls(tmp_path / "tls", material)
        server, port, _ = await start_fake_hub(material)
        try:
            return await probe_direct(f"127.0.0.1:{port}", material.hub_ca.cert_pem.encode(), tls)
        finally:
            await server.stop(0)

    result = asyncio.run(scenario())
    assert result["ok"] is True, result
    assert result["ms"] < 400, result
