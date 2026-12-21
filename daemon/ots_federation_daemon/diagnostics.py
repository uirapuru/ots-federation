"""Diagnostyka sidecara dla wtyczki OTS "Federacje" (spec 2026-12-10, "Sidecar 0.3.5").

Drugi serwer HTTP w procesie sidecara, domyslnie tylko na 127.0.0.1 (FED_DIAG_HOST, FED_DIAG_PORT,
domyslnie 9110, 0 wylacza). Czyta go kontener ots tego samego poda. Trasy:

- GET /status - stan huba, grup i certyfikatow (certyfikaty czytane przy
  kazdym zadaniu; blad odczytu daje wpis z polem error),
- GET /drops?limit=N - ostatnie odrzucenia z bufora pierscieniowego,
- POST /probe - proba uzgodnienia TLS z hubem (najwyzej jedna naraz);
  POST /probe?group=FED-XXXX probes the partner of an outbound direct federation.

HTTP jest celowo minimalny: jedno zadanie na polaczenie, bez ciala zadania,
naglowki do MAX_REQUEST_BYTES, odpowiedz zawsze JSON z Connection: close.
Zadna awaria tego serwera nie konczy sidecara (R7).

Odrzucenia: Metrics.drop() dopisuje wpis do DropLog. Kierunek i szczegoly
zdarzenia (typ CoT, uid, skoki, pochodzenie, grupy partnera) bierze z
kontekstu ustawionego przez drop_context() w miejscu, ktore obsluguje
wiadomosc; pole group przechodzi te sama obrone co etykiety metryk.
"""

import asyncio
import collections
import contextvars
import json
import logging
import ssl
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping
from urllib.parse import parse_qs, urlsplit

from ots_federation_daemon.peer_name import ClientCertRejected, check_accepted, discover_server_name

logger = logging.getLogger(__name__)

DIAG_PORT = 9110
DIAG_HOST = "127.0.0.1"
DROP_LOG_SIZE = 200
DEFAULT_DROPS_LIMIT = 50
MAX_TEXT = 200
MAX_PROVENANCE = 3
MAX_PARTNER_GROUPS = 5
MAX_REQUEST_BYTES = 8192
REQUEST_TIMEOUT_S = 5.0
PROBE_TIMEOUT_S = 5.0
UNKNOWN_GROUP = "-"


def iso(moment: float | None) -> str | None:
    """Czas uniksowy jako ISO 8601 w UTC z sufiksem Z."""
    if moment is None:
        return None
    text = datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


