"""Polaczenie sidecara z hubem Federation v2 (grpc.aio).

Kolejnosc i parametry z tests/e2e/fedprobe.py, sprawdzone na hubie
5.7-RELEASE-14: lancuch certyfikat+CA w tls.crt, Subscription.version z
major > 0 (inaczej HealthCheck wisi), najpierw strumienie, potem czekanie
na SERVING, HealthCheck co 5 s (hub zrywa klienta po 15 s ciszy).

Hub restartuje serwer v2 przy kazdym usunieciu CA i zrywa wtedy wszystkie
polaczenia. Petla run() laczy sie od nowa z rosnacym odstepem i nigdy sie
nie konczy (R7).

Na potrzeby diagnostyki (GET /status) HubLink pamieta czas ostatniego
polaczenia i ostatni blad (status()); nie zmienia to sposobu laczenia.
"""

import asyncio
import logging
import time
import uuid
from pathlib import Path
from dataclasses import dataclass
from typing import Awaitable, Callable, Sequence

import grpc

from ots_federation_daemon.proto import fig_pb2, fig_pb2_grpc
from ots_federation_daemon.backoff import HUB_DELAYS, Backoff
from ots_federation_daemon.links import LinkUnavailable
from ots_federation_daemon.names import server_id, sidecar_common_name
from ots_federation_daemon.peer_name import discover_server_name

logger = logging.getLogger(__name__)

HEALTH_INTERVAL_S = 5.0
SERVING_TIMEOUT_S = 15.0
SEND_TIMEOUT_S = 30.0
# Odstep ponowien wraca do 1 s dopiero po sesji dluzszej niz ta liczba sekund.
# Hub, ktory zrywa zaraz po SERVING, nie wywola wtedy burzy polaczen co 1 s.
STABLE_SESSION_S = 30.0
# Limit odbioru jednej wiadomosci gRPC: zdarzenie ma najwyzej 256 KiB XML (D11),
# reszta to zapas na pola GeoEvent. gRPC sprawdza limit po rozpakowaniu gzip,
# wiec mala, dobrze skompresowana wiadomosc nie rozdmucha pamieci
# (test_oversized_incoming_event_is_refused_even_when_compressed). Za duza
# wiadomosc konczy strumien bledem RESOURCE_EXHAUSTED, a run() laczy sie od nowa.
MAX_RECEIVE_BYTES = 1024 * 1024
VERSION = fig_pb2.TakServerVersion(major=5, minor=7, patch=14, variant="ots-federation")


class HubUnavailable(LinkUnavailable):
    """Hub nie jest polaczony - wiadomosc trzeba oddac do kolejki."""


@dataclass(frozen=True)
class TlsFiles:
    """In-memory TLS material (direct links); the hub path reads tls_dir instead."""
    root_ca: bytes
    cert_chain: bytes
    key: bytes


