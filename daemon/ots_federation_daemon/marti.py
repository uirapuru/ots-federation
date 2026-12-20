# daemon/ots_federation_daemon/marti.py
"""Klient Marti OTS dla sidecara (spec podprojektu 6, D5-D7).

Marti: https://127.0.0.1:8443 (kontener marti-tls w tym samym podzie), certyfikat
uzytkownika technicznego fed_FED_XXXX, a certyfikat serwera sprawdzany pod nazwa
'opentakserver' (jak aibuddy/documents/download.py). Panel OTS: http://127.0.0.1:8081
z haslem administratora - tylko do listy misji (GET /Marti/api/missions pokazuje
nie-adminowi jedynie misje jego grup, a federujemy kazda misje bez hasla).

Tylko biblioteka standardowa: http.client + ssl, wolane przez asyncio.to_thread,
bo obraz sidecara nie ma requests ani aiohttp.
"""

import asyncio
import http.client
import json
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from ots_federation_daemon.config import GroupIdentity

DEFAULT_SERVER_NAME = "opentakserver"
LIST_PAGE_SIZE = 100
MAX_LIST_PAGES = 50
MAX_BODY_BYTES = 8 * 1024 * 1024


class MartiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class MissionTicket:
    name: str
    guid: str
    token: str
    owner: bool


class _NamedHttpsConnection(http.client.HTTPSConnection):
    """Laczy sie pod host:port, a nazwe w TLS sprawdza wzgledem server_name."""

    def __init__(self, host: str, port: int, *, context: ssl.SSLContext, server_name: str,
                 timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._server_name = server_name

    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self._server_name)


def _read_json(response) -> dict:
    data = response.read(MAX_BODY_BYTES + 1)
    if len(data) > MAX_BODY_BYTES:
        raise MartiError("odpowiedz OTS przekracza limit rozmiaru", response.status)
    if not data:
        return {}
    try:
        parsed = json.loads(data)
    except ValueError as exc:
        raise MartiError(f"odpowiedz OTS nie jest JSON-em: {exc}", response.status) from exc
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def _first(payload: dict) -> dict:
    data = payload.get("data")
    if isinstance(data, list):
        return data[0] if data and isinstance(data[0], dict) else {}
    return data if isinstance(data, dict) else {}


class MartiClient:
    def __init__(self, identity: GroupIdentity, *, host: str = "127.0.0.1", port: int = 8443,
                 server_name: str = DEFAULT_SERVER_NAME, timeout: float = 20.0) -> None:
        self._identity = identity
        self._host = host
        self._port = port
        self._server_name = server_name
        self._timeout = timeout

    def _context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = True
        context.load_verify_locations(cafile=str(self._identity.ca))
        context.load_cert_chain(str(self._identity.cert), str(self._identity.key))
        return context

    def _request_sync(self, method: str, path: str, *, query: dict | None = None,
                      body: bytes | None = None, token: str | None = None) -> tuple[int, dict]:
        if query:
            path = f"{path}?{urlencode(query)}"
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        connection = None
        try:
            connection = _NamedHttpsConnection(self._host, self._port, context=self._context(),
                                               server_name=self._server_name, timeout=self._timeout)
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, _read_json(response)
        except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
            raise MartiError(f"{method} {path}: {exc}") from exc
        finally:
            if connection is not None:
                connection.close()

    async def _request(self, method: str, path: str, **kwargs) -> tuple[int, dict]:
        return await asyncio.to_thread(self._request_sync, method, path, **kwargs)

    @staticmethod
    def _check(status: int, payload: dict, what: str, *ok: int) -> None:
        if status not in ok:
            raise MartiError(f"{what}: OTS odpowiedzial {status}: {payload.get('error', '')}", status)

    async def get_mission(self, name: str) -> dict | None:
        status, payload = await self._request("GET", f"/Marti/api/missions/{quote(name, safe='')}")
        if status == 404:
            return None
        self._check(status, payload, f"misja {name}", 200)
        return _first(payload)

    async def create_mission(self, name: str, *, creator_uid: str, group: str, description: str,
                             tool: str) -> MissionTicket:
        status, payload = await self._request(
            "PUT", f"/Marti/api/missions/{quote(name, safe='')}",
            query={"creatorUid": creator_uid, "group": group, "description": description or "",
                   "tool": tool or "public"})
        self._check(status, payload, f"zalozenie misji {name}", 200, 201)
        mission = _first(payload)
        token = mission.get("token") or ""
        if not token:
            raise MartiError(f"zalozenie misji {name}: odpowiedz bez tokenu", status)
        return MissionTicket(name, str(mission.get("guid") or ""), token, owner=status == 201)

    async def subscribe(self, name: str, uid: str) -> MissionTicket:
        status, payload = await self._request(
            "PUT", f"/Marti/api/missions/{quote(name, safe='')}/subscription", query={"uid": uid})
        self._check(status, payload, f"subskrypcja misji {name}", 200, 201)
        data = _first(payload)
        token = data.get("token") or ""
        if not token:
            raise MartiError(f"subskrypcja misji {name}: odpowiedz bez tokenu", status)
        mission = data.get("mission") if isinstance(data.get("mission"), dict) else {}
        return MissionTicket(name, str(mission.get("guid") or ""), token, owner=False)

    async def set_keywords(self, name: str, token: str, keywords: list[str]) -> None:
        """Lista zastepuje dotychczasowe slowa kluczowe misji (jak w TAK Server)."""
        status, payload = await self._request(
            "PUT", f"/Marti/api/missions/{quote(name, safe='')}/keywords",
            body=json.dumps(list(keywords)).encode(), token=token)
        self._check(status, payload, f"slowa kluczowe misji {name}", 200)

    async def add_uids(self, name: str, token: str, uids: list[str], creator_uid: str) -> None:
        # OTS bierze creatorUid z zapytania i zapisuje go w mission_changes (NOT NULL):
        # bez niego PUT konczy sie bledem 500, a obiekt zostaje w misji bez zmiany.
        status, payload = await self._request(
            "PUT", f"/Marti/api/missions/{quote(name, safe='')}/contents",
            query={"creatorUid": creator_uid},
            body=json.dumps({"uids": list(uids)}).encode(), token=token)
        self._check(status, payload, f"obiekty misji {name}", 200, 201)

    async def remove_uid(self, name: str, token: str, uid: str, creator_uid: str) -> None:
        status, payload = await self._request(
            "DELETE", f"/Marti/api/missions/{quote(name, safe='')}/contents",
            query={"uid": uid, "creatorUid": creator_uid}, token=token)
        self._check(status, payload, f"usuniecie obiektu z misji {name}", 200)

    async def delete_mission(self, name: str, token: str, creator_uid: str) -> None:
        status, payload = await self._request(
            "DELETE", f"/Marti/api/missions/{quote(name, safe='')}",
            query={"creatorUid": creator_uid}, token=token)
        self._check(status, payload, f"usuniecie misji {name}", 200, 204)