def clip(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    if not text:
        return None
    return text[:MAX_TEXT]


def clip_list(values: Iterable[Any], limit: int) -> list[str]:
    result = []
    for value in values:
        text = clip(value)
        if text is not None:
            result.append(text)
        if len(result) >= limit:
            break
    return result


# --- odrzucenia ---

_context: contextvars.ContextVar[dict | None] = contextvars.ContextVar("fed_drop_context", default=None)


@contextmanager
def drop_context(direction: str, **details):
    """Kierunek i szczegoly wiadomosci, ktora obsluguje biezace zadanie asyncio."""
    token = _context.set({"direction": direction, **details})
    try:
        yield
    finally:
        _context.reset(token)


def note(**details) -> None:
    """Uzupelnia kontekst biezacej wiadomosci (np. typ i uid po odczytaniu CoT)."""
    current = _context.get()
    if current is not None:
        current.update({key: value for key, value in details.items() if value is not None})


def event_details(event) -> dict:
    """Szczegoly FederatedEvent albo ROL z huba (pola wspolne obu wiadomosci)."""
    details: dict = {
        "partner_groups": list(event.federateGroups),
        "provenance": [p.federationServerId for p in event.federateProvenance],
    }
    if event.HasField("federateHops"):
        details["hops"] = f"{event.federateHops.currentHops}/{event.federateHops.maxHops}"
    inner = getattr(event, "event", None)
    if inner is not None and event.HasField("event"):
        details["type"] = inner.type or None
        details["uid"] = inner.uid or None
    return details


def root_details(root) -> dict:
    return {"type": root.get("type") or None, "uid": root.get("uid") or None}


class DropLog:
    def __init__(self, size: int = DROP_LOG_SIZE, *, wall_clock=time.time) -> None:
        self._entries: collections.deque[dict] = collections.deque(maxlen=size)
        self._wall_clock = wall_clock

    def record(self, group: str, reason: str, *, direction: str | None = None, **details) -> None:
        context = dict(_context.get() or {})
        context.update({key: value for key, value in details.items() if value is not None})
        direction = direction or context.get("direction")
        hops = context.get("hops")
        self._entries.append({
            "at": iso(self._wall_clock()),
            "direction": direction if direction in ("in", "out") else UNKNOWN_GROUP,
            "group": clip(group) or UNKNOWN_GROUP,
            "reason": clip(reason) or UNKNOWN_GROUP,
            "type": clip(context.get("type")),
            "uid": clip(context.get("uid")),
            "hops": clip(hops),
            "provenance": clip_list(context.get("provenance") or (), MAX_PROVENANCE),
            "partnerGroups": clip_list(context.get("partner_groups") or (), MAX_PARTNER_GROUPS),
        })

    def latest(self, limit: int = DEFAULT_DROPS_LIMIT) -> list[dict]:
        limit = max(0, min(limit, DROP_LOG_SIZE))
        return [dict(entry) for entry in reversed(self._entries)][:limit]

    def __len__(self) -> int:
        return len(self._entries)


# --- certyfikaty ---

SHORT_NAMES = {"commonName": "CN", "organizationName": "O", "organizationalUnitName": "OU",
               "countryName": "C", "localityName": "L", "stateOrProvinceName": "ST",
               "domainComponent": "DC", "streetAddress": "STREET", "userId": "UID"}


def _name(parts) -> str:
    """Nazwa wyrozniajaca w kolejnosci z certyfikatu, z krotkimi kluczami jak w OpenSSL."""
    return ",".join(f"{SHORT_NAMES.get(key, key)}={value}" for rdn in parts for key, value in rdn)


def certificate_info(name: str, path: Path) -> dict:
    """Pierwszy certyfikat z pliku PEM; blad odczytu daje wpis z polem error.

    Obraz sidecara nie ma pakietu cryptography, wiec dekodujemy przez OpenSSL
    z biblioteki standardowej (ssl._ssl._test_decode_cert, CPython 3.12).
    """
    try:
        if not Path(path).is_file():
            return {"name": name, "error": "brak pliku"}
        decoded = ssl._ssl._test_decode_cert(str(path))  # type: ignore[attr-defined]
        return {
            "name": name,
            "subject": _name(decoded.get("subject", ())),
            "issuer": _name(decoded.get("issuer", ())),
            "notAfter": iso(ssl.cert_time_to_seconds(decoded["notAfter"])),
        }
    except Exception as exc:
        return {"name": name, "error": clip(f"{type(exc).__name__}: {exc}")}


def certificates(tls_dir: Path, users_dir: Path, groups: Iterable[str]) -> list[dict]:
    tls_dir, users_dir = Path(tls_dir), Path(users_dir)
    result = [
        certificate_info("sidecar", tls_dir / "tls.crt"),
        certificate_info("hub-ca", tls_dir / "hub-ca.pem"),
        certificate_info("federation-ca", users_dir / "ca.pem"),
    ]
    for group in groups:
        result.append(certificate_info(f"group:{group}", users_dir / f"{group}.pem"))
    return result


# --- proba TLS ---

def split_address(address: str) -> tuple[str, int]:
    host, _, port = address.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"adres huba bez portu: {address}")
    return host.strip("[]"), int(port)