class HubLink:
    """Federation v2 client session. Serves the hub and, with TlsFiles and
    an empty server_name, a direct outbound link to a partner TAK Server."""

    def __init__(self, *, address: str, server_name: str, env: str, tls_dir: Path | None = None,
                 tls: TlsFiles | None = None, kind: str = "hub",
                 on_event: Callable[[fig_pb2.FederatedEvent], Awaitable[None]],
                 on_rol: Callable[[fig_pb2.ROL], Awaitable[None]] | None = None,
                 on_state: Callable[[bool], None] = lambda connected: None,
                 health_interval: float = HEALTH_INTERVAL_S,
                 serving_timeout: float = SERVING_TIMEOUT_S,
                 backoff: Backoff | None = None,
                 stable_after: float = STABLE_SESSION_S,
                 wall_clock=time.time) -> None:
        self._address = address
        self._server_name = server_name
        self._resolved_name = ""
        self._env = env
        if tls is None and tls_dir is None:
            raise ValueError("either tls or tls_dir is required")
        self._tls_dir = Path(tls_dir) if tls_dir is not None else None
        self._tls = tls
        self.kind = kind
        self._on_event = on_event
        self._on_rol = on_rol
        self._on_state = on_state
        self._health_interval = health_interval
        self._serving_timeout = serving_timeout
        self._backoff = backoff or Backoff(HUB_DELAYS)
        self._stable_after = stable_after
        self._groups: tuple[str, ...] = ()
        self._changed = asyncio.Event()
        self._queue: asyncio.Queue | None = None
        self._rol_queue: asyncio.Queue | None = None
        self._connected = False
        self._uid = str(uuid.uuid4())
        self._wall_clock = wall_clock
        self._connected_since: float | None = None
        self._last_error: str | None = None
        self._last_error_at: float | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def address(self) -> str:
        return self._address

    @property
    def server_name(self) -> str:
        return self._server_name or self._resolved_name

    def status(self) -> dict:
        """Stan polaczenia dla diagnostyki; czasy jako czas uniksowy albo None."""
        return {"address": self._address, "server_name": self.server_name,
                "connected": self._connected, "connected_since": self._connected_since,
                "last_error": self._last_error, "last_error_at": self._last_error_at}

    def _record_error(self, text: str) -> None:
        self._last_error = text
        self._last_error_at = self._wall_clock()

    @property
    def groups(self) -> tuple[str, ...]:
        return self._groups

    def configure(self, groups: Sequence[str], *, reconnect: bool = False) -> None:
        wanted = tuple(sorted(set(groups)))
        if wanted != self._groups or reconnect:
            self._groups = wanted
            self._changed.set()

    async def send(self, event: fig_pb2.FederatedEvent, *, timeout: float = SEND_TIMEOUT_S) -> None:
        """Wraca, gdy zdarzenie trafilo do strumienia gRPC. Inaczej HubUnavailable.

        Po HubUnavailable z przekroczenia limitu czasu zdarzenie zostaje w
        kolejce sesji i moze jeszcze wyjsc do huba. Wywolujacy oddaje je do
        RabbitMQ, wiec hub moze dostac je dwa razy (co najmniej raz, nie
        dokladnie raz).
        """
        queue = self._queue
        if queue is None or not self._connected:
            raise HubUnavailable("hub niepolaczony")
        done = asyncio.get_running_loop().create_future()
        await queue.put((event, done))
        try:
            await asyncio.wait_for(done, timeout)
        except TimeoutError as exc:
            raise HubUnavailable("hub nie przyjal zdarzenia w limicie czasu") from exc

    async def send_rol(self, program: fig_pb2.ROL, *, timeout: float = SEND_TIMEOUT_S) -> None:
        """Jak send(), ale do strumienia ServerROLStream (spec podprojektu 6, F5)."""
        queue = self._rol_queue
        if queue is None or not self._connected:
            raise HubUnavailable("hub niepolaczony")
        done = asyncio.get_running_loop().create_future()
        await queue.put((program, done))
        try:
            await asyncio.wait_for(done, timeout)
        except TimeoutError as exc:
            raise HubUnavailable("hub nie przyjal ROL w limicie czasu") from exc

    async def run(self) -> None:
        while True:
            if not self._groups:
                await self._changed.wait()
                self._changed.clear()
                continue
            self._changed.clear()
            try:
                await self._session(self._groups)
            except asyncio.CancelledError:
                raise
            except grpc.aio.AioRpcError as exc:
                logger.warning("%s %s: %s: %s", self._log_prefix, self._address,
                               exc.code(), exc.details())
                self._record_error(f"{exc.code()}: {exc.details()}")
            except Exception as exc:
                logger.warning("%s %s: %s", self._log_prefix, self._address, exc)
                self._record_error(f"{type(exc).__name__}: {exc}")
            if self._changed.is_set():
                continue
            try:
                await asyncio.wait_for(self._changed.wait(), self._backoff.next())
            except TimeoutError:
                pass

    @property
    def _log_prefix(self) -> str:
        return "Polaczenie z hubem" if self.kind == "hub" else "Connection to partner"

    def _notify(self, value: bool) -> None:
        # Blad w callbacku (np. metryki) nie moze zerwac ani zablokowac sesji.
        try:
            self._on_state(value)
        except Exception:
            logger.exception("%s %s: error handling a state change", self._log_prefix, self._address)

    async def _session(self, groups: tuple[str, ...]) -> None:
        tls = self._tls or TlsFiles(
            root_ca=(self._tls_dir / "hub-ca.pem").read_bytes(),
            cert_chain=(self._tls_dir / "tls.crt").read_bytes(),
            key=(self._tls_dir / "tls.key").read_bytes())
        if not self._server_name:
            host, _, port = self._address.rpartition(":")
            self._resolved_name = await discover_server_name(
                host.strip("[]"), int(port), tls.root_ca, tls.cert_chain, tls.key)
        creds = grpc.ssl_channel_credentials(
            root_certificates=tls.root_ca, private_key=tls.key, certificate_chain=tls.cert_chain)
        channel = grpc.aio.secure_channel(
            self._address, creds,
            options=[("grpc.ssl_target_name_override", self.server_name),
                     ("grpc.max_receive_message_length", MAX_RECEIVE_BYTES)],
            compression=grpc.Compression.Gzip)
        queue: asyncio.Queue = asyncio.Queue()
        rol_queue: asyncio.Queue = asyncio.Queue()
        stop = asyncio.Event()
        tasks: list[asyncio.Task] = []
        loop = asyncio.get_running_loop()
        connected_at: float | None = None
        try:
            stub = fig_pb2_grpc.FederatedChannelStub(channel)
            subscription = fig_pb2.Subscription(
                identity=fig_pb2.Identity(
                    name=sidecar_common_name(self._env), uid=self._uid,
                    serverId=server_id(self._env), type=fig_pb2.Identity.FEDERATION_TAK_CLIENT),
                version=VERSION)
            groups_in = stub.ServerFederateGroupsStream(subscription)
            events_in = stub.ClientEventStream(subscription)
            tasks.append(asyncio.create_task(self._drain(groups_in)))
            tasks.append(asyncio.create_task(self._read(events_in)))
            tasks.append(asyncio.create_task(
                self._finish(stub.ClientFederateGroupsStream(self._announce(groups, stop)))))
            tasks.append(asyncio.create_task(
                self._finish(stub.ServerEventStream(self._pump(queue, stop)))))
            # Strumienie ROL otwieramy przed SERVING, zeby po SERVING zaden ROL nie przepadl.
            tasks.append(asyncio.create_task(self._read_rol(stub.ClientROLStream(subscription))))
            tasks.append(asyncio.create_task(
                self._finish(stub.ServerROLStream(self._pump(rol_queue, stop)))))
            await self._wait_serving(stub, tasks)
            self._queue = queue
            self._rol_queue = rol_queue
            self._connected = True
            self._connected_since = self._wall_clock()
            connected_at = loop.time()
            self._notify(True)
            if self.kind == "hub":
                logger.info("Polaczono z hubem %s, grupy: %s", self._address, ", ".join(groups))
            else:
                logger.info("Connected to partner %s, groups: %s", self._address, ", ".join(groups))
            tasks.append(asyncio.create_task(self._health(stub)))
            changed = asyncio.create_task(self._changed.wait())
            try:
                done, _ = await asyncio.wait([*tasks, changed], return_when=asyncio.FIRST_COMPLETED)
            finally:
                changed.cancel()
            for task in done:
                if task is changed:
                    return
                error = task.exception()
                raise error if error is not None else ConnectionError("hub zamknal strumien")
        finally:
            # Najpierw sprzatanie, potem powiadomienie - callback nie moze go pominac.
            self._queue = None
            self._rol_queue = None
            was_connected, self._connected = self._connected, False
            self._connected_since = None
            stop.set()
            while not queue.empty():
                _, done_future = queue.get_nowait()
                if not done_future.done():
                    done_future.set_exception(HubUnavailable("polaczenie z hubem zerwane"))
            while not rol_queue.empty():
                _, done_future = rol_queue.get_nowait()
                if not done_future.done():
                    done_future.set_exception(HubUnavailable("polaczenie z hubem zerwane"))
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await channel.close()
            if connected_at is not None and loop.time() - connected_at >= self._stable_after:
                self._backoff.reset()
            if was_connected:
                self._notify(False)

    async def _wait_serving(self, stub, tasks) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._serving_timeout
        last = "brak odpowiedzi"
        while loop.time() < deadline:
            for task in tasks:
                if task.done():
                    error = task.exception()
                    raise error if error is not None else ConnectionError("strumien zamkniety przed SERVING")
            try:
                health = await stub.HealthCheck(
                    fig_pb2.ClientHealth(status=fig_pb2.ClientHealth.SERVING), timeout=3.0)
            except grpc.aio.AioRpcError as exc:
                if exc.code() == grpc.StatusCode.UNAVAILABLE:
                    raise
                last = f"{exc.code()}: {exc.details()}"
            else:
                if health.status == fig_pb2.ServerHealth.SERVING:
                    return
                last = f"status {health.status}"
            await asyncio.sleep(0.5)
        raise ConnectionError(f"hub nie zglosil SERVING w {self._serving_timeout:.0f} s: {last}")

    async def _health(self, stub) -> None:
        while True:
            await asyncio.sleep(self._health_interval)
            try:
                await stub.HealthCheck(fig_pb2.ClientHealth(status=fig_pb2.ClientHealth.SERVING),
                                       timeout=self._health_interval)
            except grpc.aio.AioRpcError as exc:
                if exc.code() == grpc.StatusCode.UNAVAILABLE:
                    raise
                logger.warning("%s %s: HealthCheck %s", self._log_prefix, self._address, exc.code())

    @staticmethod
    async def _drain(stream) -> None:
        async for _ in stream:
            pass

    async def _read(self, stream) -> None:
        async for event in stream:
            try:
                await self._on_event(event)
            except Exception:
                logger.exception("%s %s: error handling an event", self._log_prefix, self._address)

    async def _read_rol(self, stream) -> None:
        async for program in stream:
            if self._on_rol is None:
                continue
            try:
                await self._on_rol(program)
            except Exception:
                logger.exception("%s %s: error handling a ROL", self._log_prefix, self._address)

    @staticmethod
    async def _finish(call) -> None:
        await call

    @staticmethod
    async def _announce(groups: tuple[str, ...], stop: asyncio.Event):
        yield fig_pb2.FederateGroups(federateGroups=list(groups))
        await stop.wait()

    @staticmethod
    async def _pump(queue: asyncio.Queue, stop: asyncio.Event):
        """Zdarzenia do ServerEventStream; konczy sie sam, gdy sesja ustawi stop.

        Czekamy na queue.get() albo stop, nie na samo queue.get(): generator
        zawieszony w queue.get() po zamknieciu kanalu zostawial w grpc.aio
        wiszace zadanie _consume_request_iterator. GC niszczyl je przy
        ponownym polaczeniu ("Task was destroyed but it is pending") i probowal
        zamknac generator w trakcie await ("aclose(): asynchronous generator
        is already running").
        """
        while not stop.is_set():
            getter = asyncio.ensure_future(queue.get())
            stopper = asyncio.ensure_future(stop.wait())
            try:
                await asyncio.wait({getter, stopper}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                stopper.cancel()
                if not getter.done():
                    getter.cancel()
            if not getter.done() or getter.cancelled():
                return
            event, done = getter.result()
            if stop.is_set():
                # sesja juz sie konczy - zdarzenie nie wyjdzie, wywolujacy odda je do kolejki
                if not done.done():
                    done.set_exception(HubUnavailable("polaczenie z hubem zerwane"))
                return
            try:
                yield event
            except GeneratorExit:
                if not done.done():
                    done.set_exception(HubUnavailable("polaczenie z hubem zerwane"))
                raise
            if not done.done():
                done.set_result(None)
