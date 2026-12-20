"""Skladanie sidecara: konfiguracja, hub, gniazda OTS, kolejki RabbitMQ.

Co 5 s porownujemy pliki w /config, /tls i /users; po zmianie zakladamy
albo usuwamy gniazda i kolejki grup, a przy zmianie listy grup albo
certyfikatu laczymy sie z hubem od nowa. Zaden blad huba, RabbitMQ,
gniazda ani konfiguracji nie konczy procesu (R7).

Dostarczanie do huba jest co najmniej raz: wiadomosc, ktorej hub nie
przyjal (HubUnavailable), wraca do kolejki (nack z requeue), a pobieranie
z kolejki staje. Wznawiamy je, gdy hub znow zglosi polaczenie, albo po
HOLD_AFTER_UNAVAILABLE_S, jesli hub przez caly czas uchodzil za polaczony
(przekroczony limit czasu wysylki). Hub moze wtedy dostac duplikat.

Po kazdym (ponownym) polaczeniu z hubem pobieranie z kolejki rusza dopiero po
FLUSH_HOLD_S. Hub nie przechowuje zdarzen: zalegla kolejka wyslana, zanim
partner wroci do huba, przepada. Partner wraca najpozniej po 15 s (sufit
HUB_DELAYS w backoff.py) plus czas zestawienia TLS, wiec 30 s wystarcza,
gdy obie strony stracily hub naraz. Ruch wyslany, gdy partner nie wrocil i po tym czasie, nadal przepada
w hubie (decyzja kontrolera po e2e zadania 18).

Misje (podprojekt 6, etap 1): grupa z scope.all lub scope.missions w federations.json dostaje
kolejke fed.<grupa>.missions (MissionPipe) i stan w MissionBridge. ROL z huba
idzie do mostu; osobna petla co REFRESH_S porownuje liste misji
administratora OTS (FED_OTS_ADMIN_PASSWORD) z pamiecia mostu. Wylaczenie
missions usuwa kolejke misji i pamiec mostu grupy, ale nie rusza ruchu CoT
ani strumieni huba.

Stage 2: every group has its own link in LinkTable (the hub link is registered
under each hub group; direct links are registered by their own code). Holds
are per group: LinkUnavailable holds only the group whose message failed, and
FLUSH_HOLD_S after a link (re)connects applies only to that link's groups. A
group without a connected link keeps its queue paused without affecting others.

Direct federations: an outbound one gets its own client (HubLink with the pinned
partner CA and the client identity tls.crt/tls.key), rebuilt when the address,
server name, CA or client identity changes. An inbound one is offered to the
FederationServer (server.crt/server.key, FED_SERVER_PORT) as a partner; its
session enters LinkTable through on_state. The server starts once its identity
exists and is retried on every tick (R7). A link that cannot carry ROL at all
(RolUnsupported) makes the program a counted drop, never a held group.
"""

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

import aio_pika

from ots_federation_daemon.backoff import Backoff
from ots_federation_daemon.federations import Scope
from ots_federation_daemon.config import ConfigWatcher, DirectPeer, GroupIdentity, Snapshot
from ots_federation_daemon.diagnostics import certificates, clip, iso, probe_direct, probe_hub
from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.hub_link import HubLink, TlsFiles
from ots_federation_daemon.links import LinkTable, LinkUnavailable, RolUnsupported
from ots_federation_daemon.marti import MartiClient, OtsAdminClient
from ots_federation_daemon.metrics import UNKNOWN_GROUP, Metrics
from ots_federation_daemon.missions import REFRESH_S, MissionBridge
from ots_federation_daemon.names import outgoing_queue, tech_username
from ots_federation_daemon.ots_socket import TechSocket
from ots_federation_daemon.rabbit import DMS_EXCHANGE, PREFETCH, MissionPipe, OutgoingPipe, declare_exchanges
from ots_federation_daemon.router import Router
from ots_federation_daemon.server import FederationServer, InboundPeer

logger = logging.getLogger(__name__)

LOOPBACK = "127.0.0.1"
# po HubUnavailable przy hubie uchodzacym za polaczonego nie pobieramy tyle sekund
HOLD_AFTER_UNAVAILABLE_S = 5.0
# po kazdym polaczeniu z hubem kolejka czeka tyle sekund, az partner tez wroci
FLUSH_HOLD_S = 30.0


class SettingsError(Exception):
    pass


@dataclass
class _DirectClient:
    """An outbound direct link and what it was built from (a change rebuilds it)."""
    key: tuple
    link: object
    task: asyncio.Task


