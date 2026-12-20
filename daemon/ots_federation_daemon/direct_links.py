"""Direct federations (stage 2): outbound clients and the server role.

OutboundLinks keeps one client (HubLink with the pinned partner CA and the
client identity tls.crt/tls.key) per outbound direct federation and rebuilds it
when the address, server name, CA or client identity changes. While the client
identity is unreadable, existing clients are kept as they are.

ServerRole runs the FederationServer (server.crt/server.key, FED_SERVER_PORT)
once its identity exists and retries on every ensure() (R7). Inbound partners
are an immutable mapping swapped whole (the server reads it on a gRPC thread).
A session enters LinkTable through on_state; on_state(True) re-reads the
session, so a replacement session takes over the group.

Ordering in Sidecar.apply(): set_partners() first (a group that stopped being
inbound can no longer register a session), then OutboundLinks.apply(), then
sweep() (refresh the server, register existing sessions).
"""

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from types import MappingProxyType
from typing import Awaitable, Callable, Mapping

from ots_federation_daemon.config import DirectPeer, Snapshot
from ots_federation_daemon.hub_link import HubLink, TlsFiles
from ots_federation_daemon.links import LinkTable
from ots_federation_daemon.proto import fig_pb2
from ots_federation_daemon.server import FederationServer, InboundPeer

logger = logging.getLogger(__name__)

OnEvent = Callable[[fig_pb2.FederatedEvent, str], Awaitable[None]]
OnRol = Callable[[fig_pb2.ROL, str], Awaitable[None]]


@dataclass
class _DirectClient:
    """An outbound direct link and what it was built from (a change rebuilds it)."""
    key: tuple
    link: object
    task: asyncio.Task


class OutboundLinks:
    def __init__(self, *, settings, links: LinkTable,
                 on_link_state: Callable[[str, bool], None],
                 forget_holds: Callable[[str], None],
                 on_event: OnEvent, on_rol: OnRol, factory=HubLink) -> None:
        self._settings = settings
        self._links = links
        self._on_link_state = on_link_state
        self._forget_holds = forget_holds
        self._on_event = on_event
        self._on_rol = on_rol
        self._factory = factory
        self._clients: dict[str, _DirectClient] = {}
        self._client_warning: str | None = None

    def __contains__(self, group: str) -> bool:
        return group in self._clients

    def _client_identity(self) -> tuple[bytes, bytes] | None:
        tls = self._settings.tls_dir
        try:
            identity = (tls / "tls.crt").read_bytes(), (tls / "tls.key").read_bytes()
        except OSError as exc:
            reason = f"Direct federations wait for the client identity {tls}/tls.crt, tls.key: {exc}"
            if reason != self._client_warning:
                logger.warning("%s", reason)
                self._client_warning = reason
            return None
        self._client_warning = None
        return identity

    async def apply(self, snapshot: Snapshot) -> None:
        wanted = {group: peer for group, peer in snapshot.direct.items()
                  if peer.entry.direction == "outbound"}
        for group in [g for g in self._clients if g not in wanted]:
            await self._close(group)
        client = self._client_identity() if wanted else None
        for group, peer in wanted.items():
            try:
                await self._apply_one(group, peer, client)
            except Exception:
                logger.exception("Outbound federation %s could not be set up", group)

    async def _apply_one(self, group: str, peer: DirectPeer, client: tuple[bytes, bytes] | None) -> None:
        entry = peer.entry
        current = self._clients.get(group)
        if current is not None and client is None:
            # client identity unreadable for now: keep the running link
            client = current.key[3]
        key = (entry.partner_address, entry.partner_server_name, peer.ca_pem, client)
        if current is not None and current.key == key:
            if self._links.get(group) is not current.link:
                # something else took the group meanwhile: the client is still its link
                self._links.set(group, current.link)
                if current.link.connected:
                    self._on_link_state(group, True)
            current.link.configure([group, *entry.partner_groups])
            return
        if current is not None:
            logger.info("Outbound federation %s changed, reconnecting", group)
            await self._close(group)
        if client is not None:
            self._open(group, peer, key, client)

    def _open(self, group: str, peer: DirectPeer, key: tuple, client: tuple[bytes, bytes]) -> None:
        entry = peer.entry
        holder: list = []

        def on_state(connected: bool) -> None:
            # a link already replaced or removed no longer speaks for the group
            if holder and self._links.get(group) is holder[0]:
                self._on_link_state(group, connected)

        link = self._factory(
            address=entry.partner_address, server_name=entry.partner_server_name,
            env=self._settings.env, tls=TlsFiles(peer.ca_pem, client[0], client[1]),
            kind="outbound",
            on_event=lambda event: self._on_event(event, group),
            on_rol=lambda program: self._on_rol(program, group),
            on_state=on_state)
        holder.append(link)
        self._forget_holds(group)
        self._links.set(group, link)
        link.configure([group, *entry.partner_groups])
        self._clients[group] = _DirectClient(key, link, asyncio.create_task(link.run()))
        logger.info("Outbound federation %s: connecting to %s", group, entry.partner_address)

    async def _close(self, group: str) -> None:
        client = self._clients.pop(group)
        if self._links.get(group) is client.link:
            self._links.set(group, None)
            self._forget_holds(group)
        client.task.cancel()
        await asyncio.gather(client.task, return_exceptions=True)

    async def close(self) -> None:
        for group in list(self._clients):
            await self._close(group)