class OtsAdminClient:
    """Lista misji przez panel OTS (sesja Authentication-Token administratora)."""

    def __init__(self, password: str, *, host: str = "127.0.0.1", port: int = 8081,
                 username: str = "administrator", timeout: float = 20.0) -> None:
        self._password = password
        self._host = host
        self._port = port
        self._username = username
        self._timeout = timeout
        self._token: str | None = None

    def _request_sync(self, method: str, path: str, *, body: bytes | None = None,
                      token: str | None = None) -> tuple[int, dict]:
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authentication-Token"] = token
        connection = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, _read_json(response)
        except (OSError, http.client.HTTPException) as exc:
            raise MartiError(f"{method} {path}: {exc}") from exc
        finally:
            connection.close()

    def _login_sync(self) -> str:
        status, payload = self._request_sync(
            "POST", "/api/login?include_auth_token",
            body=json.dumps({"username": self._username, "password": self._password}).encode())
        if status != 200:
            raise MartiError(f"logowanie administratora: OTS odpowiedzial {status}", status)
        try:
            return payload["response"]["user"]["authentication_token"]
        except (KeyError, TypeError) as exc:
            raise MartiError("logowanie administratora: odpowiedz bez tokenu", status) from exc

    def _list_sync(self) -> list[dict]:
        if self._token is None:
            self._token = self._login_sync()
        missions: list[dict] = []
        for page in range(1, MAX_LIST_PAGES + 1):
            status, payload = self._request_sync(
                "GET", f"/api/missions?page={page}&per_page={LIST_PAGE_SIZE}", token=self._token)
            if status == 401:
                self._token = self._login_sync()
                status, payload = self._request_sync(
                    "GET", f"/api/missions?page={page}&per_page={LIST_PAGE_SIZE}", token=self._token)
            if status != 200:
                raise MartiError(f"lista misji: OTS odpowiedzial {status}", status)
            rows = payload.get("results")
            total_pages = payload.get("total_pages", 1)
            if not isinstance(rows, list) or isinstance(total_pages, bool) or not isinstance(total_pages, int):
                raise MartiError("lista misji: nieprawidlowa odpowiedz OTS", status)
            missions.extend(row for row in rows if isinstance(row, dict))
            if page >= total_pages or len(rows) < LIST_PAGE_SIZE:
                return missions
        raise MartiError(f"lista misji: przekroczono limit {MAX_LIST_PAGES} stron", None)

    async def list_missions(self) -> list[dict]:
        return await asyncio.to_thread(self._list_sync)
