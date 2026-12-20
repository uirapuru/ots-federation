"""OTS API and plugin routes for the end-to-end run (administrator session + plugin CSRF token)."""

import re
import time
from urllib.parse import quote

import requests

PLUGIN = "/api/plugins/ots-federation"


class OtsError(RuntimeError):
    pass


class Ots:
    def __init__(self, port: int, *, user: str = "administrator", password: str = "password") -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.s = requests.Session()
        r = self.s.post(self.base + "/api/login?include_auth_token",
                        json={"username": user, "password": password}, timeout=30)
        if r.status_code != 200:
            raise OtsError(f"login {port}: {r.status_code} {r.text[:200]}")
        self.s.headers["Authentication-Token"] = r.json()["response"]["user"]["authentication_token"]
        self._csrf: str | None = None

    def call(self, method: str, path: str, *, ok=(200, 201), **kw):
        r = self.s.request(method, self.base + path, timeout=60, **kw)
        if ok and r.status_code not in ok:
            raise OtsError(f"{method} {path}: {r.status_code} {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            return r.text

    # -- OTS accounts and groups ---------------------------------------------------

    def add_user(self, name: str, password: str = "Haslo-test-123") -> None:
        self.call("POST", "/api/user/add", json={"username": name, "password": password,
                                                  "confirm_password": password, "roles": ["user"]})

    def add_group(self, name: str) -> None:
        self.call("POST", "/api/groups", json={"name": name, "description": "e2e"})

    def add_member(self, user: str, group: str) -> None:
        for direction in ("IN", "OUT"):
            self.call("PUT", "/api/groups", json={"users": [user], "group_name": group, "direction": direction})

    def issue_certificate(self, user: str) -> None:
        self.call("POST", "/api/certificate", json={"username": user})

    def create_mission(self, name: str, creator_uid: str, cert_pem: str) -> dict:
        """Data Sync mission as ATAK creates it (nginx would put the client cert in X-Ssl-Cert)."""
        return self.call("PUT", f"/Marti/api/missions/{quote(name)}?creatorUid={quote(creator_uid)}",
                         headers={"X-Ssl-Cert": quote(cert_pem)})

    def missions(self) -> list[str]:
        """Mission names in the OTS database, as the plugin screen lists them."""
        return [m["name"] for m in self.plugin("GET", "/state")["missions"]]

    # -- plugin --------------------------------------------------------------------

    def csrf(self) -> str:
        if self._csrf is None:
            html = self.call("GET", PLUGIN + "/ui")
            match = re.search(r'var csrfToken = "([^"]+)"', html)
            if not match:
                raise OtsError("no CSRF token on the plugin screen")
            self._csrf = match.group(1)
        return self._csrf

    def plugin(self, method: str, path: str, body=None, *, ok=(200, 201)):
        headers = {"X-CSRFToken": self.csrf()} if method != "GET" else {}
        return self.call(method, PLUGIN + path, json=body, headers=headers, ok=ok)

    def export_ca(self) -> str:
        return self.call("GET", PLUGIN + "/export-ca")

    def wait_ready(self, timeout: float = 240) -> None:
        end = time.time() + timeout
        while time.time() < end:
            try:
                if requests.get(self.base + "/api/health", timeout=5).status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(2)
        raise OtsError(f"OTS {self.base} not healthy")
