# tests/fedsidecar/fake_marti.py
"""Atrapa Marti OTS (HTTPS z wymaganym certyfikatem klienta) i panelu OTS (HTTP)."""

import json
import ssl
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


class FakeMarti:
    def __init__(self, material=None):
        self.calls: list[tuple[str, str, dict, bytes, dict]] = []  # metoda, sciezka, query, cialo, naglowki
        self.missions: dict[str, dict] = {}
        self.fail_next: tuple[int, bytes] | None = None
        self.token = "jwt-test"
        self.admin_token = "tok-admin"
        self.reject_next_list = 0  # ile kolejnych list odpowie 401
        self.report_total_pages: int | None = None
        self.listing: list[dict] | None = None  # gdy ustawione, lista paginowana z tego zrodla
        self.material = material
        self.server = None

    def start(self) -> int:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self):
                url = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                fake.calls.append((self.command, url.path, query, body, dict(self.headers)))
                if fake.fail_next is not None:
                    status, payload = fake.fail_next
                    fake.fail_next = None
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                parts = url.path.strip("/").split("/")
                if parts[:3] == ["Marti", "api", "missions"] and len(parts) == 4:
                    name = parts[3]
                    if self.command == "GET":
                        if name not in fake.missions:
                            return self._reply(404, {"success": False, "error": "Mission not found"})
                        return self._reply(200, {"version": "3", "type": "Mission",
                                                 "data": [fake.missions[name]], "nodeId": "n"})
                    if self.command == "PUT":
                        existed = name in fake.missions
                        mission = {"name": name, "guid": f"guid-{name}", "creatorUid": query.get("creatorUid"),
                                   "description": query.get("description", ""), "tool": query.get("tool", "public"),
                                   "passwordProtected": False, "uids": [], "contents": [],
                                   "groups": [query.get("group", "__ANON__")]}
                        fake.missions[name] = mission
                        return self._reply(200 if existed else 201, {"version": "3", "type": "Mission",
                                                 "data": [{**mission, "token": fake.token}], "nodeId": "n"})
                    if self.command == "DELETE":
                        if not query.get("creatorUid"):
                            return self._reply(400, {"success": False, "error": "creatorUid required"})
                        fake.missions.pop(name, None)
                        return self._reply(200, {"version": "3", "type": "Mission", "data": [], "nodeId": "n"})
                if parts[:3] == ["Marti", "api", "missions"] and len(parts) == 5 and parts[4] == "subscription":
                    name = parts[3]
                    if name not in fake.missions:
                        return self._reply(404, {"success": False, "error": "Mission not found"})
                    return self._reply(201, {"version": "3", "type": "MissionSubscription",
                                             "data": {"token": fake.token, "clientUid": query.get("uid"),
                                                      "mission": fake.missions[name], "role": {"type": "MISSION_SUBSCRIBER"}}})
                if parts[:3] == ["Marti", "api", "missions"] and len(parts) == 5 and parts[4] == "keywords":
                    fake.missions[parts[3]]["keywords"] = json.loads(body or b"[]")
                    return self._reply(200, {"version": "3", "type": "Mission", "data": [fake.missions[parts[3]]]})
                if parts[:3] == ["Marti", "api", "missions"] and len(parts) == 5 and parts[4] == "contents":
                    name = parts[3]
                    if self.command == "PUT":
                        payload = json.loads(body or b"{}")
                        fake.missions[name]["uids"].extend({"data": uid} for uid in payload.get("uids", []))
                        return self._reply(200, {"version": "3", "type": "Mission", "data": [fake.missions[name]]})
                    if self.command == "DELETE":
                        if not query.get("creatorUid"):
                            return self._reply(400, {"success": False, "error": "creatorUid required"})
                        uid = query.get("uid")
                        fake.missions[name]["uids"] = [u for u in fake.missions[name]["uids"] if u["data"] != uid]
                        return self._reply(200, {"version": "3", "type": "Mission", "data": [fake.missions[name]]})
                if url.path == "/api/login":
                    return self._reply(200, {"response": {"user": {"authentication_token": fake.admin_token}}})
                if url.path == "/api/missions":
                    if fake.reject_next_list > 0:
                        fake.reject_next_list -= 1
                        return self._reply(401, {"error": "unauthorized"})
                    if self.headers.get("Authentication-Token") != fake.admin_token:
                        return self._reply(401, {"error": "unauthorized"})
                    rows = fake.listing if fake.listing is not None else list(fake.missions.values())
                    per_page = int(query.get("per_page", 100))
                    page = int(query.get("page", 1))
                    pages = max(1, -(-len(rows) // per_page))
                    if fake.report_total_pages is not None:
                        pages = fake.report_total_pages
                    chunk = rows[(page - 1) * per_page: page * per_page]
                    return self._reply(200, {"results": chunk, "total_pages": pages, "current_page": page,
                                             "per_page": per_page, "total": len(rows)})
                self._reply(404, {"success": False, "error": "no route"})

            do_GET = do_PUT = do_POST = do_DELETE = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if self.material is not None:
            directory = Path(tempfile.mkdtemp())
            (directory / "server.pem").write_text(self.material.server.cert_pem)
            (directory / "server.key").write_text(self.material.server.key_pem)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(directory / "server.pem"), str(directory / "server.key"))
            context.verify_mode = ssl.CERT_REQUIRED
            context.load_verify_locations(cadata=self.material.ca.cert_pem)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