@dataclass(frozen=True)
class Settings:
    env: str
    hub_address: str
    hub_server_name: str
    cot_ssl_port: int
    rabbit_host: str
    rabbit_user: str
    rabbit_password: str = field(repr=False)
    config_dir: Path = Path("/config")
    tls_dir: Path = Path("/tls")
    users_dir: Path = Path("/users")
    poll_seconds: float = 5.0
    # haslo administratora OTS do listy misji (bez niego refresh nic nie robi)
    ots_admin_password: str | None = field(default=None, repr=False)
    ots_admin_username: str = "administrator"
    marti_port: int = 8443
    ots_api_port: int = 8081
    # Poza Kubernetesem (strona zewnetrzna w Docker Compose) procesy OTS stoja w
    # osobnych kontenerach, wiec kazdy ma wlasna nazwe. W podzie zostaje petla zwrotna.
    ots_cot_host: str = LOOPBACK
    ots_marti_host: str = LOOPBACK
    ots_api_host: str = LOOPBACK
    # gRPC server role for partners that dial us; 0 = disabled
    server_port: int = 0
    server_bind: str = "0.0.0.0"

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> "Settings":
        def need(name: str) -> str:
            value = (environ.get(name) or "").strip()
            if not value:
                raise SettingsError(f"brak zmiennej srodowiskowej {name}")
            return value

        def optional_port(name: str, default: int) -> int:
            raw = (environ.get(name) or "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise SettingsError(f"{name} nie jest liczba: {exc}") from exc

        def optional_dir(name: str, default: str) -> Path:
            return Path((environ.get(name) or "").strip() or default)

        def optional_host(name: str) -> str:
            return (environ.get(name) or "").strip() or LOOPBACK

        def admin_password() -> str | None:
            direct = (environ.get("FED_OTS_ADMIN_PASSWORD") or "").strip()
            if direct:
                return direct
            path = (environ.get("FED_OTS_ADMIN_PASSWORD_FILE") or "").strip()
            if not path:
                return None
            try:
                value = Path(path).read_text().strip()
            except OSError as exc:
                raise SettingsError(f"nie moge odczytac FED_OTS_ADMIN_PASSWORD_FILE: {exc}") from exc
            if not value:
                raise SettingsError("FED_OTS_ADMIN_PASSWORD_FILE jest pusty")
            return value

        hub_address = (environ.get("FED_HUB_ADDRESS") or "").strip()
        hub_server_name = (environ.get("FED_HUB_SERVER_NAME") or "").strip()
        if hub_address and not hub_server_name:
            raise SettingsError("FED_HUB_ADDRESS requires FED_HUB_SERVER_NAME")
        server_port = optional_port("FED_SERVER_PORT", 0)
        if not 0 <= server_port <= 65535:
            raise SettingsError(f"FED_SERVER_PORT out of range: {server_port}")
        try:
            port = int(need("FED_OTS_COT_SSL_PORT"))
        except ValueError as exc:
            raise SettingsError(f"FED_OTS_COT_SSL_PORT nie jest liczba: {exc}") from exc
        return cls(
            env=need("FED_ENV_NAME"),
            # "" = no hub (direct links only)
            hub_address=hub_address,
            hub_server_name=hub_server_name if hub_address else "",
            cot_ssl_port=port,
            rabbit_host=need("OTS_RABBITMQ_SERVER_ADDRESS"),
            rabbit_user=need("OTS_RABBITMQ_USERNAME"),
            rabbit_password=need("OTS_RABBITMQ_PASSWORD"),
            config_dir=optional_dir("FED_CONFIG_DIR", "/config"),
            tls_dir=optional_dir("FED_TLS_DIR", "/tls"),
            users_dir=optional_dir("FED_USERS_DIR", "/users"),
            ots_admin_username=(environ.get("FED_OTS_ADMIN_USERNAME") or "").strip() or "administrator",
            ots_admin_password=admin_password(),
            marti_port=optional_port("FED_OTS_MARTI_PORT", 8443),
            ots_api_port=optional_port("FED_OTS_API_PORT", 8081),
            ots_cot_host=optional_host("FED_OTS_COT_SSL_HOST"),
            ots_marti_host=optional_host("FED_OTS_MARTI_HOST"),
            ots_api_host=optional_host("FED_OTS_API_HOST"),
            server_port=server_port,
            server_bind=(environ.get("FED_SERVER_BIND") or "").strip() or "0.0.0.0",
        )


class Sidecar:
    def __init__(self, settings: Settings, metrics: Metrics, *, hub_factory=HubLink,
                 socket_factory=TechSocket, connect_rabbit=aio_pika.connect_robust,
                 clock=time.monotonic, flush_hold: float = FLUSH_HOLD_S,
                 direct_factory=HubLink, server_factory=FederationServer) -> None:
        self._settings = settings
        self._metrics = metrics
        self._socket_factory = socket_factory
        self._connect_rabbit = connect_rabbit
        self._watcher = ConfigWatcher(settings.config_dir, settings.tls_dir, settings.users_dir)
        self.links = LinkTable()
        self.router = Router(settings.env, metrics, link_send=self.links.send,
                             socket_submit=self._submit, bind_dms=self._bind_dms,
                             unbind_dms=self._unbind_dms)
        self._clock = clock
        self._flush_hold = flush_hold
        admin = (OtsAdminClient(settings.ots_admin_password, host=settings.ots_api_host,
                                port=settings.ots_api_port,
                                username=settings.ots_admin_username)
                 if settings.ots_admin_password else None)
        if admin is None:
            logger.warning("Brak FED_OTS_ADMIN_PASSWORD - misje zalozone poza grupa federacji "
                           "wyjda dopiero po t-x-m-n (bez listy co %.0f s)", REFRESH_S)
        marti_host, marti_port = settings.ots_marti_host, settings.marti_port
        self.bridge = MissionBridge(
            settings.env, metrics, link_send_rol=self.links.send_rol,
            marti_factory=lambda group, identity: MartiClient(identity, host=marti_host,
                                                                port=marti_port),
            admin=admin, clock=clock)
        self.router.set_bridge(self.bridge)
        self._mission_pipes: dict[str, MissionPipe] = {}
        self._missions: list[str] = []
        self._last_refresh: float | None = None
        # per-group consumer holds (clock time): after LinkUnavailable and after a link connects
        self._hold_until: dict[str, float] = {}
        self._flush_after: dict[str, float] = {}
        # end of the hub's flush hold, inherited by hub groups added later
        self._hub_flush_after: float | None = None
        self._hub_groups: list[str] = []
        self.hub = (hub_factory(address=settings.hub_address,
                                server_name=settings.hub_server_name,
                                env=settings.env, tls_dir=settings.tls_dir,
                                on_event=self.router.handle_incoming, on_rol=self._on_rol,
                                on_state=self._on_hub_state)
                    if settings.hub_address else None)
        self._direct_factory = direct_factory
        self._server_factory = server_factory
        self._direct_links: dict[str, _DirectClient] = {}
        self._client_warning: str | None = None
        # inbound partners for the server; read on a gRPC thread, so swapped whole, never mutated
        self._partners: Mapping[str, InboundPeer] = MappingProxyType({})
        self._server_identity: tuple[bytes, bytes] | None = None
        self._server_warning: str | None = None
        self.server = None
        self._socket_entries: dict[str, tuple[object, asyncio.Task]] = {}
        self._pipes: dict[str, OutgoingPipe] = {}
        self._channel = None
        self._exchanges = None
        self._active: list[str] = []
        self._configured: list[str] = []
        self._tls_digest: str | None = None
        self._state_dirty = asyncio.Event()
        # ostatnia konfiguracja i glebokosci kolejek dla GET /status
        self._snapshot: Snapshot | None = None
        self._queue_depths: dict[str, int] = {}
        # zakladanie i zamykanie kolejek po kolei (tick, apply i open_rabbit biegna rownolegle)
        self._pipes_lock = asyncio.Lock()

    @property
    def sockets(self) -> dict[str, object]:
        return {group: entry[0] for group, entry in self._socket_entries.items()}

    @property
    def pipes(self) -> dict[str, OutgoingPipe]:
        return dict(self._pipes)

    @property
    def mission_pipes(self) -> dict[str, MissionPipe]:
        return dict(self._mission_pipes)

    async def run(self, stop: asyncio.Event) -> None:
        tasks = [asyncio.create_task(self._rabbit_loop(stop)),
                 asyncio.create_task(self._state_loop())]
        if self.hub is not None:
            tasks.insert(0, asyncio.create_task(self.hub.run()))
        refresh_task = asyncio.create_task(self._refresh_loop(stop))
        try:
            while not stop.is_set():
                try:
                    await self.tick()
                except Exception:
                    logger.exception("Przebieg sidecara nie powiodl sie")
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), self._settings.poll_seconds)
        finally:
            # najpierw misje: petla odswiezania, kolejki misji (zostaja w RabbitMQ), zadania mostu
            refresh_task.cancel()
            await asyncio.gather(refresh_task, return_exceptions=True)
            await self._close_mission_pipes()
            with suppress(Exception):
                await self.bridge.close()
            sockets = [task for _, task in self._socket_entries.values()]
            for task in (*tasks, *sockets):
                task.cancel()
            await asyncio.gather(*tasks, *sockets, return_exceptions=True)
            with suppress(Exception):
                await self.close()
            # ROL odebrany przed zamknieciem huba mogl jeszcze zalozyc zadanie kontrolne
            with suppress(Exception):
                await self.bridge.close()

    async def tick(self) -> None:
        snapshot = self._watcher.poll()
        if snapshot is not None:
            await self.apply(snapshot)
        await self.ensure_server()
        await self._open_missing_pipes()
        # ponawia nieudane wiazania zakresu (roznicowo, bez RPC gdy nic do zrobienia)
        await self._apply_scopes()
        await self.router.expire()
        await self.update_queue_depths()
        # okresowo wyrownujemy konsumentow z polaczeniem huba (np. koniec wstrzymania)
        self._state_dirty.set()

    async def apply(self, snapshot: Snapshot) -> None:
        self._snapshot = snapshot
        for group in snapshot.configured:
            self._metrics.group_ready.labels(group).set(1 if group in snapshot.identities else 0)
        for group in snapshot.missing_identity:
            logger.warning("Grupa %s nie ma tozsamosci w %s - pomijam", group, self._settings.users_dir)
        wanted = snapshot.active
        for group in [g for g in self._active if g not in wanted]:
            await self._drop_group(group, forget=group not in snapshot.configured)
        # grupy bez tozsamosci, ktore teraz wypadly z konfiguracji: ich kolejka
        # zostala przy zamknieciu, wiec usuwamy ja teraz, razem z etykietami metryk
        for group in [g for g in self._configured
                      if g not in snapshot.configured and g not in self._active]:
            await self._delete_queue(group)
            self._metrics.forget_group(group)
        self._configured = list(snapshot.configured)
        # configured: etykiety metryk takze dla grup bez tozsamosci
        self.router.set_groups(wanted, configured=snapshot.configured, aliases=snapshot.aliases)
        self.bridge.aliases = dict(snapshot.aliases)
        direct_labels = {group: tuple(peer.entry.partner_groups) for group, peer in snapshot.direct.items()}
        self.router.set_direct_labels(direct_labels)
        self.bridge.direct_labels = dict(direct_labels)
        await self._apply_outbound(snapshot)
        self._register_hub_link(snapshot.hub_groups)
        self._apply_inbound(snapshot)
        for group in [g for g in (*self._hold_until, *self._flush_after) if g not in wanted]:
            self._hold_until.pop(group, None)
            self._flush_after.pop(group, None)
        self._active = list(wanted)
        # grupy misji sa podzbiorem aktywnych; wylaczenie missions nie rusza ruchu CoT
        missions = list(snapshot.missions)
        for group in [g for g in self._missions if g not in missions]:
            await self._drop_mission_pipe(group)
        self._missions = missions
        self._apply_mission_scopes()
        for group in wanted:
            if group not in self._socket_entries:
                self._start_socket(group, snapshot.identities[group])
        await self._open_missing_pipes()
        await self._apply_scopes()
        tls_changed = self._tls_digest is not None and snapshot.tls_digest != self._tls_digest
        self._tls_digest = snapshot.tls_digest
        # Only hub federations are announced (direct groups never reach the hub).
        # Hub dostaje tez nazwy grup partnera: do nas wysyla zdarzenia z tymi nazwami.
        if self.hub is not None:
            self.hub.configure([*snapshot.hub_groups, *snapshot.aliases], reconnect=tls_changed)
        self._state_dirty.set()

    async def open_rabbit(self):
        settings = self._settings
        connection = await self._connect_rabbit(
            host=settings.rabbit_host, login=settings.rabbit_user, password=settings.rabbit_password)
        try:
            channel = await connection.channel()
            await channel.set_qos(prefetch_count=PREFETCH)
            exchanges = await declare_exchanges(channel)
        except BaseException:
            with suppress(Exception):
                await connection.close()
            raise
        self._exchanges = exchanges
        self._channel = channel
        await self._open_missing_pipes()
        self._state_dirty.set()
        return connection

    # --- direct links ---------------------------------------------------

    def _client_identity(self) -> tuple[bytes, bytes] | None:
        tls = self._settings.tls_dir
        try:
            return (tls / "tls.crt").read_bytes(), (tls / "tls.key").read_bytes()
        except OSError as exc:
            reason = f"Direct federations wait for the client identity {tls}/tls.crt, tls.key: {exc}"
            if reason != self._client_warning:
                logger.warning("%s", reason)
                self._client_warning = reason
            return None

    async def _apply_outbound(self, snapshot: Snapshot) -> None:
        wanted = {group: peer for group, peer in snapshot.direct.items()
                  if peer.entry.direction == "outbound"}
        for group in [g for g in self._direct_links if g not in wanted]:
            await self._close_outbound(group)
        client = self._client_identity() if wanted else None
        if client is not None:
            self._client_warning = None
        for group, peer in wanted.items():
            entry = peer.entry
            key = (entry.partner_address, entry.partner_server_name, peer.ca_pem, client)
            current = self._direct_links.get(group)
            if current is not None and current.key == key:
                current.link.configure([group, *entry.partner_groups])
                continue
            if current is not None:
                logger.info("Outbound federation %s changed, reconnecting", group)
                await self._close_outbound(group)
            if client is not None:
                self._open_outbound(group, peer, key, client)

    def _open_outbound(self, group: str, peer: DirectPeer, key: tuple,
                       client: tuple[bytes, bytes]) -> None:
        entry = peer.entry
        holder: list = []

        def on_state(connected: bool) -> None:
            # a link already replaced or removed no longer speaks for the group
            if holder and self.links.get(group) is holder[0]:
                self._on_link_state(group, connected)

        link = self._direct_factory(
            address=entry.partner_address, server_name=entry.partner_server_name,
            env=self._settings.env, tls=TlsFiles(peer.ca_pem, client[0], client[1]),
            kind="outbound",
            on_event=lambda event: self.router.handle_incoming(event, group=group),
            on_rol=lambda program: self._on_rol(program, group=group),
            on_state=on_state)
        holder.append(link)
        self._hold_until.pop(group, None)
        self._flush_after.pop(group, None)
        self.links.set(group, link)
        link.configure([group, *entry.partner_groups])
        self._direct_links[group] = _DirectClient(key, link, asyncio.create_task(link.run()))
        logger.info("Outbound federation %s: connecting to %s", group, entry.partner_address)

    async def _close_outbound(self, group: str) -> None:
        client = self._direct_links.pop(group)
        if self.links.get(group) is client.link:
            self.links.set(group, None)
            self._hold_until.pop(group, None)
            self._flush_after.pop(group, None)
        client.task.cancel()
        await asyncio.gather(client.task, return_exceptions=True)
        self._state_dirty.set()

    def _apply_inbound(self, snapshot: Snapshot) -> None:
        self._partners = MappingProxyType({
            group: InboundPeer(group, peer.ca_pem, tuple(peer.entry.partner_groups))
            for group, peer in snapshot.direct.items() if peer.entry.direction == "inbound"})
        for group in self.links.groups():
            link = self.links.get(group)
            if getattr(link, "kind", "") == "inbound" and group not in self._partners:
                self.links.set(group, None)
                self._hold_until.pop(group, None)
                self._flush_after.pop(group, None)
        server = self.server
        if server is None:
            return
        self._read_server_identity()
        try:
            # ends sessions of removed federations and of changed CAs
            server.refresh()
        except Exception:
            logger.exception("Federation server refresh failed")
        for group in self._partners:
            if self.links.get(group) is None and server.session(group) is not None:
                self._on_server_state(group, True)

    # --- server role ----------------------------------------------------

    def _read_server_identity(self) -> tuple[bytes, bytes] | None:
        """server.crt (chain) and server.key; the last good pair is kept for the server."""
        tls = self._settings.tls_dir
        try:
            identity = (tls / "server.crt").read_bytes(), (tls / "server.key").read_bytes()
        except OSError:
            return None
        self._server_identity = identity
        return identity

    def _identity(self) -> tuple[bytes, bytes]:
        # called by the server on every TLS handshake (gRPC thread)
        identity = self._server_identity
        if identity is None:
            raise RuntimeError("federation server identity missing")
        return identity

    def _warn_server(self, reason: str) -> None:
        if reason != self._server_warning:
            logger.warning("%s", reason)
            self._server_warning = reason

    async def ensure_server(self) -> None:
        """Starts the server role once its identity exists; never raises (R7)."""
        settings = self._settings
        if settings.server_port <= 0:
            return
        if self.server is not None:
            # a new certificate is served at the next handshake (dynamic credentials)
            self._read_server_identity()
            return
        if self._read_server_identity() is None:
            self._warn_server(f"Federation server not started: {settings.tls_dir}/server.crt "
                              f"or server.key missing, retrying")
            return
        server = self._server_factory(
            bind=settings.server_bind, port=settings.server_port, identity=self._identity,
            partners=lambda: self._partners, on_event=self._on_server_event,
            on_rol=self._on_server_rol, on_state=self._on_server_state, env=settings.env)
        self.server = server
        try:
            await server.start()
        except Exception as exc:
            self.server = None
            self._warn_server(f"Federation server on {settings.server_bind}:{settings.server_port} "
                              f"not started ({type(exc).__name__}: {exc}), retrying")
            with suppress(Exception):
                await server.stop()
            return
        self._server_warning = None

    def _on_server_state(self, group: str, connected: bool) -> None:
        """A server session opened (also a replacement: re-read it) or the group lost it."""
        if connected:
            server = self.server
            session = server.session(group) if server is not None else None
            if session is None or group not in self._partners:
                return
            self.links.set(group, session)
            self._on_link_state(group, True)
            return
        link = self.links.get(group)
        if link is not None and getattr(link, "kind", "") == "inbound":
            self.links.set(group, None)
            self._on_link_state(group, False)

    async def _on_server_event(self, group: str, event: fig_pb2.FederatedEvent) -> None:
        await self.router.handle_incoming(event, group=group)

    async def _on_server_rol(self, group: str, program: fig_pb2.ROL) -> None:
        await self._on_rol(program, group=group)

    async def close(self) -> None:
        """Stops direct clients and the server role."""
        for group in list(self._direct_links):
            await self._close_outbound(group)
        server, self.server = self.server, None
        if server is not None:
            try:
                await server.stop()
            except Exception:
                logger.exception("Stopping the federation server failed")

    def _register_hub_link(self, hub_groups: list[str]) -> None:
        """The hub link serves every active hub group; groups that left the hub lose it."""
        if self.hub is None:
            hub_groups = []
        for group in self._hub_groups:
            if group not in hub_groups and self.links.get(group) is self.hub:
                self.links.set(group, None)
                self._hold_until.pop(group, None)
                self._flush_after.pop(group, None)
        for group in hub_groups:
            if group not in self._hub_groups and self._hub_flush_after is not None:
                self._flush_after[group] = self._hub_flush_after
            self.links.set(group, self.hub)
        self._hub_groups = list(hub_groups)

    def _link_connected(self, group: str) -> bool:
        link = self.links.get(group)
        return link is not None and bool(link.connected)

    def _consumable(self, group: str, now: float) -> bool:
        if not self._link_connected(group):
            return False
        return now >= self._hold_until.get(group, now) and now >= self._flush_after.get(group, now)

    async def sync_consumers(self) -> None:
        connected = self.hub.connected if self.hub is not None else False
        self._metrics.hub_connected.set(1 if connected else 0)
        for group in list(self._active):
            self._metrics.link_connected.labels(group).set(1 if self._link_connected(group) else 0)
        now = self._clock()
        for group, pipe in list(self._pipes.items()):
            try:
                if self._consumable(group, now):
                    await pipe.resume()
                else:
                    await pipe.pause()
            except Exception as exc:
                logger.warning("Kolejka grupy %s: %s", group, exc)
        for group, pipe in list(self._mission_pipes.items()):
            try:
                if self._consumable(group, now):
                    await pipe.resume()
                else:
                    await pipe.pause()
            except Exception as exc:
                logger.warning("Kolejka misji grupy %s: %s", group, exc)

    async def update_queue_depths(self) -> None:
        # metryka dotyczy kolejek fed.<grupa>; kolejki misji nie sa mierzone
        for group, pipe in list(self._pipes.items()):
            try:
                depth = await pipe.depth()
                self._metrics.queue_depth.labels(group).set(depth)
                self._queue_depths[group] = depth
            except Exception as exc:
                logger.warning("Glebokosc kolejki grupy %s: %s", group, exc)

    def status(self) -> dict:
        """Tresc GET /status (spec 2026-12-10, "Sidecar 0.3.5"); certyfikaty czytane za kazdym razem."""
        settings = self._settings
        hub_state = getattr(self.hub, "status", None)
        if self.hub is None:
            hub = {"connected": False}
        else:
            hub = hub_state() if callable(hub_state) else {"connected": bool(self.hub.connected)}
        snapshot = self._snapshot
        entries = snapshot.entries if snapshot is not None else ()
        identities = snapshot.identities if snapshot is not None else {}
        groups = [{
            "group": entry.group,
            "ready": entry.group in identities and entry.group in self._active,
            "missions": bool(entry.scope.all or entry.scope.missions),
            "partnerGroups": list(entry.partner_groups),
            "queueDepth": self._queue_depths.get(entry.group) if entry.group in self._pipes else None,
        } for entry in entries]
        return {
            "env": settings.env,
            "hub": {
                "address": hub.get("address", settings.hub_address),
                "serverName": hub.get("server_name", settings.hub_server_name),
                "connected": bool(hub.get("connected")),
                "connectedSince": iso(hub.get("connected_since")),
                "lastError": hub.get("last_error"),
                "lastErrorAt": iso(hub.get("last_error_at")),
            },
            "groups": groups,
            "links": self._links_status(),
            "certificates": certificates(settings.tls_dir, settings.users_dir,
                                         [entry.group for entry in entries]),
        }

    def _links_status(self) -> dict[str, dict]:
        """Registered links, plus active direct federations that have no link yet."""
        links = self.links.status()
        snapshot = self._snapshot
        for group, peer in (snapshot.direct.items() if snapshot is not None else ()):
            if group not in links:
                links[group] = {"kind": peer.entry.direction, "connected": False}
        return links

    async def probe(self, group: str | None = None) -> dict:
        """Tresc POST /probe: uzgodnienie TLS z hubem tym samym certyfikatem co hub_link.

        With a group: handshake with the partner of that outbound direct federation."""
        settings = self._settings
        if group is not None:
            snapshot = self._snapshot
            peer = snapshot.direct.get(group) if snapshot is not None else None
            if peer is None or peer.entry.direction != "outbound":
                return {"ok": False, "ms": None, "peerSubject": None, "peerNotAfter": None,
                        "error": clip(f"{group} is not an outbound direct federation")}
            return await probe_direct(peer.entry.partner_address, peer.ca_pem, settings.tls_dir)
        if self.hub is None:
            return {"ok": False, "ms": None, "error": "no hub configured",
                    "peerSubject": None, "peerNotAfter": None}
        return await probe_hub(settings.hub_address, settings.hub_server_name, settings.tls_dir)

    async def on_outgoing(self, group: str, message) -> None:
        try:
            key = getattr(message, "routing_key", None) or ""
            await self.router.handle_outgoing(
                group, message.body, from_dms=message.exchange == DMS_EXCHANGE,
                source_group=key[:-len(".OUT")] if key.endswith(".OUT") and key != ".OUT" else None)
        except LinkUnavailable as exc:
            logger.warning("Link of group %s did not accept the message: %s - requeueing it", group, exc)
            self._hold_until[group] = self._clock() + HOLD_AFTER_UNAVAILABLE_S
            pipe = self._pipes.get(group)
            if pipe is not None:
                with suppress(Exception):
                    await pipe.pause()
            with suppress(Exception):
                await message.nack(requeue=True)
            self._state_dirty.set()
            return
        except RolUnsupported as exc:
            logger.info("Link of group %s carries no ROL, message dropped: %s", group, exc)
            self._metrics.drop(group, "rol_unsupported", direction="out")
        except Exception:
            logger.exception("Blad wiadomosci grupy %s - potwierdzam, zeby nie blokowala kolejki", group)
        await message.ack()

    async def on_mission_message(self, group: str, message) -> None:
        """Wiadomosc z kolejki fed.<grupa>.missions; ta sama polityka co on_outgoing."""
        try:
            await self.router.handle_mission_outgoing(group, message.body)
        except LinkUnavailable as exc:
            logger.warning("Link of group %s did not accept the mission message: %s - requeueing it",
                           group, exc)
            self._hold_until[group] = self._clock() + HOLD_AFTER_UNAVAILABLE_S
            pipe = self._mission_pipes.get(group)
            if pipe is not None:
                with suppress(Exception):
                    await pipe.pause()
            with suppress(Exception):
                await message.nack(requeue=True)
            self._state_dirty.set()
            return
        except RolUnsupported as exc:
            logger.info("Link of group %s carries no ROL, mission message dropped: %s", group, exc)
            self._metrics.drop(group, "rol_unsupported", direction="out")
        except Exception:
            logger.exception("Blad wiadomosci misji grupy %s - potwierdzam, zeby nie blokowala kolejki", group)
        await message.ack()

    async def refresh_missions(self) -> None:
        """Lista misji administratora co REFRESH_S; nigdy nie zglasza wyjatku (R7)."""
        if not self._missions:
            return
        now = self._clock()
        if self._last_refresh is not None and now - self._last_refresh < REFRESH_S:
            return
        self._last_refresh = now
        try:
            await self.bridge.refresh()
        except Exception:
            logger.exception("Odswiezenie listy misji nie powiodlo sie")

    async def _refresh_loop(self, stop: asyncio.Event) -> None:
        # osobno od tick(): lista administratora moze czekac na OTS dluzej niz poll_seconds
        while not stop.is_set():
            await self.refresh_missions()
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self._settings.poll_seconds)

    async def _rabbit_loop(self, stop: asyncio.Event) -> None:
        backoff = Backoff()
        while not stop.is_set():
            try:
                connection = await self.open_rabbit()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("RabbitMQ %s: %s", self._settings.rabbit_host, exc)
                self._channel = None
                await asyncio.sleep(backoff.next())
                continue
            try:
                await stop.wait()
            finally:
                with suppress(Exception):
                    await connection.close()
            return

    async def _state_loop(self) -> None:
        while True:
            await self._state_dirty.wait()
            self._state_dirty.clear()
            await self.sync_consumers()

    def _on_hub_state(self, connected: bool) -> None:
        """The hub link's state applies to every hub group."""
        self._hub_flush_after = self._clock() + self._flush_hold if connected else None
        self._set_links_state(self._hub_groups, connected)
        self._metrics.hub_connected.set(1 if connected else 0)

    def _on_link_state(self, group: str, connected: bool) -> None:
        """State change of a direct link serving one group."""
        self._set_links_state([group], connected)

    def _set_links_state(self, groups: list[str], connected: bool) -> None:
        if connected:
            # link is back: instead of the hold after LinkUnavailable, FLUSH_HOLD_S applies,
            # counted from this connection (a drop in between restarts it)
            until = self._clock() + self._flush_hold
            for group in groups:
                self._hold_until.pop(group, None)
                self._flush_after[group] = until
            with suppress(RuntimeError):
                # wake up when the hold ends, without waiting for tick()
                asyncio.get_running_loop().call_later(self._flush_hold, self._state_dirty.set)
        else:
            for group in groups:
                self._flush_after.pop(group, None)
        self._state_dirty.set()

    async def _on_rol(self, program: fig_pb2.ROL, *, group: str | None = None) -> None:
        # handle_rol sam liczy odrzucenia i nie zglasza wyjatkow; to tylko ostatnia zapora
        try:
            if group is None:
                await self.bridge.handle_rol(program)
            else:
                await self.bridge.handle_rol(program, group=group)
        except Exception:
            logger.exception("Nieoczekiwany blad mostu misji przy ROL z huba")
            self._metrics.drop(UNKNOWN_GROUP, "internal", direction="in")

    def _submit(self, group: str, cot: bytes) -> None:
        entry = self._socket_entries.get(group)
        if entry is not None:
            entry[0].submit(cot)

    async def _bind_dms(self, group: str, keys: list[str]) -> None:
        pipe = self._pipes.get(group)
        if pipe is not None:
            await pipe.bind_dms(keys)

    async def _unbind_dms(self, group: str, keys: list[str]) -> None:
        pipe = self._pipes.get(group)
        if pipe is not None:
            await pipe.unbind_dms(keys)

    def _start_socket(self, group: str, identity: GroupIdentity) -> None:
        # host podajemy tylko, gdy jest inny niz petla zwrotna: w podzie wywolanie zostaje bez zmian
        target = {} if self._settings.ots_cot_host == LOOPBACK else {"host": self._settings.ots_cot_host}
        socket = self._socket_factory(
            group, tech_username(group), identity, port=self._settings.cot_ssl_port,
            on_drop=lambda reason, g=group: self._metrics.drop(g, reason, direction="in"), **target)
        self._socket_entries[group] = (socket, asyncio.create_task(socket.run()))

    def _scope_of(self, group: str) -> Scope:
        snapshot = self._snapshot
        for entry in snapshot.entries if snapshot is not None else ():
            if entry.group == group:
                return entry.scope
        return Scope()

    def _apply_mission_scopes(self) -> None:
        """Most misji dostaje tozsamosci i zakresy z biezacego stanu; powtorzenie jest tanie."""
        snapshot = self._snapshot
        if snapshot is None:
            return
        self.bridge.set_groups({group: snapshot.identities[group] for group in self._missions},
                               {entry.group: entry.scope for entry in snapshot.entries},
                               configured=snapshot.configured)

    async def _apply_scopes(self) -> None:
        """Zmiana zakresu dziala od razu: wiazania roznicowo, kolejka zostaje."""
        self._apply_mission_scopes()
        snapshot = self._snapshot
        scopes = {entry.group: entry.scope for entry in snapshot.entries} if snapshot is not None else {}
        self.router.set_scopes(scopes)
        for group, pipe in list(self._pipes.items()):
            try:
                await pipe.set_scope(scopes.get(group, Scope()))
            except Exception as exc:
                logger.warning("Nie moge zmienic zakresu grupy %s: %s", group, exc)

    async def _open_missing_pipes(self) -> None:
        async with self._pipes_lock:
            await self._open_missing_pipes_locked()

    async def _open_missing_pipes_locked(self) -> None:
        if self._channel is None or self._exchanges is None:
            return
        groups_exchange, dms_exchange, missions_exchange = self._exchanges
        for group in list(self._active):
            if group in self._pipes:
                continue
            pipe = OutgoingPipe(self._channel, group, groups_exchange, dms_exchange, self.on_outgoing,
                                scope=self._scope_of(group))
            try:
                await pipe.open()
                directory = self.router.directory(group)
                if directory is not None and directory.dms_keys():
                    await pipe.bind_dms(directory.dms_keys())
            except Exception as exc:
                logger.warning("Nie moge zalozyc kolejki grupy %s: %s", group, exc)
                continue
            self._pipes[group] = pipe
            self._state_dirty.set()
        for group in list(self._missions):
            if group in self._mission_pipes:
                continue
            pipe = MissionPipe(self._channel, group, missions_exchange, self.on_mission_message)
            try:
                await pipe.open()
            except Exception as exc:
                logger.warning("Nie moge zalozyc kolejki misji grupy %s: %s", group, exc)
                continue
            self._mission_pipes[group] = pipe
            self._state_dirty.set()

    async def _drop_mission_pipe(self, group: str) -> None:
        """Wylaczenie missions albo utrata grupy: kolejka fed.<grupa>.missions znika."""
        async with self._pipes_lock:
            pipe = self._mission_pipes.pop(group, None)
            if pipe is None:
                return
            try:
                await pipe.close(delete=True)
            except Exception as exc:
                logger.warning("Nie moge zamknac kolejki misji grupy %s: %s", group, exc)

    async def _close_mission_pipes(self) -> None:
        """Zamykanie sidecara: konczy pobieranie, kolejki misji zostaja w RabbitMQ."""
        async with self._pipes_lock:
            pipes, self._mission_pipes = self._mission_pipes, {}
            for group, pipe in pipes.items():
                try:
                    await pipe.close(delete=False)
                except Exception as exc:
                    logger.warning("Nie moge zamknac kolejki misji grupy %s: %s", group, exc)

    async def _delete_queue(self, group: str) -> None:
        """Usuwa kolejke grupy, ktora nie ma juz OutgoingPipe (przez kanal, jak close)."""
        async with self._pipes_lock:
            if self._channel is None:
                logger.warning("Brak polaczenia z RabbitMQ - kolejka %s zostaje", outgoing_queue(group))
                return
            try:
                await self._channel.queue_delete(outgoing_queue(group), if_unused=False, if_empty=False)
            except Exception as exc:
                logger.warning("Nie moge usunac kolejki grupy %s: %s", group, exc)

    async def _drop_group(self, group: str, *, forget: bool) -> None:
        """Zatrzymuje grupe; forget=True, gdy grupa wypadla z konfiguracji.

        Grupa skonfigurowana, ale bez tozsamosci, zachowuje kolejke w RabbitMQ
        (najwyzej 1000 wiadomosci, 10 minut) - wiadomosci poczekaja na powrot
        tozsamosci. Kolejke usuwamy dopiero, gdy grupa znika z konfiguracji.
        Kolejke misji usuwamy zawsze (misje grupy bez tozsamosci sa wylaczone).
        """
        await self._drop_mission_pipe(group)
        entry = self._socket_entries.pop(group, None)
        if entry is not None:
            entry[1].cancel()
            await asyncio.gather(entry[1], return_exceptions=True)
        async with self._pipes_lock:
            pipe = self._pipes.pop(group, None)
            if pipe is not None:
                try:
                    await pipe.close(delete=forget)
                except Exception as exc:
                    logger.warning("Nie moge zamknac kolejki grupy %s: %s", group, exc)
        if forget:
            self._metrics.forget_group(group)
        else:
            # nikt juz nie pobiera tej kolejki - glebokosc nie jest mierzona
            self._metrics.queue_depth.labels(group).set(0)
