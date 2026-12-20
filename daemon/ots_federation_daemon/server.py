"""Federation v2 server role: inbound direct federations (stage 2).

A partner TAK Server or OTS connects to us with mTLS. TLS trusts the union of
every inbound partner's pinned CA bundle; grpc.dynamic_ssl_server_credentials
rebuilds that trust on each handshake, so a new partner is accepted without a
restart. With no partners the server still listens, but its client roots are a
throwaway CA whose key is never kept, so every client is refused at TLS.

Which federation a peer belongs to is decided per RPC from its certificate:
the leaf (auth_context "x509_pem_cert") must chain, through the certificates
the peer sent ("x509_pem_cert_chain", leaf excluded) and the pinned bundle,
to a certificate of exactly one partner bundle. Otherwise PERMISSION_DENIED.

Compatibility, measured with TAK Server 5.8 and OTS 1.8.3 as clients:
- ServerFederateGroupsStream sends streamUpdate SERVING first; without it TAK
  never opens ServerEventStream.
- HealthCheck answers SERVING to a recognised partner (TAK every 3 s, OTS every 5 s).
- OTS opens a new ServerEventStream per event and half-closes
  ClientFederateGroupsStream after one message; neither ends the session.
- Subscriptions we return carry version.major > 0 and a full Identity.

A session lives from the first ClientEventStream until that stream ends or
idle_timeout passes without any RPC from the group. A newer ClientEventStream
of the same group replaces the older session (the partner restarted).
on_state(group, True) is called for every new session (also a replacement:
the caller re-reads session(group)); on_state(group, False) when the group is
left without a session.
"""

import asyncio
import datetime
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable, Mapping

import grpc
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ots_federation_daemon.hub_link import MAX_RECEIVE_BYTES, SEND_TIMEOUT_S, VERSION
from ots_federation_daemon.links import LinkUnavailable, RolUnsupported
from ots_federation_daemon.names import server_id, sidecar_common_name
from ots_federation_daemon.proto import fig_pb2, fig_pb2_grpc

logger = logging.getLogger(__name__)

IDLE_TIMEOUT_S = 30.0
# Longest issuer path we follow from the leaf to a pinned certificate.
MAX_CHAIN_DEPTH = 8
# A denied peer (e.g. a removed TAK partner health-checking every 3 s) is logged as a
# WARNING once per this interval per certificate, otherwise at DEBUG.
DENIED_LOG_INTERVAL_S = 300.0
DENIED_LOG_MAX_PEERS = 1024


@dataclass(frozen=True)
class InboundPeer:
    group: str
    ca_pem: bytes
    labels: tuple[str, ...] = ()


