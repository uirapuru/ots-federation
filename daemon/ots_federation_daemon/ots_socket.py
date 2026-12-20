"""Gniazdo SSL uzytkownika technicznego fed_FED_XXXX do eud-ssl OTS (D1).

Pierwsze zdarzenie ma <contact> i <dest> do samego siebie: tworzy wiersz
EUD (F8), a OTS kieruje je tylko przez dms (F4) i nie oddaje nadawcy (F9),
wiec zaden operator nie widzi kontaktu technicznego. Co 30 s leci ping
t-x-c-t. Dane od OTS czytamy i odrzucamy bez parsowania.

Dostarczanie jest co najmniej raz: zdarzenie zdjete z bufora wraca na jego
poczatek, gdy zapis sie nie uda, wiec po zerwaniu w polowie zapisu moze pojsc
ponownie (OTS dostanie duplikat o tym samym uid, co dla CoT jest bezpieczne).
Zastoj OTS (brak czytania) konczy sie limitem czasu i ponownym polaczeniem.
"""

import asyncio
import collections
import logging
import ssl
import time
from contextlib import suppress
from typing import Callable

from lxml import etree

from ots_federation_daemon.backoff import Backoff
from ots_federation_daemon.config import GroupIdentity
from ots_federation_daemon.convert import cot_time

logger = logging.getLogger(__name__)

PING_INTERVAL_S = 30.0
BUFFER_LIMIT = 100
READ_CHUNK = 65536
HELLO_STALE_MS = 600_000
PING_STALE_MS = 60_000
# Backoff wraca do poczatku dopiero po polaczeniu, ktore przetrwalo tyle sekund.
STABLE_SESSION_S = 30.0
HANDSHAKE_TIMEOUT_S = 10.0


def _now_ms() -> int:
    return int(time.time() * 1000)


def _event(uid: str, kind: str, now_ms: int, stale_ms: int):
    root = etree.Element("event")
    for name, value in (("version", "2.0"), ("uid", uid), ("type", kind), ("how", "h-g-i-g-o"),
                        ("time", cot_time(now_ms)), ("start", cot_time(now_ms)),
                        ("stale", cot_time(now_ms + stale_ms))):
        root.set(name, value)
    point = etree.SubElement(root, "point")
    for name, value in (("lat", "0.0"), ("lon", "0.0"), ("hae", "0.0"),
                        ("ce", "9999999.0"), ("le", "9999999.0")):
        point.set(name, value)
    return root, etree.SubElement(root, "detail")


def hello_event(username: str, now_ms: int) -> bytes:
    root, detail = _event(username, "a-f-G-U-C", now_ms, HELLO_STALE_MS)
    etree.SubElement(detail, "contact").set("callsign", username)
    etree.SubElement(etree.SubElement(detail, "marti"), "dest").set("callsign", username)
    return etree.tostring(root)


def ping_event(username: str, now_ms: int) -> bytes:
    root, _ = _event(f"{username}-ping", "t-x-c-t", now_ms, PING_STALE_MS)
    return etree.tostring(root)


class TechSocket:
    def __init__(self, group: str, username: str, identity: GroupIdentity, *, port: int,
                 host: str = "127.0.0.1",
                 on_drop: Callable[[str], None] = lambda reason: None,
                 ping_interval: float = PING_INTERVAL_S,
                 backoff: Backoff | None = None,
                 stable_after: float = STABLE_SESSION_S) -> None:
        self._group = group
        self._username = username
        self._identity = identity
        self._host = host
        self._port = port
        self._on_drop = on_drop
        self._ping_interval = ping_interval
        self._backoff = backoff or Backoff()
        self._stable_after = stable_after
        self._write_timeout = 2 * ping_interval
        self._buffer: collections.deque[bytes] = collections.deque()
        self._wake = asyncio.Event()
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    def submit(self, cot: bytes) -> None:
        self._buffer.append(cot)
        while len(self._buffer) > BUFFER_LIMIT:
            self._buffer.popleft()
            self._on_drop("buffer")
        self._wake.set()

    def _restore(self, cot: bytes) -> None:
        """Odklada zdarzenie na poczatek bufora po nieudanym zapisie."""
        self._buffer.appendleft(cot)
        while len(self._buffer) > BUFFER_LIMIT:
            self._buffer.popleft()
            self._on_drop("buffer")

    async def run(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Gniazdo %s do OTS: %s", self._username, exc)
            finally:
                self._connected = False
            if time.monotonic() - started >= self._stable_after:
                self._backoff.reset()
            await asyncio.sleep(self._backoff.next())

    def _context(self) -> ssl.SSLContext:
        # Weryfikujemy lancuch serwera wzgledem CA OTS (CERT_REQUIRED z
        # PROTOCOL_TLS_CLIENT); tylko nazwy hosta nie sprawdzamy, bo laczymy
        # sie po 127.0.0.1 w obrebie poda, a certyfikat OTS ma nazwe DNS.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_verify_locations(cafile=str(self._identity.ca))
        context.load_cert_chain(str(self._identity.cert), str(self._identity.key))
        return context

    async def _session(self) -> None:
        reader, writer = await asyncio.open_connection(
            self._host, self._port, ssl=self._context(),
            ssl_handshake_timeout=HANDSHAKE_TIMEOUT_S)
        try:
            writer.write(hello_event(self._username, _now_ms()))
            await asyncio.wait_for(writer.drain(), self._write_timeout)
            self._connected = True
            logger.info("Gniazdo %s polaczone z OTS", self._username)
            tasks = [asyncio.create_task(self._discard(reader)),
                     asyncio.create_task(self._ping(writer)),
                     asyncio.create_task(self._flush(writer))]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    error = task.exception()
                    raise error if error is not None else ConnectionError("OTS zamknal gniazdo")
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            # abort zamiast close: przy zastoju OTS zamkniecie SSL czekaloby
            # w nieskonczonosc na oproznienie bufora zapisu.
            writer.transport.abort()
            with suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 2.0)

    @staticmethod
    async def _discard(reader) -> None:
        while await reader.read(READ_CHUNK):
            pass

    async def _ping(self, writer) -> None:
        while True:
            await asyncio.sleep(self._ping_interval)
            writer.write(ping_event(self._username, _now_ms()))
            await asyncio.wait_for(writer.drain(), self._write_timeout)

    async def _flush(self, writer) -> None:
        while True:
            while self._buffer:
                cot = self._buffer.popleft()
                try:
                    writer.write(cot)
                    await asyncio.wait_for(writer.drain(), self._write_timeout)
                except BaseException:
                    self._restore(cot)
                    raise
            self._wake.clear()
            if not self._buffer:
                await self._wake.wait()