class ServerRole:
    def __init__(self, *, settings, links: LinkTable,
                 on_link_state: Callable[[str, bool], None],
                 forget_holds: Callable[[str], None],
                 on_event: OnEvent, on_rol: OnRol,
                 is_outbound: Callable[[str], bool] = lambda group: False,
                 factory=FederationServer) -> None:
        self._settings = settings
        self._links = links
        self._on_link_state = on_link_state
        self._forget_holds = forget_holds
        self._on_event = on_event
        self._on_rol = on_rol
        self._is_outbound = is_outbound
        self._factory = factory
        # inbound partners; read on a gRPC thread, so swapped whole, never mutated
        self._partners: Mapping[str, InboundPeer] = MappingProxyType({})
        self._identity_pair: tuple[bytes, bytes] | None = None
        self._warning: str | None = None
        self.server = None

    @property
    def partners(self) -> Mapping[str, InboundPeer]:
        return self._partners

    def set_partners(self, snapshot: Snapshot) -> None:
        """Inbound federations only; inbound links of groups that are gone leave LinkTable."""
        self._partners = MappingProxyType({
            group: InboundPeer(group, peer.ca_pem, tuple(peer.entry.partner_groups))
            for group, peer in snapshot.direct.items() if peer.entry.direction == "inbound"})
        for group in self._links.groups():
            link = self._links.get(group)
            if getattr(link, "kind", "") == "inbound" and group not in self._partners:
                self._links.set(group, None)
                self._forget_holds(group)

    def sweep(self) -> None:
        """After a partner change: end stale sessions, register the live ones."""
        server = self.server
        if server is None:
            return
        self._read_identity()
        try:
            server.refresh()
        except Exception:
            logger.exception("Federation server refresh failed")
        for group in self._partners:
            if self._links.get(group) is None and server.session(group) is not None:
                self.on_state(group, True)

    def _read_identity(self) -> tuple[bytes, bytes] | None:
        """server.crt (chain) and server.key; the last good pair is kept for the server."""
        tls = self._settings.tls_dir
        try:
            identity = (tls / "server.crt").read_bytes(), (tls / "server.key").read_bytes()
        except OSError:
            return None
        self._identity_pair = identity
        return identity

    def identity(self) -> tuple[bytes, bytes]:
        # called by the server on every TLS handshake (gRPC thread)
        identity = self._identity_pair
        if identity is None:
            raise RuntimeError("federation server identity missing")
        return identity

    def _warn(self, reason: str) -> None:
        if reason != self._warning:
            logger.warning("%s", reason)
            self._warning = reason

    async def ensure(self) -> None:
        """Starts the server once its identity exists; never raises (R7)."""
        settings = self._settings
        if settings.server_port <= 0:
            return
        if self.server is not None:
            # a new certificate is served at the next handshake (dynamic credentials)
            self._read_identity()
            return
        if self._read_identity() is None:
            self._warn(f"Federation server not started: {settings.tls_dir}/server.crt "
                       f"or server.key missing, retrying")
            return
        server = self._factory(
            bind=settings.server_bind, port=settings.server_port, identity=self.identity,
            partners=lambda: self._partners, on_event=self.on_event, on_rol=self.on_rol,
            on_state=self.on_state, env=settings.env)
        self.server = server
        try:
            await server.start()
        except Exception as exc:
            self.server = None
            self._warn(f"Federation server on {settings.server_bind}:{settings.server_port} "
                       f"not started ({type(exc).__name__}: {exc}), retrying")
            with suppress(Exception):
                await server.stop()
            return
        self._warning = None

    def on_state(self, group: str, connected: bool) -> None:
        """A session opened (also a replacement: re-read it) or the group lost it."""
        if connected:
            server = self.server
            session = server.session(group) if server is not None else None
            if session is None or group not in self._partners or self._is_outbound(group):
                return
            self._links.set(group, session)
            self._on_link_state(group, True)
            return
        link = self._links.get(group)
        if link is not None and getattr(link, "kind", "") == "inbound":
            self._links.set(group, None)
            self._on_link_state(group, False)

    async def on_event(self, group: str, event: fig_pb2.FederatedEvent) -> None:
        await self._on_event(event, group)

    async def on_rol(self, group: str, program: fig_pb2.ROL) -> None:
        await self._on_rol(program, group)

    async def stop(self) -> None:
        server, self.server = self.server, None
        if server is not None:
            try:
                await server.stop()
            except Exception:
                logger.exception("Stopping the federation server failed")