async def probe_hub(address: str, server_name: str, tls_dir: Path, *,
                    timeout: float = PROBE_TIMEOUT_S) -> dict:
    """Uzgodnienie TLS jak w hub_link: certyfikat sidecara, CA huba, nazwa serwera, ALPN h2."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    result: dict = {"ok": False, "ms": None, "error": None, "peerSubject": None, "peerNotAfter": None}
    writer = None
    try:
        host, port = split_address(address)
        tls_dir = Path(tls_dir)
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(tls_dir / "hub-ca.pem"))
        context.load_cert_chain(str(tls_dir / "tls.crt"), str(tls_dir / "tls.key"))
        context.set_alpn_protocols(["h2"])
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=context, server_hostname=server_name,
                                    ssl_handshake_timeout=timeout),
            timeout)
        ms = round((loop.time() - started) * 1000, 1)
        rejected = await check_accepted(reader)
        if rejected:
            result["error"] = clip(rejected)
            result["rejected"] = True
            return result
        result["ms"] = ms
        peer = writer.get_extra_info("peercert") or {}
        result["ok"] = True
        result["peerSubject"] = clip(_name(peer.get("subject", ()))) or None
        if peer.get("notAfter"):
            result["peerNotAfter"] = iso(ssl.cert_time_to_seconds(peer["notAfter"]))
    except TimeoutError:
        result["error"] = f"brak uzgodnienia TLS w {timeout:.0f} s"
    except Exception as exc:
        result["error"] = clip(f"{type(exc).__name__}: {exc}")
    finally:
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 1.0)
            except Exception:
                pass
    return result


async def probe_direct(address: str, root_ca: bytes, tls_dir: Path, *,
                       timeout: float = PROBE_TIMEOUT_S) -> dict:
    """TLS handshake with a direct partner as the outbound link makes it: client
    identity tls.crt/tls.key, trust = the pinned partner CA bundle, name read from
    the verified certificate (peer_name.discover_server_name)."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    result: dict = {"ok": False, "ms": None, "error": None, "peerSubject": None,
                    "peerNotAfter": None, "serverName": None}
    try:
        host, port = split_address(address)
        tls_dir = Path(tls_dir)

        def handshake_done() -> None:
            result["ms"] = round((loop.time() - started) * 1000, 1)

        name = await discover_server_name(host, port, root_ca, (tls_dir / "tls.crt").read_bytes(),
                                          (tls_dir / "tls.key").read_bytes(), timeout=timeout,
                                          confirm_accepted=True, on_handshake=handshake_done)
        result["ok"] = True
        result["serverName"] = clip(name)
    except ClientCertRejected as exc:
        result["error"] = clip(f"{type(exc).__name__}: {exc}")
        result["rejected"] = True
    except Exception as exc:
        result["error"] = clip(f"{type(exc).__name__}: {exc}")
    if not result["ok"]:
        result["ms"] = None
    return result


# --- serwer HTTP ---

REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed",
           408: "Request Timeout", 413: "Payload Too Large", 429: "Too Many Requests",
           431: "Request Header Fields Too Large", 500: "Internal Server Error"}


