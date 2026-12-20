import asyncio

from ots_federation_daemon.backoff import Backoff
from ots_federation_daemon.convert import parse_event
from ots_federation_daemon.ots_socket import TechSocket, hello_event, ping_event
from tests.daemon.fake_hub import wait_until
from tests.daemon.fake_ots import FakeOts, free_port
from tests.daemon.tls_material import ots_material, write_identity

USER = "fed_FED_AAAA"


def make_socket(tmp_path, port, drops, **kwargs):
    identity = write_identity(tmp_path / "users", ots_material(USER))
    return TechSocket("FED-AAAA", USER, identity, port=port, on_drop=drops.append,
                      backoff=Backoff((0.1,)), **kwargs)


def test_hello_event_creates_contact_addressed_to_itself():
    root = parse_event(hello_event(USER, 1_790_762_400_000))
    assert root.get("uid") == USER
    assert root.find("detail/contact").get("callsign") == USER
    assert root.find("detail/marti/dest").get("callsign") == USER


def test_ping_event_is_t_x_c_t():
    root = parse_event(ping_event(USER, 1_790_762_400_000))
    assert root.get("type") == "t-x-c-t"
    assert root.get("uid").endswith("ping")


def test_sends_hello_first_then_submitted_events(tmp_path):
    async def scenario():
        port = free_port()
        ots = FakeOts(ots_material(USER))
        await ots.start(port)
        sock = make_socket(tmp_path, port, [])
        task = asyncio.create_task(sock.run())
        try:
            await wait_until(lambda: sock.connected)
            sock.submit(b'<event uid="in-1"></event>')
            sock.submit(b'<event uid="in-2"></event>')
            await wait_until(lambda: len(ots.connections) == 1 and len(ots.events()) == 3)
            assert [e.get("uid") for e in ots.events()] == [USER, "in-1", "in-2"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await ots.stop()

    asyncio.run(scenario())


def test_buffers_while_ots_is_down_and_drops_oldest(tmp_path):
    async def scenario():
        port = free_port()
        drops = []
        sock = make_socket(tmp_path, port, drops)
        task = asyncio.create_task(sock.run())
        ots = FakeOts(ots_material(USER))
        try:
            for i in range(105):
                sock.submit(f'<event uid="in-{i}"></event>'.encode())
            assert drops == ["buffer"] * 5
            await ots.start(port)
            await wait_until(lambda: ots.connections and len(ots.events()) == 101, timeout=15)
            uids = [e.get("uid") for e in ots.events()]
            assert uids[0] == USER and uids[1] == "in-5" and uids[-1] == "in-104"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if ots.server is not None:
                await ots.stop()

    asyncio.run(scenario())


def test_pings_and_reconnects_after_ots_closes(tmp_path):
    async def scenario():
        port = free_port()
        ots = FakeOts(ots_material(USER))
        await ots.start(port)
        sock = make_socket(tmp_path, port, [], ping_interval=0.2)
        task = asyncio.create_task(sock.run())
        try:
            await wait_until(lambda: ots.connections and any(
                e.get("type") == "t-x-c-t" for e in ots.events(0)))
            ots.writers[0].close()
            await wait_until(lambda: len(ots.connections) == 2 and ots.events(1))
            assert ots.events(1)[0].get("uid") == USER
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await ots.stop()

    asyncio.run(scenario())


class SlowWriter:
    """Zapis, ktorego drain() czeka na zwolnienie (albo wisi bez konca)."""

    def __init__(self, release=None) -> None:
        self.release = release
        self.written: list[bytes] = []

    def write(self, data) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        await (self.release.wait() if self.release else asyncio.sleep(3600))


def test_overflow_during_slow_drain_does_not_lose_unsent_event(tmp_path):
    async def scenario():
        drops = []
        sock = make_socket(tmp_path, 1, drops)
        release = asyncio.Event()
        writer = SlowWriter(release)
        for i in range(100):
            sock.submit(f'<event uid="in-{i}"></event>'.encode())
        flush = asyncio.create_task(sock._flush(writer))
        await wait_until(lambda: len(writer.written) == 1)
        # drain wisi na in-0 (juz wyslane); trzy nowe zdarzenia przepelniaja bufor
        for i in range(100, 103):
            sock.submit(f'<event uid="in-{i}"></event>'.encode())
        release.set()
        await wait_until(lambda: not sock._buffer)
        flush.cancel()
        await asyncio.gather(flush, return_exceptions=True)
        sent = [parse_event(d).get("uid") for d in writer.written]
        lost = {f"in-{i}" for i in range(103)} - set(sent)
        assert sent[0] == "in-0" and "in-3" in sent and "in-102" in sent
        assert lost == {"in-1", "in-2"}  # dokladnie te, ktore policzono jako drop
        assert drops == ["buffer"] * 2

    asyncio.run(scenario())


class FailingWriter(SlowWriter):
    """drain() czeka na zwolnienie i konczy sie bledem zerwanego gniazda."""

    async def drain(self) -> None:
        await self.release.wait()
        raise ConnectionResetError("zerwane")


def test_failed_write_keeps_event_and_counts_every_loss(tmp_path):
    async def scenario():
        drops = []
        sock = make_socket(tmp_path, 1, drops)
        release = asyncio.Event()
        for i in range(3):
            sock.submit(f'<event uid="in-{i}"></event>'.encode())
        flush = asyncio.create_task(sock._flush(FailingWriter(release)))
        await wait_until(lambda: len(sock._buffer) == 2)  # in-0 zdjete do zapisu
        release.set()
        await asyncio.gather(flush, return_exceptions=True)
        # zapis nie doszedl: wszystkie trzy zdarzenia czekaja, w kolejnosci
        uids = [parse_event(d).get("uid") for d in sock._buffer]
        assert uids == ["in-0", "in-1", "in-2"]
        assert drops == []
        # po ponownym polaczeniu pierwsze poleci to samo zdarzenie
        writer = SlowWriter(asyncio.Event())
        writer.release.set()
        retry = asyncio.create_task(sock._flush(writer))
        await wait_until(lambda: len(writer.written) == 3)
        retry.cancel()
        await asyncio.gather(retry, return_exceptions=True)
        assert parse_event(writer.written[0]).get("uid") == "in-0"

    asyncio.run(scenario())


def test_stalled_ots_triggers_reconnect(tmp_path):
    async def scenario():
        port = free_port()
        ots = FakeOts(ots_material(USER))
        ots.stalled = True
        await ots.start(port)
        sock = make_socket(tmp_path, port, [], ping_interval=0.2)
        task = asyncio.create_task(sock.run())
        try:
            for i in range(100):
                sock.submit(b"<event uid=\"big\">" + b"x" * 4_000_000 + b"</event>")
            await wait_until(lambda: len(ots.connections) >= 2, timeout=20)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            ots.stalled = False
            await ots.stop()

    asyncio.run(scenario())


class CountingBackoff(Backoff):
    def __init__(self) -> None:
        super().__init__((0.05,))
        self.resets = 0

    def reset(self) -> None:
        self.resets += 1
        super().reset()


def run_short_session(tmp_path, stable_after, lifetime):
    async def scenario():
        port = free_port()
        ots = FakeOts(ots_material(USER))
        await ots.start(port)
        backoff = CountingBackoff()
        identity = write_identity(tmp_path / "users", ots_material(USER))
        sock = TechSocket("FED-AAAA", USER, identity, port=port, backoff=backoff,
                          stable_after=stable_after)
        task = asyncio.create_task(sock.run())
        try:
            await wait_until(lambda: sock.connected)
            await asyncio.sleep(lifetime)
            ots.writers[0].close()
            await wait_until(lambda: not sock.connected)
            await asyncio.sleep(0.1)
            return backoff.resets
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await ots.stop()

    return asyncio.run(scenario())


def test_backoff_resets_only_after_stable_session(tmp_path):
    assert run_short_session(tmp_path, stable_after=30.0, lifetime=0.2) == 0
    assert run_short_session(tmp_path, stable_after=0.2, lifetime=0.4) >= 1


def test_server_cert_from_foreign_ca_is_refused(tmp_path):
    async def scenario():
        port = free_port()
        ots = FakeOts(ots_material("fed_FED_BBBB"))  # inne CA niz w tozsamosci
        await ots.start(port)
        sock = make_socket(tmp_path, port, [])
        task = asyncio.create_task(sock.run())
        seen = []
        try:
            for _ in range(10):
                seen.append(sock.connected)
                await asyncio.sleep(0.05)
            assert not any(seen)
            assert not any(ots.connections)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await ots.stop()

    asyncio.run(scenario())