class ServerSession:
    """One inbound partner connection; satisfies links.FederationLink."""

    kind = "inbound"

    def __init__(self, group: str, ca_pem: bytes, peer: str, now: float) -> None:
        self.group = group
        self.ca_pem = ca_pem
        self.peer = peer
        self.last_activity = now
        self.connected_since = time.time()
        self._events: asyncio.Queue = asyncio.Queue()
        self._rols: asyncio.Queue = asyncio.Queue()
        self._closed = asyncio.Event()
        self._rol_streams = 0

    @property
    def connected(self) -> bool:
        return not self._closed.is_set()

    def status(self) -> dict:
        return {"peer": self.peer, "connected": self.connected,
                "connected_since": self.connected_since if self.connected else None}

    @property
    def rol_attached(self) -> bool:
        """True while the partner has ClientROLStream open on this connection."""
        return self._rol_streams > 0

    async def send(self, event: fig_pb2.FederatedEvent, *, timeout: float = SEND_TIMEOUT_S) -> None:
        """Returns once the event was written to ClientEventStream, else LinkUnavailable.

        A timed-out event is taken out of the queue, but one already being written
        when the timeout hit may still reach the partner; the caller requeues it, so
        delivery is at-least-once, as with HubLink.send.
        """
        await self._enqueue(self._events, event, timeout)

    async def send_rol(self, program: fig_pb2.ROL, *, timeout: float = SEND_TIMEOUT_S) -> None:
        """Like send(), into ClientROLStream.

        Without an open ClientROLStream (OTS 1.8.3 never opens one) it raises
        RolUnsupported at once and queues nothing.
        """
        if not self._closed.is_set() and not self.rol_attached:
            raise RolUnsupported(f"{self.group} has no ClientROLStream open")
        await self._enqueue(self._rols, program, timeout)

    async def _enqueue(self, queue: asyncio.Queue, item, timeout: float) -> None:
        if self._closed.is_set():
            raise LinkUnavailable(f"inbound session of {self.group} closed")
        done = asyncio.get_running_loop().create_future()
        queue.put_nowait((item, done))
        try:
            await asyncio.wait_for(done, timeout)
        except TimeoutError as exc:
            self._purge(queue)
            raise LinkUnavailable(f"{self.group} did not take the message in time") from exc

    @staticmethod
    def _purge(queue: asyncio.Queue) -> None:
        """Drops entries whose sender gave up (cancelled future) from the queue."""
        kept = []
        while not queue.empty():
            entry = queue.get_nowait()
            if not entry[1].done():
                kept.append(entry)
        for entry in kept:
            queue.put_nowait(entry)

    @staticmethod
    def _fail_all(queue: asyncio.Queue, error: Exception) -> None:
        while not queue.empty():
            _, done = queue.get_nowait()
            if not done.done():
                done.set_exception(error)

    def close(self) -> None:
        self._closed.set()
        for queue in (self._events, self._rols):
            self._fail_all(queue, LinkUnavailable(f"inbound session of {self.group} closed"))

    async def wait_closed(self) -> None:
        await self._closed.wait()

    async def stream_events(self):
        async for item in self._pump(self._events):
            yield item

    async def stream_rols(self):
        self._rol_streams += 1
        try:
            async for item in self._pump(self._rols):
                yield item
        finally:
            self._rol_streams -= 1
            if not self._rol_streams:
                self._fail_all(self._rols, RolUnsupported(f"{self.group} closed ClientROLStream"))

    async def _pump(self, queue: asyncio.Queue):
        """Yields queued items until the session closes; same done contract as HubLink._pump."""
        while not self._closed.is_set():
            getter = asyncio.ensure_future(queue.get())
            closer = asyncio.ensure_future(self._closed.wait())
            try:
                await asyncio.wait({getter, closer}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                closer.cancel()
                if not getter.done():
                    getter.cancel()
            if not getter.done() or getter.cancelled():
                return
            item, done = getter.result()
            if done.done():
                continue  # sender timed out - never deliver
            if self._closed.is_set():
                done.set_exception(LinkUnavailable(f"inbound session of {self.group} closed"))
                return
            try:
                yield item
            except BaseException:
                if not done.done():
                    done.set_exception(LinkUnavailable(f"inbound session of {self.group} closed"))
                raise
            if not done.done():
                done.set_result(None)


def _throwaway_ca() -> bytes:
    """Self-signed CA whose key is discarded: client roots that trust nobody."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ots-federation no inbound partners")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM)


def _issued_by(child: x509.Certificate, parent: x509.Certificate) -> bool:
    try:
        child.verify_directly_issued_by(parent)
    except Exception:
        return False
    return True


def _chains_to(leaf: x509.Certificate, sent: list[x509.Certificate],
               anchors: list[x509.Certificate]) -> bool:
    """True if leaf reaches an anchor directly or through certificates the peer sent."""
    # Validity dates and CA flags of the sent certs are not re-checked here: TLS has
    # already verified the peer's chain; this only picks which pinned bundle it ends in.
    current, used = leaf, set()
    for _ in range(MAX_CHAIN_DEPTH):
        if any(_issued_by(current, anchor) for anchor in anchors):
            return True
        step = next((i for i, cert in enumerate(sent) if i not in used and _issued_by(current, cert)), None)
        if step is None:
            return False
        used.add(step)
        current = sent[step]
    return False


class FederationServer(fig_pb2_grpc.FederatedChannelServicer):
    """identity() and partners() are also called on a gRPC core thread (the TLS
    fetcher, once per handshake): they must be cheap and thread-safe, e.g. reads
    of an immutable snapshot."""

    def __init__(self, *, bind: str, port: int,
                 identity: Callable[[], tuple[bytes, bytes]],
                 partners: Callable[[], Mapping[str, InboundPeer]],
                 on_event: Callable[[str, fig_pb2.FederatedEvent], Awaitable[None]],
                 on_rol: Callable[[str, fig_pb2.ROL], Awaitable[None]],
                 on_state: Callable[[str, bool], None],
                 env: str, idle_timeout: float = IDLE_TIMEOUT_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._bind = bind
        self._clock = clock
        self._denied_logged: dict[bytes, float] = {}
        self.port = port
        self._identity = identity
        self._partners = partners
        self._on_event = on_event
        self._on_rol = on_rol
        self._on_state = on_state
        self._idle_timeout = idle_timeout
        self._subscription = fig_pb2.Subscription(
            identity=fig_pb2.Identity(name=sidecar_common_name(env), uid=str(uuid.uuid4()),
                                      serverId=server_id(env),
                                      type=fig_pb2.Identity.FEDERATION_TAK_SERVER),
            version=VERSION)
        self._sessions: dict[str, ServerSession] = {}
        self._opened = asyncio.Event()
        self._bundles: dict[bytes, list[x509.Certificate]] = {}
        self._no_partners_ca = _throwaway_ca()
        self._tls_key: tuple | None = None
        self._server: grpc.aio.Server | None = None
        self._watchdog: asyncio.Task | None = None

    # --- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        key, config = self._tls_config()
        self._tls_key = key
        creds = grpc.dynamic_ssl_server_credentials(
            config, self._fetch_tls, require_client_authentication=True)
        server = grpc.aio.server(
            options=[("grpc.max_receive_message_length", MAX_RECEIVE_BYTES)],
            compression=grpc.Compression.Gzip)
        fig_pb2_grpc.add_FederatedChannelServicer_to_server(self, server)
        host = f"[{self._bind}]" if ":" in self._bind and not self._bind.startswith("[") else self._bind
        self.port = server.add_secure_port(f"{host}:{self.port}", creds)
        await server.start()
        self._server = server
        self._watchdog = asyncio.create_task(self._expire_idle())
        logger.info("Federation server listening on %s:%d", host, self.port)

    async def stop(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            await asyncio.gather(self._watchdog, return_exceptions=True)
            self._watchdog = None
        for session in list(self._sessions.values()):
            self._end(session)
        if self._server is not None:
            await self._server.stop(1.0)
            self._server = None

    def session(self, group: str) -> ServerSession | None:
        return self._sessions.get(group)

    def refresh(self) -> None:
        """Ends sessions of groups that are gone or whose pinned CA changed."""
        partners = self._partners()
        for group, session in list(self._sessions.items()):
            partner = partners.get(group)
            if partner is None or partner.ca_pem != session.ca_pem:
                logger.info("Inbound federation %s removed or its CA changed, ending session", group)
                self._end(session)

    # --- TLS -------------------------------------------------------------

    def _bundle(self, ca_pem: bytes) -> list[x509.Certificate]:
        certs = self._bundles.get(ca_pem)
        if certs is None:
            try:
                certs = x509.load_pem_x509_certificates(ca_pem)
            except Exception:
                logger.warning("Unreadable partner CA bundle ignored")
                certs = []
            if len(self._bundles) > 256:
                self._bundles.clear()
            self._bundles[ca_pem] = certs
        return certs

    def _tls_config(self):
        chain, key = self._identity()
        roots = b"".join(cert.public_bytes(serialization.Encoding.PEM)
                         for _, partner in sorted(self._partners().items())
                         for cert in self._bundle(partner.ca_pem))
        roots = roots or self._no_partners_ca
        config = grpc.ssl_server_certificate_configuration([(key, chain)], root_certificates=roots)
        return (chain, key, roots), config

    def _fetch_tls(self):
        # Called by gRPC on each handshake (gRPC thread). None keeps the current config.
        try:
            key, config = self._tls_config()
        except Exception:
            logger.exception("Cannot build federation server TLS config, keeping the previous one")
            return None
        if key == self._tls_key:
            return None
        self._tls_key = key
        return config

    def _match(self, context) -> InboundPeer | None:
        auth = context.auth_context()
        leaf_pem = (auth.get("x509_pem_cert") or [b""])[0]
        sent_pem = (auth.get("x509_pem_cert_chain") or [b""])[0]
        try:
            leaf = x509.load_pem_x509_certificate(leaf_pem)
        except Exception:
            return None
        try:
            sent = [c for c in x509.load_pem_x509_certificates(sent_pem) if c != leaf] if sent_pem else []
        except Exception:
            sent = []
        found = [partner for partner in self._partners().values()
                 if _chains_to(leaf, sent, self._bundle(partner.ca_pem))]
        if len(found) != 1:
            level = logging.WARNING if self._first_denial(leaf) else logging.DEBUG
            logger.log(level, "Inbound peer %s (%s) matches %d federations, denied",
                       context.peer(), leaf.subject.rfc4514_string(), len(found))
            return None
        return found[0]

    def _first_denial(self, leaf: x509.Certificate) -> bool:
        """True when this certificate was not reported in the last DENIED_LOG_INTERVAL_S."""
        now = self._clock()
        digest = leaf.fingerprint(hashes.SHA256())
        last = self._denied_logged.get(digest)
        if last is not None and now - last < DENIED_LOG_INTERVAL_S:
            return False
        if len(self._denied_logged) >= DENIED_LOG_MAX_PEERS:
            self._denied_logged = {d: t for d, t in self._denied_logged.items()
                                   if now - t < DENIED_LOG_INTERVAL_S}
            if len(self._denied_logged) >= DENIED_LOG_MAX_PEERS:
                self._denied_logged.clear()
        self._denied_logged[digest] = now
        return True

    async def _authorize(self, context) -> InboundPeer:
        partner = self._match(context)
        if partner is None:
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "not a federation partner")
        self._touch(partner.group)
        return partner

    async def _recheck(self, partner: InboundPeer, context) -> None:
        """Per message on long-lived streams: the federation must still exist with
        the same pinned CA (refresh() only ends sessions, not inbound streams)."""
        current = self._partners().get(partner.group)
        if current is None or current.ca_pem != partner.ca_pem:
            logger.warning("Stream from %s refused: federation %s removed or its CA changed",
                           context.peer(), partner.group)
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "federation removed or its CA changed")

    # --- sessions --------------------------------------------------------

    def _touch(self, group: str) -> None:
        session = self._sessions.get(group)
        if session is not None:
            session.last_activity = asyncio.get_running_loop().time()

    def _notify(self, group: str, connected: bool) -> None:
        try:
            self._on_state(group, connected)
        except Exception:
            logger.exception("on_state failed for %s", group)

    def _open(self, partner: InboundPeer, peer: str) -> ServerSession:
        session = ServerSession(partner.group, partner.ca_pem, peer, asyncio.get_running_loop().time())
        old = self._sessions.get(partner.group)
        self._sessions[partner.group] = session
        if old is not None:
            logger.info("New session of %s from %s replaces the one from %s",
                        partner.group, peer, old.peer)
            old.close()
        else:
            logger.info("Inbound federation %s connected from %s", partner.group, peer)
        self._notify(partner.group, True)
        opened, self._opened = self._opened, asyncio.Event()
        opened.set()
        return session

    def _end(self, session: ServerSession) -> None:
        session.close()
        if self._sessions.get(session.group) is session:
            del self._sessions[session.group]
            logger.info("Inbound federation %s disconnected", session.group)
            self._notify(session.group, False)

    async def _session_of(self, group: str, peer: str) -> ServerSession | None:
        """The session opened by this connection; waits for it up to idle_timeout."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._idle_timeout
        while True:
            session = self._sessions.get(group)
            if session is not None and session.peer == peer and session.connected:
                return session
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            try:
                await asyncio.wait_for(self._opened.wait(), remaining)
            except TimeoutError:
                return None

    async def _expire_idle(self) -> None:
        interval = min(1.0, self._idle_timeout / 4)
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(interval)
            for session in list(self._sessions.values()):
                if loop.time() - session.last_activity > self._idle_timeout:
                    logger.warning("Inbound federation %s silent for %.0f s, ending session",
                                   session.group, self._idle_timeout)
                    self._end(session)

    async def _deliver(self, group: str, event: fig_pb2.FederatedEvent) -> None:
        self._touch(group)
        try:
            await self._on_event(group, event)
        except Exception:
            logger.exception("Error handling event from %s", group)

    # --- RPCs ------------------------------------------------------------

    async def ClientEventStream(self, request, context):
        partner = await self._authorize(context)
        session = self._open(partner, context.peer())
        try:
            async for event in session.stream_events():
                yield event
        finally:
            self._end(session)

    async def ServerEventStream(self, request_iterator, context):
        partner = await self._authorize(context)
        async for event in request_iterator:
            await self._recheck(partner, context)
            await self._deliver(partner.group, event)
        return self._subscription

    async def SendOneEvent(self, request, context):
        partner = await self._authorize(context)
        await self._deliver(partner.group, request)
        return fig_pb2.Empty()

    async def ServerFederateGroupsStream(self, request, context):
        partner = await self._authorize(context)
        yield fig_pb2.FederateGroups(streamUpdate=fig_pb2.ServerHealth(status=fig_pb2.ServerHealth.SERVING))
        yield fig_pb2.FederateGroups(federateGroups=[partner.group, *partner.labels])
        session = await self._session_of(partner.group, context.peer())
        if session is not None:
            await session.wait_closed()

    async def ClientFederateGroupsStream(self, request_iterator, context):
        partner = await self._authorize(context)
        async for _ in request_iterator:
            await self._recheck(partner, context)
            self._touch(partner.group)
        return self._subscription

    async def ClientROLStream(self, request, context):
        partner = await self._authorize(context)
        session = await self._session_of(partner.group, context.peer())
        if session is None:
            return
        async for program in session.stream_rols():
            yield program

    async def ServerROLStream(self, request_iterator, context):
        partner = await self._authorize(context)
        async for program in request_iterator:
            await self._recheck(partner, context)
            self._touch(partner.group)
            try:
                await self._on_rol(partner.group, program)
            except Exception:
                logger.exception("Error handling ROL from %s", partner.group)
        return self._subscription

    async def HealthCheck(self, request, context):
        await self._authorize(context)
        return fig_pb2.ServerHealth(status=fig_pb2.ServerHealth.SERVING)

    async def _unimplemented(self, context):
        await context.abort(grpc.StatusCode.UNIMPLEMENTED, "not supported by ots-federation")

    async def BinaryMessageStream(self, request_iterator, context):
        await self._unimplemented(context)

    async def SendOneBlob(self, request, context):
        await self._unimplemented(context)

    async def getIdentity(self, request, context):
        await self._unimplemented(context)

    async def GetAuthTokenByX509(self, request, context):
        await self._unimplemented(context)

    async def Getx509Identity(self, request, context):
        await self._unimplemented(context)