class DiagServer:
    def __init__(self, *, status: Callable[[], dict], drops: DropLog,
                 probe: Callable[..., Awaitable[dict]],
                 host: str = DIAG_HOST, port: int = DIAG_PORT) -> None:
        self._status = status
        self._drops = drops
        self._probe = probe
        self._host = host
        self._port = port
        self._probe_lock = asyncio.Lock()
        self._server: asyncio.base_events.Server | None = None

    @property
    def port(self) -> int:
        if self._server is None or not self._server.sockets:
            return self._port
        return self._server.sockets[0].getsockname()[1]

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self._host, self._port,
                                                  limit=MAX_REQUEST_BYTES)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                code, body = await asyncio.wait_for(self._request(reader), REQUEST_TIMEOUT_S)
            except TimeoutError:
                code, body = 408, {"error": "zbyt wolne zadanie"}
            await self._respond(writer, code, body)
        except Exception:
            logger.exception("Blad serwera diagnostyki")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _request(self, reader: asyncio.StreamReader) -> tuple[int, dict]:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.LimitOverrunError:
            return 431, {"error": "za dlugie naglowki"}
        except asyncio.IncompleteReadError:
            return 400, {"error": "niepelne zadanie"}
        if len(head) > MAX_REQUEST_BYTES:
            return 431, {"error": "za dlugie naglowki"}
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            return 400, {"error": "zly wiersz zadania"}
        method, target, _ = parts
        for line in lines[1:]:
            name, _, value = line.partition(":")
            if name.strip().lower() == "content-length" and value.strip() not in ("", "0"):
                return 413, {"error": "trasy diagnostyki nie przyjmuja tresci"}
            if name.strip().lower() == "transfer-encoding":
                return 413, {"error": "trasy diagnostyki nie przyjmuja tresci"}
        url = urlsplit(target)
        return await self._route(method, url.path, parse_qs(url.query, keep_blank_values=True))

    async def _route(self, method: str, path: str, query: Mapping[str, list[str]]) -> tuple[int, dict]:
        routes = {"/status": "GET", "/drops": "GET", "/probe": "POST"}
        if path not in routes:
            return 404, {"error": "nie ma takiej trasy"}
        if method != routes[path]:
            return 405, {"error": f"trasa {path} przyjmuje tylko {routes[path]}"}
        try:
            if path == "/status":
                return 200, self._status()
            if path == "/drops":
                raw = (query.get("limit") or [""])[0] or str(DEFAULT_DROPS_LIMIT)
                try:
                    limit = int(raw)
                except ValueError:
                    return 400, {"error": "limit nie jest liczba"}
                return 200, {"drops": self._drops.latest(max(1, min(limit, DROP_LOG_SIZE)))}
            group = query.get("group")
            if group is not None and not group[0].strip():
                return 400, {"error": "group is empty"}
            if self._probe_lock.locked():
                return 429, {"error": "proba juz trwa"}
            async with self._probe_lock:
                if group is None:
                    return 200, await self._probe()
                return 200, await self._probe(group[0].strip())
        except Exception as exc:
            logger.exception("Blad trasy diagnostyki %s", path)
            return 500, {"error": clip(f"{type(exc).__name__}: {exc}")}

    @staticmethod
    async def _respond(writer: asyncio.StreamWriter, code: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode()
        head = (f"HTTP/1.1 {code} {REASONS.get(code, 'Error')}\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Cache-Control: no-store\r\n"
                "Connection: close\r\n\r\n").encode()
        writer.write(head + payload)
        await writer.drain()


def diag_port(environ: Mapping[str, str]) -> int:
    """FED_DIAG_PORT; zla wartosc to domyslny port (sidecar nie moze padac na konfiguracji)."""
    raw = (environ.get("FED_DIAG_PORT") or "").strip()
    if not raw:
        return DIAG_PORT
    try:
        port = int(raw)
    except ValueError:
        logger.error("FED_DIAG_PORT nie jest liczba (%r) - uzywam %d", raw, DIAG_PORT)
        return DIAG_PORT
    if not 0 <= port <= 65535:
        logger.error("FED_DIAG_PORT poza zakresem (%d) - uzywam %d", port, DIAG_PORT)
        return DIAG_PORT
    return port


def diag_host(environ: Mapping[str, str]) -> str:
    """FED_DIAG_HOST: address of the diagnostics and metrics servers, loopback by default.
    A separate daemon container (external mode) sets 0.0.0.0 so the OTS container reaches it."""
    return (environ.get("FED_DIAG_HOST") or "").strip() or DIAG_HOST


__all__ = ["DIAG_PORT", "DropLog", "DiagServer", "certificates", "certificate_info", "diag_host", "diag_port",
           "drop_context", "event_details", "iso", "note", "probe_direct", "probe_hub", "root_details"]
